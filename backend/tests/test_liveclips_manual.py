"""The manual route never enrolls a project in analysis or auto-production."""
import json
import subprocess
from concurrent.futures import ThreadPoolExecutor

import pytest

from backend.core import database
from backend.models.project import Project, ProjectStatus
from backend.services.studio import intelligence, jobs, readiness, render, store
from backend.tests.test_studio import client, root, source  # noqa: F401 - API fixtures


pytestmark = pytest.mark.real_media_probe


@pytest.fixture(autouse=True)
def offline(monkeypatch, root):
    def forbidden(*_args, **_kwargs):
        pytest.fail("Manual editing must not invoke a model, analyzer or uploader")

    for obj, names in [
        (jobs, ("inspect_project", "run_content", "request_ai_cover")),
        (intelligence, ("text_json", "vision_call")),
        (render, ("text_json",)),
        (readiness, ("ensure_analysis_usable", "transcription_check")),
    ]:
        for name in names:
            monkeypatch.setattr(obj, name, forbidden)


def upload(client, path, **options):
    return client.post(
        "/studio/manual/import",
        data={"start": "0.5", "end": "2.5", "title": "离线手剪", "idempotency_key": "manual-001", **options},
        files={"video": (path.name, path.read_bytes(), "video/mp4")},
    )


def probe(path):
    return json.loads(subprocess.check_output([
        "ffprobe", "-v", "error", "-show_entries", "stream=codec_type,width,height:format=duration",
        "-of", "json", str(path),
    ]))


@pytest.mark.parametrize("silent", [True, False])
def test_local_video_to_edit_to_download_needs_no_ai_or_subtitle(client, root, source, silent, monkeypatch):
    video = root / "无声 测试.mp4" if silent else source
    if silent:
        subprocess.run(["ffmpeg", "-v", "error", "-i", str(source), "-an", "-c:v", "copy", str(video)], check=True)
    first = upload(client, video)
    assert first.status_code == 200, first.text
    pid, did = first.json()["project_id"], first.json()["draft_id"]
    base = f"/studio/{pid}"
    assert client.get(base + "/source").content == video.read_bytes()
    state = client.get(base).json()
    assert not state["analysis"] and not state.get("generation") and not state["output_variants"] and not state["jobs"]
    draft, = state["drafts"]
    assert draft["origin"] == "manual_clip" and draft["id"] == did and not draft["subtitles"]
    assert draft["original_audio"] is not silent
    assert (draft["scenes"][0]["start"], draft["scenes"][0]["end"]) == (0.5, 2.5)
    with database.SessionLocal() as db:
        row = db.get(Project, pid)
        assert row.status == ProjectStatus.PENDING
        assert row.processing_config["manual_clip"]
        assert row.processing_config["studio_draft_count"] == 1
        assert not row.processing_config.get("smart_import")

    draft["scenes"][0].update(start=1.0, end=2.5)
    route = f"{base}/drafts/{did}"
    saved = client.put(route, json=draft)
    assert saved.status_code == 200 and saved.json()["revision"] == 2
    replay = upload(client, video)
    assert replay.json() == first.json()
    assert upload(client, video, end="2.0").status_code == 409
    assert client.get(base).json()["drafts"] == [saved.json()]
    assert client.post(route + "/export", json={"revision": 1}).status_code == 409
    # conftest normally redirects renders to the concurrent analysis pool.
    # Use a real isolated serial executor and await shutdown, including index sync.
    with ThreadPoolExecutor(max_workers=1) as render_queue:
        monkeypatch.setattr(jobs, "render_executor", render_queue)
        response = client.post(route + "/export", json={"revision": 2})
        assert response.status_code == 200, response.text
    job, = client.get(base).json()["jobs"]
    assert job["status"] == "completed" and not job["brand_outro"], job
    url = f"{base}/exports/{job['job_id']}/video?download=true"
    result = client.get(url)
    assert result.status_code == 200 and "attachment" in result.headers["content-disposition"]
    output = root / "离线 成片.mp4"
    output.write_bytes(result.content)
    info = probe(output)
    assert abs(float(info["format"]["duration"]) - 1.5) < 0.1
    assert [s["codec_type"] for s in info["streams"]] == (["video"] if silent else ["video", "audio"])
    assert (info["streams"][0]["width"], info["streams"][0]["height"]) == (320, 180)
    subprocess.run(["ffmpeg", "-v", "error", "-xerror", "-i", str(output), "-f", "null", "-"], check=True)
    with database.SessionLocal() as db:
        assert db.get(Project, pid).status == ProjectStatus.COMPLETED
        assert db.query(Project).count() == 2  # fixture + new manual project


