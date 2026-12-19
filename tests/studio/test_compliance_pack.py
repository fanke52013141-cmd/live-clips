"""合规四件套与发布包测试（P2-7/P2-8）。"""
import json
import zipfile
from datetime import date, timedelta
from pathlib import Path

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from studio.compliance.report import (
    aigc_check,
    build_compliance_report,
    license_check,
    lint_project_texts,
    transform_score,
    write_evidence,
)
from studio.export.pack import PackError, build_pack
from studio.export.platforms import fit_text, get_platform
from studio.models import (
    Base,
    StudioArtifact,
    StudioCandidate,
    StudioLicense,
    StudioMaterial,
    StudioProject,
    StudioTranscript,
)

# ---------- 单元 ----------

def test_lint_subtitle_timecode():
    sens = [{"text": "这是全网最低价", "start_ms": 1000, "end_ms": 2000}]
    hits = lint_project_texts("最好用的锅", "正常文案", sens)
    fields = {h["field"] for h in hits}
    assert fields == {"title", "subtitle"}
    subs = [h for h in hits if h["field"] == "subtitle"]
    # 同句命中多词（最低价/全网最低）都报，且全部带时间码
    assert {h["word"] for h in subs} == {"最低价", "全网最低"}
    assert all(h["start_ms"] == 1000 for h in subs)


def test_lint_clean():
    assert lint_project_texts("今天价格实惠", "拍一发三", [{"text": "正常", "start_ms": 0, "end_ms": 1}]) == []


def test_transform_score_monotonic():
    bare = transform_score({"portrait": False, "subtitles": None})
    assert bare["score"] == 0 and "非平台" in bare["disclaimer"]
    rich = transform_score({
        "portrait": True, "subtitles": "ass_word_highlight",
        "editlist": {"cuts": [{"start_ms": 1, "end_ms": 2}], "cold_open": [0, 100], "flash_forward": [5, 6]},
        "hooks": {"l1_overlay": {"text": "x"}, "l2_audio": "y"},
    })
    assert rich["score"] > bare["score"]
    assert rich["score"] <= 100


def test_aigc_check():
    assert aigc_check({})["ok"] is True  # 无 AI 内容无需标识
    assert aigc_check({"hooks": {"l2_audio": "x"}})["ok"] is False  # 有 TTS 未标识
    # 元数据+角标双到位才 ok
    assert aigc_check({"hooks": {"l2_audio": "x", "aigc_labeled": True, "aigc_badge": True}})["ok"] is True
    assert aigc_check({"hooks": {"l2_audio": "x", "aigc_labeled": True}})["ok"] is False  # 缺角标
    # B-roll/生视频同样触发 AIGC 义务（P3 渲染集成）
    assert aigc_check({"hooks": {"broll_image": "b.png"}})["required"] is True
    assert aigc_check({"hooks": {"hook_video": "v.mp4"}})["required"] is True


def test_fit_text():
    assert fit_text("短", 10) == ("短", False)
    t, over = fit_text("一二三四五六七八九十", 5)
    assert over is True and len(t) == 5 and t.endswith("…")


def test_unknown_platform():
    with pytest.raises(ValueError, match="未知平台"):
        get_platform("nope")


# ---------- 集成：DB 夹具 ----------

