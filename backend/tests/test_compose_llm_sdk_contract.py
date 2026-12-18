"""Exercise the installed SDK, not a fake OpenAI class or a real LLM service."""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


def _compose_manager(monkeypatch, tmp_path, base_url):
    from backend.core import llm_manager
    from backend.services import ai_model_settings

    # Only isolate persisted user config; load the three values exactly as Compose does.
    monkeypatch.setattr(llm_manager.config_sync_service, "is_sync_needed", lambda: False)
    monkeypatch.setattr(ai_model_settings, "path", lambda: tmp_path / "not-saved.json")
    for key in ("API_OPENAI_API_KEY", "OPENAI_API_KEY", "LLM_MODEL"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("LLM_PROVIDER", "openai")
    monkeypatch.setenv("OPENAI_BASE_URL", base_url)
    monkeypatch.setenv("API_MODEL_NAME", "smoke-model")
    return llm_manager.LLMManager(settings_file=tmp_path / "missing-settings.json")


def test_compose_keyless_remote_settings_construct_real_sdk(monkeypatch, tmp_path):
    # '.test' cannot point at a paid provider. Initialization should not call an endpoint.
    # Match CI: do not inherit a developer's optional system proxy / SOCKS package.
    for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        monkeypatch.delenv(key, raising=False)
    base = "http://llm.example.test/v1"
    manager = _compose_manager(monkeypatch, tmp_path, base)
    info = manager.get_current_provider_info()
    assert (info["provider"], info["base_url"], info["model"], info["available"]) == (
        "openai", base, "smoke-model", True)
    manager.current_provider.client.close()


def test_compose_keyless_local_sdk_sends_budgeted_request_without_using_proxy(monkeypatch, tmp_path):
    from backend.core.job_budget import bound_clip_job

    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append((self.path, request["model"], request["stream"]))
            result = json.dumps({"id": "smoke", "object": "chat.completion", "created": 1,
                                 "model": "smoke-model", "choices": [{"index": 0, "finish_reason": "stop",
                                 "message": {"role": "assistant", "content": "local-ok"}}]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(result)))
            self.end_headers()
            self.wfile.write(result)

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        try:
            # A real loopback endpoint must work even when the environment proxy is unusable.
            for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
                monkeypatch.setenv(key, "http://127.0.0.1:1")
            for key in ("NO_PROXY", "no_proxy"):
                monkeypatch.delenv(key, raising=False)
            manager = _compose_manager(monkeypatch, tmp_path, f"http://127.0.0.1:{server.server_port}/v1")
            assert manager.get_current_provider_info()["available"] is True
            with manager.current_provider.client, bound_clip_job(12):
                reply = manager.current_provider.call("smoke")
            assert reply.content == "local-ok"
            assert requests == [("/v1/chat/completions", "smoke-model", True)]
        finally:
            server.shutdown()
            thread.join(timeout=2)
