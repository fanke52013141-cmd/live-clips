"""Independent cross-service regression using the public Studio API and actual media."""
from __future__ import annotations

import hashlib
import time
import zipfile
from dataclasses import replace
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from studio.api.app import create_app
from studio.engines.base import EngineContext
from studio.media import ffmpeg_available, make_lavfi_fixture, probe_media
from studio.models import Base

pytestmark = pytest.mark.skipif(not ffmpeg_available(), reason="requires FFmpeg/FFprobe")


def _task(client, pid, kind, prior=None):
    for _ in range(600):
        result = client.get(f"/studio/projects/{pid}/task").json()
        if result and result["kind"] == kind and result["id"] != prior:
            if result["status"] in ("done", "failed", "cancelled"):
                assert result["status"] == "done", result
                return result
        time.sleep(0.1)
    pytest.fail(f"{kind} task timeout: {result!r}")


def _post(client, endpoint, payload):
    response = client.post(endpoint, json=payload)
    assert response.status_code == 200, response.text
    return response.json()


def test_operator_workflow_real_media_with_demo_engines(tmp_path, monkeypatch):
    from studio.settings import load_settings

    # Explicit demo only: generated color bars/tone plus deterministic ASR/LLM.
    for name in ("DASHSCOPE_API_KEY", "OPENAI_API_KEY", "SLICE_STUDIO_OLLAMA_MODEL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("SLICE_STUDIO_MODE", "demo")
    settings = load_settings(Path(__file__).resolve().parents[2] / "profiles", "cpu-cloud",
                             data_dir=tmp_path)
    # Prevent any local real ASR/LLM accidentally taking precedence in this test.
    settings = replace(settings, chains=replace(settings.chains, asr=("mock",), llm=("mock",)))
    ctx = EngineContext(profile=settings.profile, data_dir=tmp_path,
                        models_dir=settings.models_dir, gpu_available=False)
    engine = create_engine(f"sqlite:///{(tmp_path / 'operator.db').as_posix()}")
    Base.metadata.create_all(engine)
    sf = sessionmaker(bind=engine)
    src = make_lavfi_fixture(tmp_path / "color-bars.mp4", seconds=26)
    client = TestClient(create_app(settings, ctx, sf))

    projects = []
    for label in ("第一次转写", "同素材再次入库"):
        m = _post(client, "/studio/materials", {"file_path": str(src)})["id"]
        p = _post(client, "/studio/projects", {"material_id": m, "name": label,
                                               "live_type": "ecommerce"})["id"]
        _post(client, f"/studio/projects/{p}/run", {})
        t = _task(client, p, "analyze")
        projects.append((p, t))
    first, pid = [p for p, _ in projects]
    assert first != pid
    text1 = client.get(f"/studio/projects/{first}/transcript").json()
    text2 = client.get(f"/studio/projects/{pid}/transcript").json()
    assert text1 and text2 and text1["sentences"] == text2["sentences"]
    assert len(text2["sentences"]) == 4

    runbase = f"/studio/projects/{pid}"
    [candidate] = client.get(f"{runbase}/candidates", params={"layer": "clips0"}).json()
    c0 = candidate["id"]
    data = {"user": "fixture", "start_ms": 4350, "end_ms": 6380, "title": "测试文案" * 7}
    adopt_url = f"/studio/candidates/{c0}/adopt"
    choice = _post(client, adopt_url, data)["clips1_id"]
    assert _post(client, adopt_url, data)["clips1_id"] == choice
    _post(client, f"{runbase}/render", {"platform": "douyin", "portrait": True,
                                      "subtitles": True, "l1_overlay": False,
                                      "cold_open": False})
    first_render = _task(client, pid, "render")
    artifacts = client.get(f"{runbase}/artifacts").json()
    [mp4] = [a for a in artifacts if a["kind"] == "mp4"]
    out = Path(mp4["file_path"])
    video = probe_media(out)
    assert (video["width"], video["height"]) == (1080, 1920)
    assert abs(video["duration_ms"] - 2030) <= 40
    with out.open("rb") as stream:
        mp4_checksum = hashlib.file_digest(stream, "sha256").hexdigest()

    packed = _post(client, f"{runbase}/pack", {"platforms": ["douyin"]})
    assert packed["clips"] == 1
    assert packed["status"] == "draft_only" and packed["ready_to_publish"] is False
    zip_path = Path(packed["zip_path"])
    zip_checksum = hashlib.sha256(zip_path.read_bytes()).hexdigest()
    download = client.get(f"/studio/artifacts/{packed['artifact_id']}/file")
    assert download.status_code == 200 and download.headers["content-type"] == "application/zip"
    assert hashlib.sha256(download.content).hexdigest() == zip_checksum
    with zipfile.ZipFile(zip_path) as zf:
        assert zf.testzip() is None
        [member] = [name for name in zf.namelist() if name.endswith("/video.mp4")]
        assert hashlib.sha256(zf.read(member)).hexdigest() == mp4_checksum

    _post(client, f"{runbase}/render", {"platform": "xhs", "portrait": True,
                                      "subtitles": False, "l1_overlay": False,
                                      "cold_open": False})
    _task(client, pid, "render", prior=first_render["id"])
    artifacts = client.get(f"{runbase}/artifacts").json()
    videos = [a for a in artifacts if a["kind"] == "mp4"]
    assert len(videos) == 2
    [xhs] = [a for a in videos if a["platform"] == "xhs"]
    assert xhs["file_path"] != mp4["file_path"]
    xhs_info = probe_media(xhs["file_path"])
    assert (xhs_info["width"], xhs_info["height"]) == (1080, 1440)
    assert hashlib.sha256(out.read_bytes()).hexdigest() == mp4_checksum

    _post(client, f"/studio/candidates/{c0}/reject", {"user": "fixture", "reason": "测试撤回"})
    again = client.post(f"{runbase}/pack", json={"platforms": ["douyin"]})
    assert again.status_code == 400
    assert hashlib.sha256(zip_path.read_bytes()).hexdigest() == zip_checksum
    engine.dispose()