@pytest.fixture()
def env(tmp_path):
    engine = create_engine(f"sqlite:///{(tmp_path / 'c.db').as_posix()}")
    Base.metadata.create_all(engine)
    sf = sessionmaker(bind=engine)
    mp4 = tmp_path / "out.mp4"
    mp4.write_bytes(b"fake-mp4-content" * 100)
    cover = tmp_path / "cover.jpg"
    cover.write_bytes(b"fake-jpg" * 100)
    with sf() as s:
        lic = StudioLicense(
            licensor="主播A", scope={"platforms": ["douyin", "kuaishou"]},
            expires_at=date.today() + timedelta(days=30),
        )
        s.add(lic)
        s.flush()
        m = StudioMaterial(
            source_type="local_file", source_uri="x", file_path=str(mp4),
            fingerprint="fp-c", duration_ms=12000, license_id=lic.id,
        )
        s.add(m)
        s.flush()
        p = StudioProject(material_id=m.id, name="合规", live_type="ecommerce", profile="cpu-cloud")
        s.add(p)
        s.flush()
        s.add(StudioTranscript(
            material_id=m.id, cache_key="kc", engine="t", model="t",
            words=[], sentences=[{"text": "全网最低价来了", "start_ms": 0, "end_ms": 3000}],
            word_level=False,
        ))
        c0 = StudioCandidate(project_id=p.id, layer="clips0", start_ms=0, end_ms=12000,
                             quote="q", created_by="ai", scores={"engine_provenance": {
                                 "mode": "production", "asr": "paraformer_cpu", "llm": "ollama_local"}})
        s.add(c0)
        s.flush()
        c1 = StudioCandidate(
            project_id=p.id, layer="clips1", parent_id=c0.id, start_ms=0, end_ms=12000,
            title="史上最低价的锅", caption="长文案" * 400, adopted=True, created_by="user:t",
        )
        s.add(c1)
        s.flush()
        s.add(StudioArtifact(
            project_id=p.id, candidate_id=c1.id, kind="mp4", file_path=str(mp4),
            size_bytes=mp4.stat().st_size,
            meta={"portrait": True, "subtitles": "ass_word_highlight",
                  "hooks": {"l2_audio": "tts.wav", "aigc_labeled": True, "aigc_badge": True}},
        ))
        s.add(StudioArtifact(
            project_id=p.id, candidate_id=c1.id, kind="cover", file_path=str(cover),
            size_bytes=cover.stat().st_size, meta={},
        ))
        s.commit()
        pid, cid, mid, lid = p.id, c1.id, m.id, lic.id
    yield sf, pid, cid, mid, lid, tmp_path
    engine.dispose()


def test_compliance_report(env):
    sf, pid, _, _, _, _ = env
    r = build_compliance_report(sf, pid, platform="douyin")
    assert r["license"]["status"] == "ok"
    words = {h["word"] for h in r["banned_words"]["hits"]}
    assert "史上最低" in words and "全网最低" in words
    assert r["artifacts"][0]["aigc"]["ok"] is True
    assert r["artifacts"][0]["transform"]["score"] > 0
    assert r["blockers"] == []
    assert any(x["layer"] == "clips0" for x in r["lineage"])


def test_license_expired_blocks(env):
    sf, pid, _, mid, lid, _ = env
    with sf() as s:
        s.get(StudioLicense, lid).expires_at = date.today() - timedelta(days=1)
        s.commit()
        m = s.get(StudioMaterial, mid)
    assert license_check(sf, m)["status"] == "expired"
    r = build_compliance_report(sf, pid)
    assert "授权过期" in r["blockers"]


def test_license_scope_mismatch(env):
    sf, _, _, mid, _, _ = env
    with sf() as s:
        m = s.get(StudioMaterial, mid)
    assert license_check(sf, m, platform="bilibili")["status"] == "scope_mismatch"


def test_evidence_package(env):
    sf, pid, _, _, _, tmp = env
    r = write_evidence(sf, pid, tmp / "evidence")
    ev = Path(r["evidence_path"])
    assert ev.is_file()
    data = json.loads(ev.read_text(encoding="utf-8"))
    assert data["material_fingerprint"] == "fp-c"
    assert data["artifact_hashes"][0]["sha256"]  # 真实文件指纹
    assert len(data["artifact_hashes"][0]["sha256"]) == 64
    with sf() as s:
        assert s.execute(select(StudioArtifact).where(StudioArtifact.kind == "evidence")).scalars().one()


