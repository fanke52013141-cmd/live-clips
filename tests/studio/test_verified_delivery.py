"""Regression: real FFmpeg bytes through the local Studio HTTP entry; no provider/network."""
import hashlib
import json
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from studio.api.app import create_app
from studio.engines.base import EngineContext
from studio.export.delivery import DeliveryError, check_encoded_media
from studio.media import ffmpeg_available, make_lavfi_fixture, probe_media
from studio.models import Base, StudioArtifact, StudioCandidate, StudioLicense, StudioMaterial, StudioTask, StudioTranscript
from studio.review_service import adopt_candidate, list_candidates
from studio.settings import load_settings


def _job(client, pid):
    return client.get(f"/studio/projects/{pid}/task").json()


def _wait(client, pid, before):
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        t = _job(client, pid)
        if t and t["id"] != before and t["status"] in ("done", "failed", "cancelled"):
            assert t["status"] == "done", t
            return t
        time.sleep(0.05)
    pytest.fail("render timed out")


def _render(client, pid, platform, *, demo=False):
    prev = (_job(client, pid) or {}).get("id")
    response = client.post(f"/studio/projects/{pid}/render", json={
        "platform": platform, "demo": demo, "subtitles": False, "l1_overlay": False, "cold_open": False,
    })
    assert response.status_code == 200, response.text
    return _wait(client, pid, prev)


def _pack(client, pid, platforms, *, demo=False, code=200, match=None):
    r = client.post(f"/studio/projects/{pid}/pack", json={"platforms": platforms, "demo": demo})
    assert r.status_code == code, r.text
    if match:
        assert match in r.json()["detail"], r.text
    return r.json()


def _manifest(receipt):
    with zipfile.ZipFile(receipt["zip_path"]) as zf:
        assert zf.testzip() is None
        return json.loads(zf.read("manifest.json")), set(zf.namelist())


def _download(client, receipt):
    return client.get(f"/studio/artifacts/{receipt['artifact_id']}/file")


