"""从当前批准决定生成独立、不可变且可证明的发布 ZIP。"""
from __future__ import annotations

import hashlib
import json
import os
import zipfile
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from studio.compliance.report import aigc_check, lint_text
from studio.export.delivery import (
    COPY_BLOCK_BYTES,
    DELIVERY_SCHEMA,
    DeliveryError,
    canonical_hash,
    file_hash,
    media_revision,
    newest_transcript,
)
from studio.export.platforms import fit_text, get_platform
from studio.export.rights import rights_snapshot
from studio.models import StudioArtifact, StudioMaterial, StudioProject, StudioTask
from studio.review_service import begin_review_write, current_decisions, lock_review_project


class PackError(DeliveryError):
    pass


class PackConflict(PackError):
    """项目/成片改变；旧历史包不会被迁移成当前可交付包。"""


@dataclass(frozen=True)
class PackItem:
    platform: str
    candidate_id: str
    review_revision: int
    title: str
    caption: str
    source_artifact_id: str
    content_id: str | None
    render_id: str
    source_path: str
    source_sha256: str
    media: dict
    cover_path: str | None
    cover_sha256: str | None
    aigc: dict

    def identity(self) -> dict:
        return {
            "platform": self.platform, "candidate_id": self.candidate_id,
            "review_revision": self.review_revision, "title": self.title, "caption": self.caption,
            "source_artifact_id": self.source_artifact_id, "content_id": self.content_id,
            "render_id": self.render_id, "sha256": self.source_sha256, "media": self.media,
            "cover_sha256": self.cover_sha256, "aigc": self.aigc,
        }


@dataclass(frozen=True)
class PackSnapshot:
    items: list[PackItem]
    rights: list[dict]
    demo: bool

    def signature(self) -> str:
        return canonical_hash({
            "items": [item.identity() for item in self.items], "rights": self.rights, "demo": self.demo,
        })


def _pack_presets(platforms: list[str]) -> dict:
    if not platforms:
        raise PackError("请至少选择一个目标平台")
    return {platform: get_platform(platform) for platform in sorted(set(platforms))}


def _collect(s: Session, project_id: str, presets: dict, *, demo: bool) -> PackSnapshot:
    project = s.get(StudioProject, project_id)
    if project is None:
        raise PackError(f"项目不存在: {project_id}")
    material = s.get(StudioMaterial, project.material_id)
    if material is None:
        raise PackError("当前项目缺少素材")
    clips = current_decisions(s, project_id, approved_only=True)
    if not clips:
        raise PackError("无可打包候选：请先采纳片段并渲染成片")
    tr = newest_transcript(s, material.id)
    ids = [c.id for c, _ in clips]
    # 只接受完整成功批次中的产物。渲染取消/失败后留下的局部预览不可进入交付。
    done = set(s.execute(select(StudioTask.id).where(
        StudioTask.project_id == project_id, StudioTask.kind == "render", StudioTask.status == "done",
    )).scalars())
    artifacts = s.execute(
        select(StudioArtifact).where(
            StudioArtifact.project_id == project_id, StudioArtifact.candidate_id.in_(ids),
            StudioArtifact.kind.in_(["mp4", "cover"]),
            StudioArtifact.platform.in_(presets),
        ).order_by(StudioArtifact.created_at.desc(), StudioArtifact.id.desc())
    ).scalars().all()
    videos: dict[tuple[str, str], list[StudioArtifact]] = {}
    covers: dict[str, StudioArtifact] = {}
    for row in artifacts:
        if row.kind == "mp4":
            videos.setdefault((row.platform, row.candidate_id), []).append(row)
        else:
            video_id = (row.meta or {}).get("source_artifact_id")
            if video_id:
                covers.setdefault(video_id, row)

    expected_mode = "demo" if demo else "production"
    rights = []
    items = []
    for platform, preset in presets.items():
        if not demo:
            try:
                rights.append(rights_snapshot(s, material, platform))
            except DeliveryError as e:
                raise PackError(str(e)) from e
        for c, head in clips:
            name = f"{preset['name']} / {c.title or c.id[:8]}"
            revision = media_revision(c, head, material.fingerprint, tr)
            matching = [
                (a, (a.meta or {}).get("delivery") or {})
                for a in videos.get((platform, c.id), [])
            ]
            current = next(
                ((a, d) for a, d in matching
                 if d.get("render_id") in done and d.get("media_revision") == revision
                 and d.get("mode") == expected_mode),
                None,
            )
            if current is None:
                if not demo and any(d.get("mode") == "demo" for _, d in matching):
                    raise PackError(f"{name}：当前没有正式成片。演示结果不能发布，请使用真实分析后按平台重渲染")
                verb = "开启演示模式后" if demo else ""
                raise PackError(f"{name}：缺少当前版本成片，请{verb}按 {preset['aspect']} 渲染")
            a, delivery = current
            meta = a.meta or {}
            media = delivery.get("media") or {}
            if (
                delivery.get("schema") != DELIVERY_SCHEMA or meta.get("mock") or not delivery.get("sha256")
                or media.get("decode_verified") is not True
            ):
                raise PackError(f"{name}：成片没有通过完整解码校验，请重渲染（模拟占位文件不能打包）")
            if (media.get("width"), media.get("height")) != (preset["width"], preset["height"]):
                raise PackError(f"{name}：实测画幅不符合 {preset['aspect']}，请重渲染")
            if demo and not meta.get("demo_watermark"):
                raise PackError(f"{name}：缺少视频演示角标，请开启演示模式后重渲染")
            check = aigc_check(meta)
            if not check["ok"] or (check["required"] and not media.get("aigc_metadata")):
                raise PackError(f"{name}：AI 生成内容缺少角标或元数据标识，请重渲染")
            cover = covers.get(a.id)
            items.append(PackItem(
                platform=platform, candidate_id=c.id, review_revision=head.revision if head else 0,
                title=c.title or "", caption=c.caption or "", source_artifact_id=a.id,
                content_id=a.content_id, render_id=delivery["render_id"], source_path=a.file_path,
                source_sha256=delivery["sha256"], media=media,
                cover_path=cover.file_path if cover else None,
                cover_sha256=(cover.meta or {}).get("sha256") if cover else None, aigc=check,
            ))
    # 审核页排序变动不影响发布身份。
    items.sort(key=lambda item: (item.platform, item.candidate_id))
    return PackSnapshot(items=items, rights=rights, demo=demo)