def test_pack_douyin_and_bilibili_warning(env):
    sf, pid, cid, _, _, tmp = env
    import shutil
    import subprocess
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("actual video aspect measurement needs FFmpeg")
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "lavfi", "-i",
                    "color=black:s=90x160:d=0.12", "-c:v", "mpeg4", str(tmp / "out.mp4")],
                   check=True)
    r = build_pack(sf, pid, ["douyin", "bilibili"], tmp / "pack")
    assert Path(r["zip_path"]).is_file() and r["zip_bytes"] > 0
    # 竖屏成片 → 抖音匹配，B站画幅警告（不静默拉伸）
    assert any("bilibili" in w and "不匹配" in w for w in r["warnings"])
    assert not any(w.startswith("douyin/") and "不匹配" in w for w in r["warnings"])
    # 文案超限截断+原文保留
    assert any("截断" in w for w in r["warnings"])
    with zipfile.ZipFile(r["zip_path"]) as zf:
        sub = f"douyin/{cid}/"
        assert zf.testzip() is None
        assert zf.read(sub + "video.mp4") and zf.read(sub + "cover.jpg")
        assert zf.read(sub + "caption_full.txt")
        meta = json.loads(zf.read(sub + "meta.json"))
        assert meta["caption_overflow"] is True and meta["aspect_ok"] is True
        assert meta["aspect_actual"] == "9:16"
        assert "经验值" in json.loads(zf.read("douyin/safe_area.json"))["note"]
        assert "manifest.json" in zf.namelist()
    with sf() as s:
        assert s.execute(select(StudioArtifact).where(StudioArtifact.kind == "publish_pack")).scalars().one()


def test_pack_unknown_platform(env):
    sf, pid, _, _, _, tmp = env
    with pytest.raises(ValueError, match="未知平台"):
        build_pack(sf, pid, ["nope"], tmp / "pack")


def test_pack_no_adopted(env):
    sf, pid, cid, _, _, tmp = env
    with sf() as s:
        s.get(StudioCandidate, cid).adopted = False
        s.commit()
    with pytest.raises(PackError, match="采纳"):
        build_pack(sf, pid, ["douyin"], tmp / "pack")

def test_zip_manifest_revoke_second_export_exact_legacy_rows(env):
    import hashlib
    from studio.review_service import reject_candidate
    sf, pid, a, _, _, tmp = env
    with sf() as s:
        src = StudioCandidate(project_id=pid, layer="clips0", start_ms=0, end_ms=1000,
                              created_by="ai")
        s.add(src)
        s.flush()
        # Reproduce old data as written before the fix.
        for n in range(2):
            row = StudioCandidate(project_id=pid, parent_id=src.id, layer="clips1",
                                  start_ms=0, end_ms=1000, adopted=True, created_by="user:x")
            s.add(row)
            s.flush()
            s.add(StudioArtifact(project_id=pid, candidate_id=row.id, kind="mp4",
                                 file_path=str(tmp / "out.mp4"), meta={}))
        s.commit()
        b, src_id = row.id, src.id
    first = build_pack(sf, pid, ["douyin"], tmp / "packs")
    first_bytes = Path(first["zip_path"]).read_bytes()
    reject_candidate(sf, src_id, user="u", reason="撤回")
    second = build_pack(sf, pid, ["douyin"], tmp / "packs")
    assert first["export_id"] != second["export_id"] and first["clips"] == 2 and second["clips"] == 1
    assert Path(first["zip_path"]).read_bytes() == first_bytes
    for r, expected in [(first, {a, b}), (second, {a})]:
        with zipfile.ZipFile(r["zip_path"]) as zf:
            assert zf.testzip() is None and len(zf.namelist()) == len(set(zf.namelist()))
            m = json.loads(zf.read("manifest.json"))
            assert {f"douyin/{x}/video.mp4" for x in expected} == {
                p for p in zf.namelist() if p.endswith("/video.mp4")}
            assert set(m["review_revision_ids"]) == expected
            assert set(zf.namelist()) == set(m["members_sha256"]) | {"manifest.json"}
            for name, digest in m["members_sha256"].items():
                assert hashlib.sha256(zf.read(name)).hexdigest() == digest
    with sf() as s:
        assert (s.get(StudioArtifact, first["artifact_id"]).file_path !=
                s.get(StudioArtifact, second["artifact_id"]).file_path)