def _hash(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


@pytest.fixture()
def env(tmp_path):
    if not ffmpeg_available():
        pytest.skip("ffmpeg/ffprobe 不可用")
    engine = create_engine(f"sqlite:///{(tmp_path / 'studio.db').as_posix()}")
    Base.metadata.create_all(engine)
    sf = sessionmaker(bind=engine)
    profiles = Path(__file__).resolve().parents[2] / "profiles"
    settings = load_settings(profiles, "cpu-cloud", data_dir=tmp_path)
    ctx = EngineContext(
        profile="cpu-cloud", data_dir=tmp_path, models_dir=settings.models_dir, gpu_available=False,
    )
    with TestClient(create_app(settings, ctx, sf)) as client:
        src = make_lavfi_fixture(tmp_path / "本地 合成演示.mp4", seconds=8)
        m = client.post("/studio/materials", json={"file_path": str(src)})
        assert m.status_code == 200, m.text
        mid = m.json()["id"]
        p = client.post("/studio/projects", json={
            "material_id": mid, "name": "独立发布回归", "live_type": "knowledge",
        })
        assert p.status_code == 200, p.text
        pid = p.json()["id"]
        with sf() as s:
            # 只夹具化选段/人工字幕来源。审核、平台渲染、编码、下载与撤回都走真实路径。
            s.add(StudioTranscript(
                material_id=mid, cache_key="local-synthetic-srt", engine="fixture_srt", model="test",
                words=[], sentences=[], word_level=False,
            ))
            a = StudioCandidate(
                project_id=pid, layer="clips0", start_ms=0, end_ms=2000,
                title="内容 A", caption="A" * 2055, created_by="ai", rank_score=91,
            )
            b = StudioCandidate(
                project_id=pid, layer="clips0", start_ms=3500, end_ms=5500,
                title="内容 B", created_by="ai", rank_score=89,
            )
            s.add_all([a, b])
            s.flush()
            s.add(StudioTask(
                project_id=pid, kind="analyze", stage="complete", status="done",
                receipt={"candidate_ids": [a.id, b.id], "analysis_engine": "fixture_analysis",
                         "transcript_engine": "fixture_srt"},
            ))
            s.commit()
            c0ids = a.id, b.id
        yield client, sf, pid, mid, c0ids, tmp_path
    engine.dispose()


def test_real_platform_pack_withdraw_edit_and_immutable_history(env):
    client, sf, pid, mid, (c0a, c0b), tmp_path = env

    def adopt(cid):
        r = client.post(f"/studio/candidates/{cid}/adopt", json={"user": "qa"})
        assert r.status_code == 200, r.text
        return r.json()["clips1_id"]

    # Rapid retries create only one effective decision and identity.
    with ThreadPoolExecutor(max_workers=4) as pool:
        replies = list(pool.map(lambda _: adopt(c0a), range(4)))
    assert len(set(replies)) == 1
    a, b = replies[0], adopt(c0b)
    assert len(list_candidates(sf, pid, layer="clips1")) == 2
    _pack(client, pid, ["bilibili"], code=400, match="没有授权记录")
    assert client.post(f"/studio/projects/{pid}/ownership", json={
        "platforms": ["bilibili"], "confirmed": False,
    }).status_code == 400
    assert client.post(f"/studio/projects/{pid}/ownership", json={
        "platforms": ["bilibili", "xhs"], "confirmed": True,
    }).json()["status"] == "self_declared"
    _pack(client, pid, ["douyin"], code=400, match="不包含该平台")
    assert client.post(f"/studio/projects/{pid}/render", json={
        "platform": "bilibili", "portrait": True,
    }).status_code == 400

    first_b = _render(client, pid, "bilibili")
    _pack(client, pid, ["bilibili", "xhs"], code=400, match="3:4")
    first_x = _render(client, pid, "xhs")
    first = _pack(client, pid, ["bilibili", "xhs"])
    manifest, names = _manifest(first)
    assert first["clips"] == 2 and first["platform_variants"] == 4
    assert {f"{p}/{c}/video.mp4" for p in ("bilibili", "xhs") for c in (a, b)} <= names
    assert f"bilibili/{a}/caption_full.txt" in names
    zip_before = _hash(first["zip_path"])
    assert _download(client, first).status_code == 200
    assert {entry["render_id"] for entry in manifest["entries"]} == {first_x["id"], first_b["id"]}
    for entry in manifest["entries"]:
        path = tmp_path / f"probed_{entry['platform']}_{entry['candidate_id']}.mp4"
        with zipfile.ZipFile(first["zip_path"]) as zf:
            path.write_bytes(zf.read(f"{entry['platform']}/{entry['candidate_id']}/video.mp4"))
        probe = probe_media(path)
        expect = (1920, 1080) if entry["platform"] == "bilibili" else (1080, 1440)
        assert (probe["width"], probe["height"]) == expect
        assert entry["media"]["decode_verified"] and _hash(path) == entry["sha256"]

    result = client.post(f"/studio/candidates/{c0b}/reject", json={"user": "qa", "reason": "撤回"})
    assert result.status_code == 200
    assert client.patch(f"/studio/clips1/{b}", json={"user": "qa", "adopted": True}).status_code == 400
    assert _download(client, first).status_code == 409
    second = _pack(client, pid, ["bilibili", "xhs"])
    _, active_names = _manifest(second)
    assert first["zip_path"] != second["zip_path"]
    assert second["clips"] == 1 and second["platform_variants"] == 2
    assert not any(f"/{b}/" in f for f in active_names) and _hash(first["zip_path"]) == zip_before

    assert client.patch(f"/studio/clips1/{a}", json={
        "user": "qa", "caption": "只修改发布文案",
    }).status_code == 200
    third = _pack(client, pid, ["bilibili", "xhs"])
    assert third["zip_path"] != second["zip_path"] and _download(client, second).status_code == 409
    assert {e["source_artifact_id"] for e in _manifest(third)[0]["entries"]} == {
        e["source_artifact_id"] for e in _manifest(second)[0]["entries"]
    }
    assert client.patch(f"/studio/clips1/{a}", json={
        "user": "qa", "end_ms": 3000,
    }).status_code == 200
    _pack(client, pid, ["bilibili"], code=400, match="当前版本")
    assert _download(client, third).status_code == 409

    second_b = _render(client, pid, "bilibili")
    fourth = _pack(client, pid, ["bilibili"])
    new_video = second_b["receipt"]["renders"][0]["artifact_id"]
    with sf() as s:
        fresh = s.get(StudioArtifact, new_video)
        old = s.get(StudioArtifact, next(
            e["source_artifact_id"] for e in manifest["entries"] if e["platform"] == "bilibili" and e["candidate_id"] == a
        ))
        assert old.file_path != fresh.file_path and _hash(old.file_path) == old.meta["delivery"]["sha256"]
        assert 2.9 <= fresh.meta["delivery"]["media"]["duration_s"] <= 3.15
        media_path = fresh.file_path
        lic = s.get(StudioLicense, s.get(StudioMaterial, mid).license_id)
        lic.expires_at = date.today() - timedelta(days=1)
        s.commit()
    _pack(client, pid, ["bilibili"], code=400, match="过期")
    assert _download(client, fourth).status_code == 409
    with sf() as s:
        s.get(StudioLicense, s.get(StudioMaterial, mid).license_id).expires_at = None
        s.commit()
    zips = set(tmp_path.rglob("publish_pack*.zip"))
    Path(media_path).write_bytes(b"not a video")
    _pack(client, pid, ["bilibili"], code=400, match="已变化")
    assert set(tmp_path.rglob("publish_pack*.zip")) == zips


def test_mock_lineage_render_is_visibly_demo_and_cannot_publish(env):
    client, sf, pid, _, (cid, _), tmp_path = env
    adopt_candidate(sf, cid, user="qa")
    with sf() as s:
        task = s.execute(select(StudioTask).where(StudioTask.kind == "analyze")).scalar_one()
        task.receipt = {**task.receipt, "analysis_engine": "mock_llm"}
        s.commit()

    result = _render(client, pid, "bilibili")
    entry = result["receipt"]["renders"][0]
    assert entry["meta"]["delivery"]["mode"] == "demo"
    assert entry["meta"]["demo_watermark"] is True
    assert entry["meta"]["subtitles"] is None
    ass = next(tmp_path.rglob("subs_*.ass"))
    assert "DEMO - NOT FOR PUBLICATION" in ass.read_text("utf-8")
    assert client.post(f"/studio/projects/{pid}/ownership", json={
        "platforms": ["bilibili"], "confirmed": True,
    }).status_code == 200
    _pack(client, pid, ["bilibili"], code=400, match="演示结果不能发布")
    demo = _pack(client, pid, ["bilibili"], demo=True)
    assert demo["demo"] is True and Path(demo["zip_path"]).name.startswith("DEMO_NOT_FOR_PUBLICATION")
    assert "DEMO_NOT_FOR_PUBLICATION.txt" in _manifest(demo)[1]
    assert _download(client, demo).status_code == 200

    fake = tmp_path / "fake.mp4"
    fake.write_bytes(b"MOCK ARTIFACT" * 1000)
    with pytest.raises(DeliveryError, match="解码"):
        check_encoded_media(fake, 1920, 1080, expected_duration=2)


def test_legacy_duplicate_and_last_rejection_do_not_revive(env):
    _, sf, pid, _, (c0, _), _ = env
    with sf() as s:
        a = StudioCandidate(
            project_id=pid, layer="clips1", parent_id=c0, start_ms=0, end_ms=2000,
            adopted=True, created_by="user:old",
        )
        s.add(a)
        s.flush()
        s.add(StudioCandidate(
            project_id=pid, layer="clips1", parent_id=c0, start_ms=0, end_ms=2000,
            adopted=False, rejected_reason="历史撤回", created_by="user:old",
        ))
        s.commit()
    assert [row["adopted"] for row in list_candidates(sf, pid, layer="clips1")] == [False]