def _put_file(zf: zipfile.ZipFile, arcname: str, path: str, expected_sha256: str) -> None:
    digest = hashlib.sha256()
    try:
        with Path(path).open("rb") as source, zf.open(arcname, "w", force_zip64=True) as target:
            for block in iter(lambda: source.read(COPY_BLOCK_BYTES), b""):
                digest.update(block)
                target.write(block)
    except OSError as e:
        raise PackError(f"{arcname} 缺失或不可读，请重新渲染") from e
    if digest.hexdigest() != expected_sha256:
        raise PackError(f"{arcname} 已变化，无法交付，请重新渲染")


def _put_json(zf: zipfile.ZipFile, arcname: str, value: dict) -> None:
    zf.writestr(arcname, json.dumps(value, ensure_ascii=False, indent=2))


def build_pack(
    sf: sessionmaker[Session], project_id: str, platforms: list[str], out_dir: str | Path, *,
    demo: bool = False,
) -> dict:
    presets = _pack_presets(platforms)
    with sf() as s:
        snapshot = _collect(s, project_id, presets, demo=demo)
    signature = snapshot.signature()
    pack_id = str(uuid4())
    prefix = "DEMO_NOT_FOR_PUBLICATION" if demo else "publish_pack"
    root = Path(out_dir).resolve()
    root.mkdir(parents=True, exist_ok=True)
    final = root / f"{prefix}_{project_id[:8]}_{pack_id}.zip"
    safe_area_note = "安全区为经验值，须真机校准"
    warnings: list[str] = []
    entries = []
    with TemporaryDirectory(prefix=".building-", dir=root) as tmp:
        pending = Path(tmp) / "pack.zip"
        # 视频本身已经压缩；存储模式不浪费时间二次压缩。
        with zipfile.ZipFile(pending, "w", zipfile.ZIP_STORED) as zf:
            if demo:
                zf.writestr("DEMO_NOT_FOR_PUBLICATION.txt", "演示专用，不得发布；不代表真实内容、分析或素材授权。")
            for pname, preset in presets.items():
                _put_json(zf, f"{pname}/safe_area.json", {
                    "platform": pname, "ratios": preset["safe_area"], "note": safe_area_note,
                })
            for item in snapshot.items:
                pname, cid = item.platform, item.candidate_id
                if Path(cid).name != cid or "/" in cid or "\\" in cid or cid in ("", ".", ".."):
                    raise PackError("候选标识不合法")
                preset = presets[pname]
                sub = f"{pname}/{cid}"
                _put_file(zf, f"{sub}/video.mp4", item.source_path, item.source_sha256)
                if item.cover_path and item.cover_sha256:
                    try:
                        if file_hash(item.cover_path) != item.cover_sha256:
                            raise OSError("cover hash mismatch")
                    except OSError:
                        warnings.append(f"{pname}/{cid}：封面缺失或已变更，未打包")
                    else:
                        _put_file(zf, f"{sub}/cover.jpg", item.cover_path, item.cover_sha256)
                else:
                    warnings.append(f"{pname}/{cid}：没有当前成片的配套封面，请人工检查")
                title, t_over = fit_text(item.title, preset["title_max"])
                caption, c_over = fit_text(item.caption, preset["caption_max"])
                zf.writestr(f"{sub}/title.txt", title)
                zf.writestr(f"{sub}/caption.txt", caption)
                if t_over:
                    zf.writestr(f"{sub}/title_full.txt", item.title)
                if c_over:
                    zf.writestr(f"{sub}/caption_full.txt", item.caption)
                if t_over or c_over:
                    warnings.append(f"{pname}/{cid}：文案超限已截断，保留原文供人工复核")
                if lint_text(title) or lint_text(caption):
                    warnings.append(f"{pname}/{cid}：标题或文案命中敏感词提示，请发布前人工复核")
                identity = item.identity()
                identity.pop("title")
                identity.pop("caption")
                _put_json(zf, f"{sub}/meta.json", {
                    **identity, "aspect_expected": preset["aspect"], "aspect_ok": True,
                    "cover_ratio_expected": preset["cover_ratio"],
                    "title_overflow": t_over, "caption_overflow": c_over, "demo": demo,
                })
                entries.append(identity)
            _put_json(zf, "manifest.json", {
                "schema": DELIVERY_SCHEMA, "pack_id": pack_id, "project_id": project_id,
                "snapshot": signature, "demo": demo, "platforms": list(presets),
                "rights": snapshot.rights, "entries": entries, "warnings": warnings,
            })
        digest = file_hash(pending)
        receipt = {
            "schema": DELIVERY_SCHEMA, "artifact_id": pack_id, "demo": demo,
            "snapshot": signature, "sha256": digest, "platforms": list(presets),
            "clips": len({item.candidate_id for item in snapshot.items}),
            "platform_variants": len(snapshot.items), "zip_path": str(final),
            "zip_bytes": pending.stat().st_size, "warnings": warnings,
            "safe_area_note": safe_area_note,
        }
        # 文件准备完成后锁定一次短事务，重新验证审核/授权/渲染快照，再登记不可变包。
        # 下载时仍核对一次，后续撤回、授权失效或重新渲染不会把旧包当成当前发布包。
        promoted = False
        try:
            with sf() as s:
                begin_review_write(s)
                lock_review_project(s, project_id)
                try:
                    verify = _collect(s, project_id, presets, demo=demo)
                except PackError as e:
                    raise PackConflict(f"打包期间项目状态已改变：{e}") from e
                if verify.signature() != signature:
                    raise PackConflict("打包期间审核、授权或成片已更新，请重新打包")
                os.replace(pending, final)
                promoted = True
                s.add(StudioArtifact(
                    id=pack_id, project_id=project_id, kind="publish_pack", file_path=str(final),
                    size_bytes=receipt["zip_bytes"], meta=receipt,
                ))
                s.commit()
        except Exception:
            if promoted:
                final.unlink(missing_ok=True)
            raise
    return receipt


def validate_pack_download(s: Session, row: StudioArtifact) -> None:
    receipt = row.meta or {}
    if receipt.get("schema") != DELIVERY_SCHEMA or not receipt.get("snapshot") or not receipt.get("sha256"):
        raise PackConflict("历史包没有交付校验，请重新打包")
    try:
        snapshot = _collect(
            s, row.project_id, _pack_presets(receipt["platforms"]), demo=receipt.get("demo") is True,
        )
        if snapshot.signature() != receipt["snapshot"]:
            raise PackConflict("审核决定、授权或成片已发生变化，请重新打包")
        if file_hash(row.file_path) != receipt["sha256"]:
            raise PackConflict("发布包内容已变化，请重新打包")
    except (KeyError, ValueError, OSError, PackError) as e:
        raise PackConflict(f"本包不可再下载：{e}") from e