def test_cannot_use_previous_render_after_edit_or_file_loss(env):
    from studio.review_service import update_clips1
    sf, pid, a, _, _, tmp = env
    (tmp / "out.mp4").unlink()
    with pytest.raises(PackError, match="缺失"):
        build_pack(sf, pid, ["douyin"], tmp / "packs")
    (tmp / "out.mp4").write_bytes(b"old")
    update_clips1(sf, a, user="u", start_ms=1000)
    with pytest.raises(PackError, match="先渲染"):
        build_pack(sf, pid, ["douyin"], tmp / "packs")
    with sf() as s:
        assert not s.scalars(select(StudioArtifact).where(StudioArtifact.kind=="publish_pack")).all()


def test_withdraw_during_pack_leaves_no_artifact_or_file(env, monkeypatch):
    import studio.export.pack as pack
    from studio.review_service import update_clips1
    sf, pid, a, _, _, tmp = env
    def revoke(_):
        update_clips1(sf, a, user="u", adopted=False)
        return None
    monkeypatch.setattr(pack, "_probe", revoke)
    with pytest.raises(PackError, match="审核决定已更改"):
        build_pack(sf, pid, ["douyin"], tmp / "packs")
    assert list((tmp / "packs").iterdir()) == []
    with sf() as s:
        assert not s.scalars(select(StudioArtifact).where(StudioArtifact.kind=="publish_pack")).all()


def test_aspect_rotation_and_pixel_aspect():
    from fractions import Fraction
    from studio.export.pack import _display_aspect
    assert _display_aspect({"width": 720, "height": 576, "sample_aspect_ratio":"16:15"}) == Fraction(4,3)
    assert _display_aspect({"width":1920, "height":1080, "side_data_list":[{"rotation": -90}]}) == Fraction(9,16)
    assert _display_aspect({"width":1920, "height":1080, "tags":{"rotate":"41"}}) is None


def test_real_xhs_aspect_original_title_variant_and_draft_reasons(env):
    import shutil
    import subprocess
    sf, pid, cid, _, _, tmp = env
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("actual media geometry requires FFmpeg")
    def gen(path, size):
        subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "lavfi", "-i",
                        f"color=blue:s={size}:d=0.12", "-c:v", "mpeg4", str(path)], check=True)
    gen(tmp / "out.mp4", "640x360")
    with sf.begin() as s:
        c = s.get(StudioCandidate, cid)
        c.title = "原" * 30
        s.get(StudioCandidate, c.parent_id).scores = {"engine_provenance": {"mode": "demo"}}
    r = build_pack(sf, pid, ["xhs"], tmp / "out")
    with zipfile.ZipFile(r["zip_path"]) as z:
        meta = json.loads(z.read(f"xhs/{cid}/meta.json"))
        assert (meta["aspect_actual"], meta["aspect_expected"], meta["aspect_ok"]) == ("16:9","3:4",False)
        assert z.read(f"xhs/{cid}/title_full.txt").decode() == "原" * 30
        assert len(z.read(f"xhs/{cid}/title.txt").decode()) == 20
        assert z.read(f"xhs/{cid}/caption_full.txt").decode() == "长文案" * 400
    assert r["status"] == "draft_only" and not r["ready_to_publish"]
    assert "演示" in str(r["blocking_reasons"]) and "授权" in str(r["blocking_reasons"])
    gen(tmp / "xhs.mp4", "120x160")
    with sf.begin() as s:
        s.add(StudioArtifact(project_id=pid, candidate_id=cid, kind="mp4", platform="xhs",
                             file_path=str(tmp / "xhs.mp4"), meta={}))
        c = s.get(StudioCandidate, cid)
        s.get(StudioCandidate,c.parent_id).scores = {"engine_provenance": {
            "mode": "production", "asr": "paraformer_cpu", "llm": "ollama_local"}}
        mat = s.get(StudioMaterial,s.get(StudioProject,pid).material_id)
        s.get(StudioLicense,mat.license_id).scope = {"platforms":["xhs"]}
    r = build_pack(sf,pid,["xhs"],tmp/"out")
    assert r["clips"] == 1 and r["ready_to_publish"] and r["status"] == "ready"
    with zipfile.ZipFile(r["zip_path"]) as z:
        assert z.read(f"xhs/{cid}/video.mp4") == (tmp / "xhs.mp4").read_bytes()
        assert json.loads(z.read(f"xhs/{cid}/meta.json"))["aspect_actual"] == "3:4"


