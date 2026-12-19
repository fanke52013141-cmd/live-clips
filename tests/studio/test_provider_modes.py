"""Production mode/probe/response contract. No model server, account or real inference."""
from pathlib import Path

import jsonschema
import pytest

from studio.engines.base import EngineContext
from studio.engines.llm_ollama import OllamaLocalLLM
from studio.engines.registry import EngineRegistry, EngineUnavailable
from studio.settings import load_settings

PROFILES = Path(__file__).resolve().parents[2] / "profiles"


def ctx(tmp_path, model=""):
    return EngineContext("cpu-cloud", tmp_path, tmp_path, False,
                         {"SLICE_STUDIO_OLLAMA_MODEL": model})


@pytest.mark.parametrize("profile", ["cpu-cloud", "gpu-local"])
def test_production_has_no_mock_escape(profile, tmp_path, monkeypatch):
    monkeypatch.delenv("SLICE_STUDIO_MODE")
    settings = load_settings(PROFILES, profile, data_dir=tmp_path)
    registry = EngineRegistry(settings, ctx(tmp_path))
    assert settings.mode == "production"
    with pytest.raises(EngineUnavailable, match="正式模式禁用演示引擎"):
        registry.resolve("llm")
    with pytest.raises(EngineUnavailable, match="正式模式禁用演示引擎"):
        registry.resolve_name("mock_signal")


def test_explicit_demo_and_unknown_mode(tmp_path, monkeypatch):
    monkeypatch.setenv("SLICE_STUDIO_MODE", "demo")
    registry = EngineRegistry(load_settings(PROFILES, "cpu-cloud"), ctx(tmp_path))
    result = registry.resolve("llm")
    assert result.engine.name == "mock_llm"
    assert result.degraded_names == ("ollama_local",)
    monkeypatch.setenv("SLICE_STUDIO_MODE", "typo")
    with pytest.raises(ValueError, match="必须为"):
        load_settings(PROFILES, "cpu-cloud")


def ready(message='{"answer": 2}', **kw):
    return {"done": True, "message": {"role": "assistant", "content": message}, **kw}


_LOCAL = {"details": {"format": "gguf"}, "capabilities": ["completion"]}


def create(tmp_path, answer):
    calls = []
    def fixture(path, data, timeout):
        calls.append((path, data))
        return _LOCAL if path == "/api/show" else answer

    client = OllamaLocalLLM(post=fixture)
    assert client.available(ctx(tmp_path, "installed:local")) == (True, "")
    return client, calls


def test_valid_structured_local_response(tmp_path):
    client, calls = create(tmp_path, ready())
    schema = {"type": "object", "required": ["answer"]}
    assert client.chat_json("输出 JSON", "例题", schema) == {"answer": 2}
    assert calls[0] == ("/api/show", {"model": "installed:local"})
    path, body = calls[-1]
    assert path == "/api/chat"
    assert body["format"] == schema and body["stream"] is False and body["model"] == "installed:local"
    assert [(m["role"], m["content"]) for m in body["messages"]] == [("system", "输出 JSON"), ("user", "例题")]


@pytest.mark.parametrize("meta", [{}, {**_LOCAL, "remote_model": "alias"}, {**_LOCAL, "remote_host": "cloud"},
                                  {**_LOCAL, "capabilities": ["embedding"]}])
def test_no_timeline_sent_to_unconfirmed_or_remote_model(tmp_path, meta):
    calls = []
    def fixture(path, data, timeout):
        calls.append(path)
        return meta
    client = OllamaLocalLLM(post=fixture)
    assert not client.available(ctx(tmp_path, "alias"))[0]
    assert calls == ["/api/show"]
    with pytest.raises(RuntimeError, match="确认"):
        client.chat_json("dummy", "dummy", {})


@pytest.mark.parametrize("answer", [
    {"done": False, "message": {"role":"assistant", "content":"{}"}},
    ready(done_reason="length"), ready(remote_host="cloud"),
    ready("[]"), ready("not-json"), ready("{}"),
])
def test_reject_incomplete_or_invalid_answers_without_fallback(tmp_path, answer):
    client, calls = create(tmp_path, answer)
    with pytest.raises((ValueError, jsonschema.ValidationError)):
        client.chat_json("output JSON", "sample", {"required": ["answer"]})
    assert [p for p, _ in calls].count("/api/chat") == 1


