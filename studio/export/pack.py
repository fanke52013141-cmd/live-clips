"""Atomic, revision-bound export snapshots. Draft bundles never imply permission to publish."""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import uuid
import zipfile
from fractions import Fraction
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from studio.compliance.report import aigc_check, license_check, provenance_issue, subtitle_delivery_issue
from studio.export.platforms import fit_text, get_platform
from studio.models import StudioArtifact, StudioCandidate, StudioMaterial, StudioProject
from studio.review_service import current_review_condition


class PackError(RuntimeError):
    pass


def _ratio(value):
    if not value:
        return None
    try:
        ratio = Fraction(str(value).replace(":", "/"))
        return ratio if ratio > 0 else None
    except (ValueError, ZeroDivisionError):
        return None


def _display_aspect(stream: dict):
    w, h = stream.get("width"), stream.get("height")
    if not isinstance(w, int) or not isinstance(h, int) or min(w, h) <= 0:
        return None
    dar = _ratio(stream.get("display_aspect_ratio"))
    if dar is None:
        dar = Fraction(w, h) * (_ratio(stream.get("sample_aspect_ratio")) or 1)
    tags = stream.get("tags") or {}
    angle = next((v["rotation"] for v in stream.get("side_data_list", [])
                  if "rotation" in v), tags.get("rotate", 0))
    try:
        angle = float(angle) % 360
    except (TypeError, ValueError):
        return None
    if angle in (90, 270):
        return 1 / dar
    return dar if angle in (0, 180) else None


def _probe(path):
    try:
        raw = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
             "stream=width,height,sample_aspect_ratio,display_aspect_ratio:"
             "stream_tags=rotate:stream_side_data=rotation", "-of", "json", str(path)],
            capture_output=True, check=True, timeout=15,
        )
        return _display_aspect(json.loads(raw.stdout)["streams"][0])
    except (OSError, subprocess.SubprocessError, KeyError, IndexError, ValueError):
        return None


def _json(obj):
    return json.dumps(obj, ensure_ascii=False, indent=2).encode("utf-8")


def _sha(path):
    with path.open("rb") as f:
        digest = hashlib.sha256()
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            digest.update(chunk)
        return digest.hexdigest()


def _adopted(project_id):
    return select(StudioCandidate).where(
        StudioCandidate.project_id == project_id, StudioCandidate.layer == "clips1",
        StudioCandidate.adopted.is_(True), current_review_condition(),
    ).order_by(StudioCandidate.id)