def test_review_gate_after_reopen_and_rerender(env):
    from fastapi.testclient import TestClient
    from studio.api.app import create_app
    from studio.engines.base import EngineContext
    from studio.settings import load_settings
    sf, pid, cid, mid, lid, tmp = env
    settings = load_settings(Path(__file__).resolve().parents[2] / "profiles", "cpu-cloud",
                             data_dir=tmp)
    ctx = EngineContext(profile=settings.profile, data_dir=tmp, models_dir=tmp, gpu_available=False)
    # Reopening in a different runtime mode must not rewrite the historical provenance.
    def reopen():
        return TestClient(create_app(settings, ctx, sf))

    with sf.begin() as s:
        c = s.get(StudioCandidate, cid)
        c.rank_score = 96
        parent = c.parent_id
        s.get(StudioCandidate, parent).scores = {"engine_provenance": {
            "mode": "production", "asr": "paraformer_cpu", "llm": "mock_llm"}}
    with reopen() as cli:
        r = cli.get(f"/studio/projects/{pid}/compliance").json()
        assert "演示" in str(r["blockers"])
        assert cli.post(f"/studio/projects/{pid}/gate").json()["hard_reject"] == [cid]

    with sf.begin() as s:
        s.get(StudioCandidate, parent).scores = {"engine_provenance": {
            "mode": "production", "asr": "paraformer_cpu", "llm": "ollama_local"}}
        old = s.scalar(select(StudioArtifact).where(StudioArtifact.kind == "mp4"))
        old.platform, old.meta = "douyin", {"hooks": {"l2_audio": "unmarked-fixture"}}
        old_id = old.id
        s.add(StudioArtifact(project_id=pid, candidate_id=cid, kind="mp4", platform="douyin",
                             file_path="fixture-approved.mp4", meta={}))
    with reopen() as cli:
        scoped = cli.get(f"/studio/projects/{pid}/compliance", params={"platform":"bilibili"}).json()
        assert "不含平台" in str(scoped["blockers"])
        current = cli.get(f"/studio/projects/{pid}/compliance", params={"platform":"douyin"}).json()
        assert not current["blockers"] and old_id in current["historical_or_other_variant_artifact_ids"]
        assert old_id not in [a["artifact_id"] for a in current["artifacts"]]
        assert cli.post(f"/studio/projects/{pid}/gate").json()["auto_pass"] == [cid]

    with sf.begin() as s:
        s.get(StudioMaterial, mid).license_id = None
    with reopen() as cli:
        assert "声明" in str(cli.get(f"/studio/projects/{pid}/compliance").json()["blockers"])
        assert not cli.post(f"/studio/projects/{pid}/gate").json()["auto_pass"]


def test_requested_but_empty_dialogue_keeps_export_draft(env):
    sf, pid, cid, _, _, tmp = env
    with sf.begin() as session:
        row = session.scalar(select(StudioArtifact).where(
            StudioArtifact.project_id == pid, StudioArtifact.kind == "mp4",
            StudioArtifact.candidate_id == cid,
        ))
        row.meta = {**row.meta, "selfcheck": {"defects": [{"type": "no_dialogue_captions"}]}}
    report = build_compliance_report(sf, pid, platform="douyin")
    pack = build_pack(sf, pid, ["douyin"], tmp / "missing-dialogue")
    assert any("无字幕" in x for x in report["blockers"])
    assert pack["status"] == "draft_only"
    assert any("无字幕" in x for x in pack["blocking_reasons"])
