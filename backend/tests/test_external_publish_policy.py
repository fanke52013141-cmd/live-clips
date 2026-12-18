"""Main-site posting controls. No account, provider, worker or network is needed."""
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import requests
from fastapi import FastAPI
from fastapi.testclient import TestClient

FLAG = "AUTOCLIP_ENABLE_EXTERNAL_PUBLISH"
SCHEDULE = "2099-01-01T08:00:00+00:00"


@pytest.fixture
def client(monkeypatch, tmp_path):
    from backend.api import upload_queue
    from backend.api.v1 import projects, publish, upload
    from backend.services import publish_export

    monkeypatch.delenv(FLAG, raising=False)
    monkeypatch.setenv("AUTOCLIP_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AUTOCLIP_APP_DIR", str(tmp_path))
    monkeypatch.setenv("UPLOAD_POST_USER", "tester")
    monkeypatch.setenv("UPLOAD_POST_API_KEY", "fixture-key")
    monkeypatch.setenv("BILIBILI_COOKIE", "SESSDATA=test; bili_jct=test; DedeUserID=42")
    monkeypatch.setattr(requests.Session, "send", lambda *a, **kw: pytest.fail("unexpected provider network"))
    monkeypatch.setattr(publish_export, "load_clip_meta", lambda *_: {"title": "Fixture"})
    app = FastAPI()
    for router in [publish.router, upload.router, upload_queue.router]:
        app.include_router(router)
    app.include_router(projects.router, prefix="/projects")
    service = Mock()
    app.dependency_overrides[upload.get_upload_service] = lambda: service
    app.dependency_overrides[upload_queue.get_queue_service] = lambda: service
    with TestClient(app) as http:
        yield http, service


@pytest.mark.parametrize("provider", ["upload-post", "bilibili"])
@pytest.mark.parametrize("setting", [None, "0", "true", "invalid"])
def test_default_and_ambiguous_settings_reject_posts_before_enqueue(client, monkeypatch, provider, setting):
    from backend.api.v1 import publish

    http, _ = client
    if setting is not None:
        monkeypatch.setenv(FLAG, setting)
    start = Mock(return_value={"ok": True})
    monkeypatch.setattr(publish.up if provider == "upload-post" else publish.bili, "start_publish", start)
    for when in [None, SCHEDULE]:
        res = http.post(f"/publish/{provider}/p1/clips/c1",
                        json={"platforms": ["youtube"], "scheduled_date": when})
        assert res.status_code == 403
        assert "本地导出" in res.json()["detail"]
    start.assert_not_called()
    cfg = http.get(f"/publish/{provider}/config").json()
    assert cfg["configured"] and cfg["external_publish_enabled"] is False


@pytest.mark.parametrize("url,body", [
    ("/upload/projects/00000000-0000-0000-0000-000000000001/upload",
     {"clip_ids": ["c1"], "account_id": 1, "title": "fixture", "description": "", "partition_id": 1}),
    ("/upload/records/17/retry", {}),
    ("/api/upload-queue/retry/old", {}),
    ("/api/upload-queue/add-task", {"video_path": "local.mp4", "title": "test"}),
    ("/api/upload-queue/add-batch-tasks", {"tasks": [{"video_path": "local.mp4", "title": "test"}]}),
])
def test_legacy_retries_and_queue_do_not_touch_records_when_disabled(client, url, body):
    http, service = client
    res = http.post(url, json=body)
    assert res.status_code == 403 and "本地导出" in res.json()["detail"]
    assert not service.mock_calls


