"""Re-imported recordings share an immutable payload, not another project's transcript slot."""
import hashlib
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import sessionmaker

from studio.api.app import create_app
from studio.engines.base import EngineContext, Sentence, TranscriptResult
from studio.engines.cache import TranscriptCache, file_fingerprint, project_transcript, transcript_fingerprint
from studio.engines.mock import MockASR, MockLLM
from studio.engines.registry import EngineRegistry
from studio.media import ffmpeg_available, make_lavfi_fixture
from studio.models import Base, StudioMaterial, StudioProject, StudioTranscript
from studio.models.entities import StudioProjectTranscript
from studio.settings import load_settings

PROFILE_DIR = Path(__file__).resolve().parents[2] / "profiles"


def test_shared_prefix_is_not_transcript_identity(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    for path, tail in ((a, b"A"), (b, b"B")):
        with path.open("wb") as out:
            out.seek(16 * 1024**2)
            out.write(tail)
    assert file_fingerprint(a) == file_fingerprint(b)  # ingest's legacy fast fingerprint
    assert transcript_fingerprint(a) != transcript_fingerprint(b)


def test_parallel_canonical_insert_and_isolated_revisions(tmp_path):
    db = create_engine(f"sqlite:///{tmp_path / 'race.db'}")
    Base.metadata.create_all(db)
    sf = sessionmaker(db)
    with sf.begin() as s:
        mids, pids = [], []
        for i in range(2):
            m = StudioMaterial(source_type="local_file", source_uri="x", fingerprint="f")
            s.add(m)
            s.flush()
            p = StudioProject(material_id=m.id, name=str(i), live_type="knowledge", profile="demo")
            s.add(p)
            s.flush()
            mids.append(m.id)
            pids.append(p.id)

    def payload(text):
        return TranscriptResult((), (Sentence(text, 0, 1000),), "engine", "model", "", False)

    cache = TranscriptCache(sf)
    def bind(i):
        return cache.bind(pids[i], "key", material_id=mids[i], fresh=payload(f"worker-{i}"))
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(bind, range(2)))
    assert results[0] == results[1]
    with sf() as s:
        assert s.scalar(select(func.count()).select_from(StudioTranscript)) == 1
        assert s.scalar(select(func.count()).select_from(StudioProjectTranscript)) == 2
    cache.bind(pids[1], "other-key", material_id=mids[1], fresh=payload("re-analyzed"))
    with sf() as s:
        assert project_transcript(s, s.get(StudioProject, pids[0])).sentences[0]["text"] == results[0].sentences[0].text
        assert project_transcript(s, s.get(StudioProject, pids[1])).sentences[0]["text"] == "re-analyzed"
    db.dispose()


def _wait(client, path, kind, previous=None):
    deadline = time.monotonic() + 45
    while time.monotonic() < deadline:
        task = client.get(path + "/task").json()
        if task and task["id"] != previous and task["kind"] == kind and task["status"] in {"done", "failed", "cancelled"}:
            return task
        time.sleep(.03)
    pytest.fail(f"no finished {kind} task")


@pytest.mark.skipif(not ffmpeg_available(), reason="requires FFmpeg")
def test_cold_and_warm_project_api_render_same_body(tmp_path, monkeypatch):
    from studio.engines.render_ffmpeg import FfmpegRenderer
    monkeypatch.setenv("SLICE_STUDIO_MODE", "demo")
    calls = []

    class CountedASR(MockASR):
        def transcribe(self, *args, **kwargs):
            calls.append(True)
            return super().transcribe(*args, **kwargs)

    db = create_engine(f"sqlite:///{tmp_path / 'pipeline.db'}")
    Base.metadata.create_all(db)
    sf = sessionmaker(db)
    settings = load_settings(PROFILE_DIR, "cpu-cloud", data_dir=tmp_path)
    ctx = EngineContext(profile="cpu-cloud", data_dir=tmp_path, models_dir=tmp_path / "models", gpu_available=False)
    # All external engines intentionally absent: deterministic ASR/LLM, real FFprobe/FFmpeg.
    reg = EngineRegistry(settings, ctx, factories={"mock_asr": CountedASR, "mock_llm": MockLLM, "x264": FfmpegRenderer})
    src = make_lavfi_fixture(tmp_path / "owned.mp4", seconds=25)
    with TestClient(create_app(settings, ctx, sf, registry=reg)) as client:
        projects = []
        texts = []
        for name in ("cold", "warm"):
            mid = client.post("/studio/materials", json={"file_path": str(src)}).json()["id"]
            pid = client.post("/studio/projects", json={"material_id": mid, "name": name, "live_type": "ecommerce"}).json()["id"]
            path = f"/studio/projects/{pid}"
            projects.append(path)
            assert client.post(path + "/run").json()["started"]
            task = _wait(client, path, "analyze")
            assert task["status"] == "done", task
            texts.append(client.get(path + "/transcript").json())
        assert len(calls) == 1
        assert texts[0] == texts[1] and len(texts[1]["sentences"]) == 4
        path = projects[1]
        candidate = client.get(path + "/candidates?layer=clips0").json()[0]["id"]
        adopted = client.post(f"/studio/candidates/{candidate}/adopt", json={"user": "test"}).json()["clips1_id"]
        previous = None
        outputs = []
        for _ in range(2):
            assert client.post(path + "/render", json={
                "subtitles": True, "l1_overlay": False, "cold_open": False, "portrait": False,
            }).json()["started"]
            task = _wait(client, path, "render", previous)
            assert task["status"] == "done", task
            previous = task["id"]
            artifacts = client.get(path + "/artifacts").json()
            render = task["receipt"]["renders"][0]
            mp4 = next(a for a in artifacts if a["id"] == render["artifact_id"])
            target = Path(mp4["file_path"])
            cover = next(a for a in artifacts if a["kind"] == "cover" and a["meta"].get("source_artifact_id") == mp4["id"])
            assert Path(cover["file_path"]).parent == target.parent
            assert mp4["meta"]["review_revision_id"] == adopted
            assert target.parent.name == task["id"]
            ass = target.with_name(f"subs_{adopted}.ass").read_text(encoding="utf-8")
            assert ",Default," in ass and sum(x.startswith("Dialogue:") for x in ass.splitlines()) > 1
            outputs.append((target, hashlib.sha256(target.read_bytes()).hexdigest()))
        assert outputs[0][0] != outputs[1][0]
        assert hashlib.sha256(outputs[0][0].read_bytes()).hexdigest() == outputs[0][1]

        # If a legacy imported project has truly lost its transcript, an explicit
        # subtitle request must not produce a reassuring, hook-only MP4.
        with sf.begin() as s:
            s.query(StudioProjectTranscript).delete()
            s.query(StudioTranscript).delete()
        client.post(path + "/render", json={"subtitles": True})
        task = _wait(client, path, "render", previous)
        assert task["status"] == "failed" and "逐字稿" in task["error"]
    db.dispose()
