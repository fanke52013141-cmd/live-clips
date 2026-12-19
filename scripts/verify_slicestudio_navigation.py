"""Real browser, local-only navigation regression. Run after building frontend/.

Requires playwright, a Chromium executable (CHROMIUM or chromium), the Studio Python
dependencies and a free loopback port 3000. Uses an isolated temp DB; no provider calls.
The three pack receipts are UI contract fixtures, not evidence that an export succeeded.
"""
from __future__ import annotations

import json
import os
import shutil
import socket
import sys
import tempfile
import threading
import time
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import uvicorn
from playwright.sync_api import expect, sync_playwright
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from studio.api.app import create_app
from studio.engines.base import EngineContext
from studio.models import Base, StudioCandidate, StudioMaterial, StudioProject, StudioTranscript
from studio.settings import load_settings


class SilentHandler(SimpleHTTPRequestHandler):
    def log_message(self, *args):
        pass


def check(work: Path):
    assert (ROOT / "frontend/dist/index.html").is_file(), "Build frontend/ first"
    engine = create_engine(f"sqlite:///{work / 'review.sqlite'}")
    Base.metadata.create_all(engine)
    sf = sessionmaker(bind=engine)
    ids = {}
    with sf() as session:
        for name in ("旅人甲", "访谈乙"):
            m = StudioMaterial(source_type="local_file", source_uri=name, fingerprint=name, duration_ms=20000)
            session.add(m)
            session.flush()
            p = StudioProject(name=name, material_id=m.id, live_type="knowledge", profile="cpu-cloud")
            session.add(p)
            session.flush()
            ids[name] = p.id
            session.add(StudioCandidate(project_id=p.id, layer="clips0", start_ms=0, end_ms=20000,
                                        title=f"{name}的唯一候选", created_by="ai",
                                        scores={"engine_provenance": {"mode": "demo", "llm": "mock_llm",
                                                                    "asr": "real-test-fixture"}} if name == "旅人甲" else {}))
            if name == "旅人甲":
                session.add(StudioTranscript(material_id=m.id, cache_key=name, engine="real-test-fixture",
                                             model="fixture", words=[], sentences=[]))
        session.commit()
    settings = load_settings(ROOT / "profiles", "cpu-cloud", data_dir=work)
    app = create_app(settings, EngineContext(profile="cpu-cloud", data_dir=work, models_dir=work,
                                             gpu_available=False), sf)
    with socket.socket() as sock, ThreadingHTTPServer(("127.0.0.1", 3000), partial(
        SilentHandler, directory=str(ROOT / "frontend/dist"),
    )) as files:
        sock.bind(("127.0.0.1", 0))
        api = f"http://127.0.0.1:{sock.getsockname()[1]}"
        server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
        t = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        t.start()
        ts = threading.Thread(target=files.serve_forever, daemon=True)
        ts.start()
        try:
            for _ in range(100):
                if server.started:
                    break
                time.sleep(.04)
            assert server.started
            with sync_playwright() as pw:
                browser = pw.chromium.launch(executable_path=os.environ.get("CHROMIUM") or shutil.which("chromium"),
                                             args=["--no-sandbox"])
                ui = "http://127.0.0.1:3000"
                context = browser.new_context()
                context.add_init_script(f"localStorage.setItem('studioApiBase', {json.dumps(api)})")
                # Block external telemetry and unrelated upstream services, never upload.
                context.route("**/*", lambda r: r.continue_() if r.request.url.startswith(
                    (ui + "/", api + "/", "data:", "blob:")) else r.abort())
                page = context.new_page()
                errors, hits = [], []
                page.on("pageerror", lambda ex: errors.append(str(ex)))
                page.on("request", lambda req: hits.append((req.method, req.url)) if req.url.startswith(api) else None)
                a, b = ids.values()
                page.goto(ui + "/#/studio/review?from=autoclip")
                expect(page.get_by_text("从 AutoClip 进入独立审核台")).to_be_visible()
                assert not [r for r in hits if "/studio/projects/" in r[1] or r[0] == "POST"]
                def choose(name):
                    page.locator(".ant-layout-content .ant-select-selector").first.click()
                    page.locator(".ant-select-item-option-content").filter(has_text=name).click(timeout=5000)
                choose("旅人甲")
                expect(page).to_have_url(ui + "/#/studio/review/" + a)
                expect(page.get_by_text("旅人甲的唯一候选")).to_be_visible()
                expect(page.get_by_text("演示结果，仅供试用工作流程")).to_be_visible()
                page.get_by_role("link", name="渲染审阅").click()
                expect(page).to_have_url(ui + "/#/studio/render/" + a)
                expect(page.get_by_role("button", name="开始渲染")).to_be_enabled()
                page.locator(".ant-layout-content .ant-select-selector").nth(1).click()
                page.locator(".ant-select-item-option-content").filter(has_text="小红书").click()
                expect(page.get_by_text("适配竖屏 3:4")).to_be_visible()
                page.locator(".ant-layout-content .ant-select-selector").nth(1).click()
                page.locator(".ant-select-item-option-content").filter(has_text="B站").click()
                expect(page.get_by_text("保留原片比例")).to_be_visible()
                # Capture a delayed mock estimate, switch provider, then deliver the old quote.
                # No cloud/provider endpoints are contacted; only the web request payload is inspected.
                waiting, generation = [], []
                hooks = api + "/studio/projects/" + a + "/hooks/"
                page.route(hooks + "estimate", lambda route: waiting.append(route))
                def quoted(provider):
                    r = waiting.pop(0)
                    r.fulfill(status=200, headers={"access-control-allow-origin": ui}, content_type="application/json",
                              body=json.dumps({"provider": provider, "level": 3, "total": 0, "currency": "CNY",
                                               "gate": "test", "note": "fixture", "items": [{"candidate_id": "c1"}]}))
                def take_quote():
                    with page.expect_request("**/hooks/estimate"):
                        page.get_by_role("button", name="预估费用").click()
                    for _ in range(25):
                        if waiting:
                            return
                        page.wait_for_timeout(20)
                    raise AssertionError("estimate request not captured")
                def change_provider(text):
                    page.get_by_text("生成素材工坊（L3 生图 / L4 生视频）", exact=True).locator(
                        "xpath=ancestor::div[contains(concat(' ',normalize-space(@class),' '),' ant-card ')][1]"
                    ).locator(".ant-select-selector").nth(1).click()
                    page.locator(".ant-select-item-option-content").filter(has_text=text).click()
                generate = page.get_by_role("button", name="生成（需确认）")
                take_quote()
                change_provider("cloud（")
                quoted("mock_image")
                expect(generate).to_be_disabled()
                change_provider("mock（")
                take_quote()
                quoted("mock_image")
                expect(generate).to_be_enabled()
                def generated(r):
                    generation.append(r.request.post_data_json)
                    r.fulfill(status=200, headers={"access-control-allow-origin": ui}, content_type="application/json",
                              body=json.dumps({"generated": [], "skipped": []}))
                page.route(hooks + "generate", generated)
                generate.click()
                page.get_by_role("button", name="确认生成").click()
                expect(page.get_by_text("生成完成：0 条")).to_be_visible()
                assert generation == [{"level": 3, "provider": "mock_image", "confirm": True,
                                       "candidate_ids": ["c1"], "max_cost": 0}], generation
                page.get_by_role("link", name="合规发布").click()
                expect(page.get_by_text("需授权声明")).to_be_visible()
                expect(page).to_have_url(ui + "/#/studio/compliance/" + a)
                page.reload()
                expect(page.get_by_text("需授权声明")).to_be_visible()
                # Precisely exercise all three UI contracts; only the pack response is intercepted.
                receipts = [{}, {"status": "draft_only", "ready_to_publish": False,
                                 "blocking_reasons": ["授权待核准"]},
                            {"status": "ready", "ready_to_publish": True}]
                def pack(route):
                    route.fulfill(status=200, content_type="application/json",
                                  headers={"access-control-allow-origin": ui},
                                  body=json.dumps({"platforms": ["douyin"], "artifact_id": "fixture", "warnings": [],
                                                   "clips": 1, "zip_bytes": 42, **receipts.pop(0)}))
                page.route(api + "/studio/projects/" + a + "/pack", pack)
                for label in ["仅供审阅的草稿包，不应对外发布", "授权待核准", "导出检查已通过；尚未上传到平台"]:
                    page.get_by_role("button", name="构建导出包").click()
                    expect(page.get_by_text(label, exact=True)).to_be_visible()
                choose("访谈乙")
                expect(page).to_have_url(ui + "/#/studio/compliance/" + b)
                expect(page.get_by_text("需授权声明")).to_be_visible()
                expect(page.get_by_text("导出检查已通过；尚未上传到平台")).to_have_count(0)
                page.get_by_role("link", name="返回审核台").click()
                expect(page.get_by_text("访谈乙的唯一候选")).to_be_visible()
                expect(page.get_by_text("旅人甲的唯一候选")).to_have_count(0)
                page.get_by_role("link", name="逐字稿").click()
                expect(page.get_by_text("暂无转写（先在审核台运行管线）")).to_be_visible()
                page.go_back()
                expect(page.get_by_text("访谈乙的唯一候选")).to_be_visible()
                page.go_back()
                expect(page).to_have_url(ui + "/#/studio/compliance/" + b)
                page.go_back()
                expect(page).to_have_url(ui + "/#/studio/compliance/" + a)
                page.goto(ui + "/#/studio/review/invalid-upstream-id")
                expect(page.get_by_text("在 SliceStudio 中找不到这个项目")).to_be_visible()
                assert not [r for r in hits if "invalid-upstream-id" in r[1]]
                assert not errors, errors
                print("PASS: two SQLite projects; 4 stages; contextual navigation, Back, reload, invalid id, "
                      "isolated receipts; CORS port 3000; 3 fixture pack states; zero React page errors.")
                browser.close()
        finally:
            server.should_exit = True
            files.shutdown()
            t.join(5)
            ts.join(5)
            engine.dispose()


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as temp:
        check(Path(temp))