@pytest.mark.parametrize("provider", ["upload-post", "bilibili"])
def test_opt_in_routes_one_job_then_history_and_cancellation_remain_available(client, monkeypatch, tmp_path, provider):
    from backend.services import bilibili_publisher as bili, upload_post_publisher as up, publish_export

    http, _ = client
    monkeypatch.setenv(FLAG, "1")
    assert http.get(f"/publish/{provider}/config").json()["external_publish_enabled"] is True
    file = tmp_path / "fixture.mp4"
    file.write_bytes(b"local fixture")
    monkeypatch.setattr(publish_export, "export_clip", lambda _: {"path": str(file)})
    publisher = up if provider == "upload-post" else bili
    # Run exactly the same worker, inline, so no thread survives fixture teardown.
    def inline(*, target, args, **kwargs):
        return SimpleNamespace(start=lambda: target(*args))
    monkeypatch.setattr(publisher, "threading", SimpleNamespace(Thread=inline))
    if publisher is up:
        submit = Mock(return_value=SimpleNamespace(
            status_code=200, json=lambda: {"request_id": "posted", "job_id": "remote"}))
        monkeypatch.setattr(requests.Session, "post", submit)
    else:
        submit = Mock(return_value={"bvid": "BVtest", "aid": 1, "url": "https://example.test/1"})
        monkeypatch.setattr(bili, "upload_video", submit)
    res = http.post(f"/publish/{provider}/p1/clips/c1",
                    json={"platforms": ["youtube"], "scheduled_date": SCHEDULE})
    assert res.status_code == 200 and res.json()["status"] == "queued"
    submit.assert_called_once()
    monkeypatch.delenv(FLAG)
    history = http.get("/publish/upload-post/p1/records").json()["records"]
    assert len(history) == 1 and history[0]["status"] == "scheduled"
    assert http.post(f"/publish/{provider}/p1/clips/c1", json={"platforms": ["youtube"]}).status_code == 403
    assert http.get("/publish/upload-post/p1/records").json()["records"] == history
    if publisher is up:
        cancel = Mock()
        monkeypatch.setattr(up, "cancel_scheduled", cancel)
        assert http.delete("/publish/upload-post/p1/records/posted").json()["status"] == "cancelled"
        cancel.assert_called_once()
    submit.assert_called_once()


@pytest.mark.parametrize("provider", ["upload-post", "bilibili"])
def test_direct_calls_and_already_queued_jobs_cannot_publish_after_opt_out(client, monkeypatch, provider):
    from backend.services import bilibili_publisher as bili, upload_post_publisher as up, publish_export
    from backend.services.publish_policy import ExternalPublishDisabled

    publisher = up if provider == "upload-post" else bili
    request = up.PublishRequest("p1", "c1", ["youtube"]) if publisher is up else bili.BilibiliPublishRequest("p1", "c1")
    export = Mock(side_effect=AssertionError("must not start an export"))
    monkeypatch.setattr(publish_export, "export_clip", export)
    for call in [publisher.start_publish, publisher.publish_clip]:
        with pytest.raises(ExternalPublishDisabled):
            call(request)
    monkeypatch.setenv(FLAG, "1")
    queued = []
    def deferred(*, target, args, **kwargs):
        return SimpleNamespace(start=lambda: queued.append((target, args)))
    monkeypatch.setattr(publisher, "threading", SimpleNamespace(Thread=deferred))
    job = publisher.start_publish(request)
    monkeypatch.delenv(FLAG)
    fn, args = queued.pop()
    fn(*args)
    monkeypatch.setenv(FLAG, "1")
    result = publisher.get_publish_job(job["job_id"])
    assert result["status"] == "failed" and result["stage"] == "blocked" and "本地导出" in result["error"]
    assert up.list_records("p1") == []
    export.assert_not_called()


@pytest.mark.parametrize("provider", ["upload-post", "bilibili"])
def test_opt_out_during_render_stops_provider_before_upload(client, tmp_path, monkeypatch, provider):
    from backend.services import bilibili_publisher as bili, upload_post_publisher as up, publish_export
    from backend.services.publish_policy import ExternalPublishDisabled

    monkeypatch.setenv(FLAG, "1")
    def render(_):
        file = tmp_path / "fixture.mp4"
        file.write_bytes(b"fixture")
        monkeypatch.delenv(FLAG)
        return {"path": str(file)}
    monkeypatch.setattr(publish_export, "export_clip", render)
    session = Mock()
    with pytest.raises(ExternalPublishDisabled):
        if provider == "upload-post":
            up.publish_clip(up.PublishRequest("p1", "c1", ["youtube"]), session=session)
        else:
            bili.publish_clip(bili.BilibiliPublishRequest("p1", "c1"), session=session)
    assert session.mock_calls == [] and not up.list_records("p1")