def test_existing_source_is_project_scoped_and_preserves_review(client, source):
    old = {"status": "awaiting_review", "review_before_render": True, "review_attempt_id": "a1"}
    store.change("p1", lambda data: data.update(generation=old))
    endpoint = "/studio/p1/manual/drafts"
    payload = {"start": 0, "end": 2, "title": "手动剪辑", "idempotency_key": "manual-777"}
    first = client.post(endpoint, json=payload)
    assert first.status_code == 200, first.text
    did = first.json()["draft_id"]
    assert client.post(endpoint, json=payload).json() == first.json()
    assert client.post(endpoint, json={**payload, "end": 1}).status_code == 409
    assert client.post(endpoint, json={**payload, "project_id": "outside"}).status_code == 422
    assert client.post("/studio/missing/manual/drafts", json=payload).status_code == 404
    assert client.post(endpoint, json={**payload, "end": 4}).status_code == 422
    assert client.post(endpoint, json={**payload, "start": True}).status_code == 422
    state = store.read("p1")
    assert [d["id"] for d in state["drafts"]] == [did]
    assert state["generation"] == old and not state["jobs"] and not state["output_variants"]
    with database.SessionLocal() as db:
        db.add(Project(id="other", name="无原片", video_path=str(source)))
        db.commit()
    assert client.post("/studio/other/manual/drafts", json=payload).status_code == 404
    assert client.post(f"/studio/other/drafts/{did}/export").status_code == 404


def test_manual_drafts_guard_against_translation_and_ai_rewrite(client, source):
    receipt = upload(client, source).json()
    base = f"/studio/{receipt['project_id']}"
    route = f"{base}/drafts/{receipt['draft_id']}"
    draft, = client.get(base).json()["drafts"]
    for changes in ({"language": "en"}, {"origin": "manual"}, {"origin": "manual", "language": "en"}):
        assert client.put(route, json={**draft, **changes}).status_code == 409
    for origin in ("manual", "manual_clip"):
        request = {"draft": {**draft, "origin": origin}, "instruction": "改写开头"}
        assert client.post(base + "/rewrite", json=request).status_code == 409
    copy = {"draft": draft, "language": "en", "title": "副本"}
    assert client.post(route + "/duplicate", json=copy).status_code == 409
    assert client.get(base).json()["drafts"] == [draft]
    result = client.post(route + "/duplicate", json={**copy, "language": "source"})
    assert result.status_code == 200, result.text
    assert result.json()["origin"] == "manual_clip" and result.json()["language"] == "source"


def test_bad_media_or_bad_timing_leaves_no_project_or_temp_files(client, root, source):
    invalid = root / "missing.mp4"
    for name, blob in [("video.mp4", b""), ("video.mp4", b"not a video"), ("video.txt", source.read_bytes())]:
        response = client.post("/studio/manual/import", data={"start": 0, "end": 1}, files={"video": (name, blob)})
        assert response.status_code == 422 and str(root) not in response.text
    subprocess.run(["ffmpeg", "-v", "error", "-i", str(source), "-vn", "-c:a", "copy", str(invalid)], check=True)
    assert upload(client, invalid).status_code == 422
    for start, end in [(-1, 1), (1, 1), (2, 1), (0, 3.1), (0, "nan"), ("inf", 1), (0, 1801), (0, 0.099)]:
        assert upload(client, source, start=start, end=end).status_code == 422
    assert client.post("/studio/manual/import", data={"url": "https://example.invalid/", "start": 0, "end": 1}).status_code == 422
    assert not list((root.parent.parent / "import-staging").glob("*"))
    assert list(root.parent.iterdir()) == [root]
    with database.SessionLocal() as db:
        assert db.query(Project).count() == 1


def test_io_failure_rolls_back_manual_project(client, root, source, monkeypatch):
    def disk_full(*args, **kwargs):
        raise OSError(f"disk full: {source}")

    monkeypatch.setattr(store, "write", disk_full)
    response = upload(client, source)
    assert response.status_code == 503 and str(source) not in response.text
    assert not list((root.parent.parent / "import-staging").glob("*"))
    assert list(root.parent.iterdir()) == [root]
    with database.SessionLocal() as db:
        assert db.query(Project).count() == 1


def test_legacy_bulk_auto_start_ignores_manual_drafts(client, source, monkeypatch):
    import asyncio

    from backend.services import auto_pipeline_service

    pid = upload(client, source).json()["project_id"]
    monkeypatch.setattr(auto_pipeline_service, "SessionLocal", database.SessionLocal)
    service = auto_pipeline_service.AutoPipelineService()
    monkeypatch.setattr(service, "_find_srt_file", lambda *_: pytest.fail("automatic processing started"))
    result = asyncio.run(service.auto_start_pipeline(pid))
    assert result["status"] == "skipped"
    with database.SessionLocal() as db:
        assert db.get(Project, pid).status == ProjectStatus.PENDING
    assert not store.read(pid)["jobs"]