def build_pack(sf: sessionmaker[Session], project_id: str, platforms: list[str],
               out_dir: str | Path) -> dict:
    presets = {p: get_platform(p) for p in platforms}
    if not presets:
        raise PackError("请至少选择一个平台")
    with sf() as s:
        project = s.get(StudioProject, project_id)
        if project is None:
            raise PackError(f"项目不存在: {project_id}")
        material = s.get(StudioMaterial, project.material_id)
        if material is None:
            raise PackError("项目素材不存在")
        adopted = list(s.scalars(_adopted(project_id)))
        if not adopted:
            raise PackError("无可打包候选：请先采纳 clips1 并渲染成片")
        revisions = [c.id for c in adopted]
        artifacts = list(s.scalars(select(StudioArtifact).where(
            StudioArtifact.project_id == project_id, StudioArtifact.candidate_id.in_(revisions),
            StudioArtifact.kind.in_(("mp4", "cover")),
        ).order_by(StudioArtifact.created_at.desc(), StudioArtifact.id.desc())))
        sources = {}
        for c in adopted:
            src = s.get(StudioCandidate, c.parent_id) if c.parent_id else c
            sources[c.id] = ((src.scores or {}).get("engine_provenance") or {}) if src else {}
        licenses = {p: license_check(sf, material, p) for p in presets}

    selected: dict[str, list[tuple]] = {}
    for platform in presets:
        selected[platform] = []
        for c in adopted:
            if not c.id or "/" in c.id or "\\" in c.id or c.id in (".", ".."):
                raise PackError("审核版本 ID 非法")
            videos = [a for a in artifacts if a.candidate_id == c.id and a.kind == "mp4"]
            if not videos:
                raise PackError(f"审核版本 {c.id} 尚无成片，请先渲染（不会复用旧版本）")
            a = next((a for a in videos if a.platform == platform), videos[0])
            if (a.meta or {}).get("review_revision_id", c.id) != c.id:
                raise PackError(f"成片不属于当前审核版本 {c.id}，请重新渲染")
            covers = [i for i in artifacts if i.candidate_id == c.id and i.kind == "cover"]
            cover = next((i for i in covers if (i.meta or {}).get("source_artifact_id") == a.id), None)
            if not cover and len(videos) == 1:
                cover = next((i for i in covers if not (i.meta or {}).get("source_artifact_id")
                              and i.platform in (None, a.platform)), None)
            selected[platform].append((c, a, cover))

    root = Path(out_dir)
    root.mkdir(parents=True, exist_ok=True)
    export_id = uuid.uuid4().hex
    final = root / f"pack_{export_id}.zip"
    blockers: list[str] = []
    notices: list[str] = []
    entries: list[dict] = []
    members: dict[str, str] = {}
    with tempfile.TemporaryDirectory(prefix=".building-", dir=root) as work:
        tmp = Path(work)
        tmp_zip = tmp / "export.zip"
        staged: dict[str, tuple] = {}
        def stage(artifact, *, required):
            if artifact.id not in staged:
                dest = tmp / uuid.uuid4().hex
                try:
                    shutil.copyfile(artifact.file_path, dest)
                except FileNotFoundError:
                    if required:
                        raise PackError(f"成片文件缺失：{artifact.id}")
                    return None
                staged[artifact.id] = (dest, _sha(dest), _probe(dest) if required else None)
            return staged[artifact.id]

        with zipfile.ZipFile(tmp_zip, "w", zipfile.ZIP_DEFLATED) as zf:
            def put(name: str, data: bytes):
                zf.writestr(name, data)
                members[name] = hashlib.sha256(data).hexdigest()
            for platform, preset in presets.items():
                lic = licenses[platform]
                if lic["status"] != "ok":
                    blockers.append(f"{platform}: {lic['note']}")
                put(f"{platform}/safe_area.json", _json({
                    "platform": platform, "ratios": preset["safe_area"],
                    "note": "经验值，须真机校准；比例为画面宽高占比"}))
                for c, a, cover in selected[platform]:
                    base = f"{platform}/{c.id}/"
                    video, digest, dar = stage(a, required=True)
                    zf.write(video, base + "video.mp4", compress_type=zipfile.ZIP_STORED)
                    members[base + "video.mp4"] = digest
                    aspect = f"{dar.numerator}:{dar.denominator}" if dar else None
                    aspect_ok = bool(dar and dar == _ratio(preset["aspect"]))
                    if not aspect_ok:
                        blockers.append(f"{base}实测画幅 {aspect or '无法确认'} 与 {preset['aspect']} "
                                        "不匹配或无法核验，请按平台规格重渲染")
                    prov = sources[c.id]
                    artifact_meta = a.meta or {}
                    if artifact_meta.get("mock"):
                        blockers.append(f"{base}模拟渲染，仅供演示")
                    if issue := provenance_issue(prov):
                        blockers.append(f"{base}{issue}")
                    if not aigc_check(artifact_meta)["ok"]:
                        blockers.append(f"{base}缺少 AIGC 标识")
                    if issue := subtitle_delivery_issue(artifact_meta):
                        blockers.append(f"{base}{issue}")
                    cover_source = stage(cover, required=False) if cover else None
                    if cover_source:
                        zf.write(cover_source[0], base + "cover.jpg", compress_type=zipfile.ZIP_STORED)
                        members[base + "cover.jpg"] = cover_source[1]
                    title, t_over = fit_text(c.title or "", preset["title_max"])
                    caption, c_over = fit_text(c.caption or "", preset["caption_max"])
                    put(base + "title.txt", title.encode())
                    put(base + "caption.txt", caption.encode())
                    if t_over:
                        put(base + "title_full.txt", (c.title or "").encode())
                    if c_over:
                        put(base + "caption_full.txt", (c.caption or "").encode())
                    if t_over or c_over:
                        notices.append(f"{base}文案超限已截断，超限字段的原文单独保留")
                    meta = {"platform": platform, "candidate_id": c.id, "review_revision_id": c.id,
                            "source_candidate_id": c.parent_id, "content_id": a.content_id,
                            "aspect_expected": preset["aspect"], "aspect_actual": aspect,
                            "aspect_ok": aspect_ok, "cover_ratio_expected": preset["cover_ratio"],
                            "title_overflow": t_over, "caption_overflow": c_over,
                            "source_artifact_id": a.id, "video_sha256": digest,
                            "cover_artifact_id": cover.id if cover_source else None,
                            "license_status": lic["status"], "engine_provenance": prov}
                    put(base + "meta.json", _json(meta))
                    entries.append(meta)
            status = "draft_only" if blockers else "ready"
            manifest = {"schema_version": 1, "export_id": export_id, "project_id": project_id,
                        "platforms": list(presets), "review_revision_ids": revisions,
                        "entries": entries, "status": status, "blocking_reasons": blockers,
                        "warnings": blockers + notices, "members_sha256": members}
            zf.writestr("manifest.json", _json(manifest))
        receipt = {"platforms": list(presets), "clips": len(revisions), "export_id": export_id,
                   "zip_path": str(final), "zip_bytes": tmp_zip.stat().st_size,
                   "zip_sha256": _sha(tmp_zip), "status": status, "ready_to_publish": not blockers,
                   "warnings": blockers + notices, "blocking_reasons": blockers,
                   "safe_area_note": "安全区为经验值，须真机校准"}
        # Freeze the decision at the instant the artifact is registered, not across slow I/O.
        from sqlalchemy import text
        try:
            with sf.begin() as s:
                if s.get_bind().dialect.name == "sqlite":
                    s.execute(text("BEGIN IMMEDIATE"))
                if [c.id for c in s.scalars(_adopted(project_id))] != revisions:
                    raise PackError("打包期间审核决定已更改，请重新打包")
                row = StudioArtifact(project_id=project_id, kind="publish_pack",
                                     file_path=str(final), size_bytes=receipt["zip_bytes"],
                                     meta=receipt)
                s.add(row)
                s.flush()
                artifact_id = row.id
                os.replace(tmp_zip, final)
        except BaseException:
            final.unlink(missing_ok=True)
            raise
    return {**receipt, "artifact_id": artifact_id}