def test_local_export_and_download_do_not_need_permission(client, tmp_path, monkeypatch):
    from backend.services import publish_export

    http, _ = client
    video = tmp_path / "render.mp4"
    video.write_bytes(b"local rendered fixture")
    def inline(*, target, args, **kwargs):
        return SimpleNamespace(start=lambda: target(*args))
    monkeypatch.setattr(publish_export, "threading", SimpleNamespace(Thread=inline))
    monkeypatch.setattr(publish_export, "export_clip", lambda request: {"path": str(video)})
    res = http.post("/projects/p1/clips/c1/export", json={"preset": "original"})
    assert res.status_code == 200
    path = "/projects/p1/exports/" + res.json()["job_id"]
    assert http.get(path).json()["status"] == "completed"
    download = http.get(path + "/download")
    assert download.headers["content-type"] == "video/mp4"
    assert download.content == video.read_bytes()


def test_cli_and_mcp_do_not_publish_even_with_account_and_bulk_confirmation(client, capsys):
    from backend import cli, mcp_server

    assert cli.main(["publish", "p1", "--clip", "c1", "--platform", "youtube", "--yes"]) == 1
    assert "本地导出" in capsys.readouterr().err
    result = mcp_server.publish_clip("p1", "c1", ["youtube"])
    assert result["ok"] is False and "本地导出" in result["error"]


def test_celery_rejection_is_terminal_and_does_not_overwrite_success(client, monkeypatch):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from backend.services import upload_queue_service as queue
    from backend.services.publish_policy import ExternalPublishDisabled
    from backend.tasks import upload

    db = create_engine("sqlite://")
    upload.UploadRecord.__table__.create(db)
    factory = sessionmaker(db)
    monkeypatch.setattr(upload, "SessionLocal", factory)
    with factory.begin() as session:
        session.add_all([upload.UploadRecord(id=i, status=status, account_id=1, title="fixture")
                         for i, status in enumerate(["pending", "completed", "cancelled"], start=1)])
    for i in [1, 2, 3]:
        with pytest.raises(ExternalPublishDisabled):
            upload.upload_clip_task.run(str(i), "c1")
    with factory() as session:
        rows = session.query(upload.UploadRecord).order_by(upload.UploadRecord.id).all()
        assert [r.status for r in rows] == ["failed", "completed", "cancelled"]
        assert "本地导出" in rows[0].error_message
    retry = Mock()
    monkeypatch.setattr(queue.upload_video_task, "retry", retry)
    with pytest.raises(ExternalPublishDisabled):
        queue.upload_video_task.run("job-1", "fixture.mp4", "fixture", "", "", 1)
    retry.assert_not_called()
    db.dispose()


def test_disabled_queue_is_not_replayed_after_opt_in(client, monkeypatch):
    import asyncio
    from backend.services import upload_queue_service as queue

    service = queue.UploadQueueService(Mock())
    dispatch = Mock()
    monkeypatch.setattr(queue.upload_video_task, "delay", dispatch)
    for i in range(5):  # More than the three concurrent worker slots.
        task = queue.UploadTask(str(i), "local.mp4", "fixture")
        task.status = queue.TaskStatus.QUEUED
        service.task_queue[task.task_id] = task
    asyncio.run(service._process_queue())
    monkeypatch.setenv(FLAG, "1")
    asyncio.run(service._process_queue())
    dispatch.assert_not_called()
    assert service.get_queue_status()["queued_tasks"] == 0
    assert all(service.get_task_status(str(i))["status"] == "failed" for i in range(5))


def test_bilibili_posting_helpers_stop_before_any_upload(client, tmp_path):
    from backend.services import bilibili_publisher as bili
    from backend.services.publish_policy import ExternalPublishDisabled

    session = Mock()
    with pytest.raises(ExternalPublishDisabled):
        bili.upload_cover("fixture", b"image", session=session)
    with pytest.raises(ExternalPublishDisabled):
        bili.upload_video("fixture", tmp_path / "unused.mp4", title="t", description="",
                          private=True, dtime=None, session=session)
    assert not session.mock_calls