def test_whisper_uses_only_verified_directory_not_download_name(tmp_path, monkeypatch):
    import sys
    from types import SimpleNamespace
    from studio.engines.asr_whisper import WhisperASR
    captures = []
    class Fake:
        def __init__(self, folder, **kwargs):
            captures.append((folder, kwargs))
        def transcribe(self, *args, **kwargs):
            return [], SimpleNamespace(duration=1)

    monkeypatch.setitem(sys.modules, "faster_whisper", SimpleNamespace(WhisperModel=Fake))
    engine = WhisperASR()
    assert not engine.available(ctx(tmp_path))[0]
    weights = tmp_path / "whisper" / "small"
    weights.mkdir(parents=True)
    assert not engine.available(ctx(tmp_path))[0]  # Empty folder cannot enable a network fallback
    (weights / "model.bin").touch()
    assert engine.available(ctx(tmp_path))[0]
    engine.transcribe("dummy.wav", hotwords=[], language="zh", progress=lambda _: None)
    assert captures[0][0] == str(weights) and captures[0][1]["local_files_only"] is True


def test_paraformer_uses_only_verified_directory(tmp_path, monkeypatch):
    import sys
    from types import SimpleNamespace
    from studio.engines.asr_paraformer import ParaformerASR
    captures = []
    class Fake:
        def __init__(self, model, **kwargs):
            captures.append(model)
        def generate(self, **kwargs):
            return [{"text": "例", "timestamp": [[1, 2]]}]
    monkeypatch.setitem(sys.modules, "funasr", SimpleNamespace(AutoModel=Fake))
    engine = ParaformerASR(cache_dir=tmp_path)
    assert not engine.available(ctx(tmp_path))[0]
    weights = engine._model_dir()
    weights.mkdir(parents=True)
    (weights / "model.pt").touch()
    assert engine.available(ctx(tmp_path))[0]
    engine.transcribe("dummy.wav", hotwords=[], language="zh", progress=lambda _: None)
    assert captures == [str(weights)]


def test_production_api_job_finishes_failed_without_synthetic_candidates(tmp_path, monkeypatch):
    """Accepted (async HTTP) is not successful (terminal database state)."""
    from time import monotonic, sleep
    from fastapi.testclient import TestClient
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from studio.api.app import create_app
    from studio.models import Base, StudioMaterial, StudioProject

    monkeypatch.delenv("SLICE_STUDIO_MODE")
    monkeypatch.delenv("DASHSCOPE_API_KEY", raising=False)
    media = tmp_path / "owned-fixture.bin"
    media.write_bytes(b"fixture-not-real-speech")
    db = create_engine(f"sqlite:///{(tmp_path/'studio.db').as_posix()}")
    Base.metadata.create_all(db)
    sf = sessionmaker(db)
    try:
        with sf.begin() as s:
            material = StudioMaterial(source_type="local_file", source_uri=str(media),
                file_path=str(media), fingerprint="fixture", duration_ms=30000)
            s.add(material)
            s.flush()
            project = StudioProject(material_id=material.id, name="no-model", live_type="ecommerce",
                                    profile="cpu-cloud")
            s.add(project)
            s.flush()
            pid = project.id
        settings = load_settings(PROFILES, "cpu-cloud", data_dir=tmp_path)
        with TestClient(create_app(settings, ctx(tmp_path), sf)) as client:
            caps = client.get("/studio/engines").json()
            assert caps["llm"]["engine"] is None and caps["asr"]["engine"] is None
            assert client.post(f"/studio/projects/{pid}/run").json()["started"]
            until = monotonic() + 5
            while monotonic() < until:
                job = client.get(f"/studio/projects/{pid}/task").json()
                if job and job.get("status") in ("failed", "done"):
                    break
                sleep(.03)
            assert job and job["status"] == "failed" and "禁用演示引擎" in job["error"]
            assert client.get(f"/studio/projects/{pid}/candidates?layer=clips0").json() == []
    finally:
        db.dispose()
