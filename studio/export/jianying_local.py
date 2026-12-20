"""纯本地剪映多轨草稿导出器（零 Docker，无需 capcut-mate 服务）。

直接消费 TimelineSpec / 渲染回执，在本地目录生成标准剪映专业版草稿结构：
- draft_content.json（含 5-6 条独立可编辑轨道：主视频+微推镜缩放、对白字幕、钩子/金句花字、转场音效、情绪 BGM）
- draft_meta_info.json（剪映草稿索引元数据）

可直接将生成的草稿文件夹放入剪映草稿目录（JianyingPro Drafts）打开精修。
"""
from __future__ import annotations

import json
import time
import uuid
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from studio.export.draft_service import _remap_sentence_times
from studio.models import StudioArtifact, StudioCandidate, StudioMaterial, StudioProject
from studio.pipeline.editlist import TimelineBlock, TimelineSpec


def _uid() -> str:
    return uuid.uuid4().hex.upper()


def _us(ms: int) -> int:
    return max(0, int(ms)) * 1000


def _make_text_material(text: str, *, font_size: float = 8.0, color: tuple[float, float, float] = (1.0, 1.0, 1.0)) -> dict:
    mid = _uid()
    content = json.dumps(
        {
            "text": text,
            "styles": [
                {
                    "fill": {"content": {"solid": {"color": list(color)}}},
                    "size": font_size,
                    "range": [0, len(text)],
                }
            ],
        },
        ensure_ascii=False,
    )
    return {
        "id": mid,
        "type": "text",
        "content": content,
        "alignment": 1,
        "font_size": font_size,
    }


def export_timeline_to_jianying(
    draft_dir: str | Path,
    *,
    draft_name: str,
    timeline: TimelineSpec,
    width: int = 1080,
    height: int = 1920,
    fps: float = 30.0,
    captions: list[dict] | None = None,
    hook_text: str | None = None,
    bgm_path: str | None = None,
    bgm_volume: float = 0.14,
) -> dict:
    """将 TimelineSpec 导出为本地剪映多轨草稿目录，返回导出回执。"""
    root = Path(draft_dir)
    root.mkdir(parents=True, exist_ok=True)

    videos_mat: list[dict] = []
    audios_mat: list[dict] = []
    texts_mat: list[dict] = []
    speeds_mat: list[dict] = []

    video_segments: list[dict] = []
    subtitle_segments: list[dict] = []
    hook_segments: list[dict] = []
    sfx_segments: list[dict] = []
    bgm_segments: list[dict] = []

    cursor_ms = 0
    for blk in timeline.blocks:
        out_dur_ms = blk.output_duration_ms
        if out_dur_ms <= 0:
            continue
        vid_id = _uid()
        spd_id = _uid()
        src_dur_ms = max(1, blk.end_ms - blk.start_ms)
        videos_mat.append(
            {
                "id": vid_id,
                "type": "video",
                "path": str(Path(blk.source_path).resolve()) if blk.source_path else "",
                "material_name": Path(blk.source_path).name if blk.source_path else f"{blk.kind}.mp4",
                "duration": _us(max(blk.end_ms, src_dur_ms)),
                "width": width,
                "height": height,
            }
        )
        speeds_mat.append({"id": spd_id, "type": "speed", "mode": 0, "speed": float(blk.speed)})
        video_segments.append(
            {
                "id": _uid(),
                "material_id": vid_id,
                "extra_material_refs": [spd_id],
                "source_timerange": {"start": _us(blk.start_ms), "duration": _us(src_dur_ms)},
                "target_timerange": {"start": _us(cursor_ms), "duration": _us(out_dur_ms)},
                "speed": float(blk.speed),
                "volume": 0.0 if blk.audio_mode == "mute" else 1.0,
                "clip": {
                    "scale": {"x": float(blk.zoom), "y": float(blk.zoom)},
                    "transform": {"x": 0.0, "y": 0.0},
                    "rotation": 0.0,
                    "alpha": 1.0,
                },
                "extra_meta": {"kind": blk.kind},
            }
        )
        # 暴论前置/闪现转场音效标记轨
        if blk.transition_sfx:
            sfx_id = _uid()
            audios_mat.append(
                {
                    "id": sfx_id,
                    "type": "sound",
                    "name": f"sfx_{blk.transition_sfx}",
                    "path": "",
                    "duration": _us(300),
                }
            )
            sfx_start = max(0, cursor_ms + out_dur_ms - 150)
            sfx_segments.append(
                {
                    "id": _uid(),
                    "material_id": sfx_id,
                    "source_timerange": {"start": 0, "duration": _us(300)},
                    "target_timerange": {"start": _us(sfx_start), "duration": _us(300)},
                    "volume": 0.55,
                }
            )
        if blk.overlay_tag:
            tm = _make_text_material(blk.overlay_tag, font_size=11.0, color=(1.0, 0.9, 0.2))
            texts_mat.append(tm)
            hook_segments.append(
                {
                    "id": _uid(),
                    "material_id": tm["id"],
                    "target_timerange": {"start": _us(cursor_ms), "duration": _us(out_dur_ms)},
                    "clip": {"transform": {"x": 0.0, "y": 0.65}},
                }
            )
        cursor_ms += out_dur_ms

    total_ms = cursor_ms

    # 对白字幕轨
    for cap in captions or []:
        st, en = int(cap["start_ms"]), int(cap["end_ms"])
        text = str(cap.get("text") or "").strip()
        if not text or en <= st:
            continue
        tm = _make_text_material(text, font_size=7.5, color=(1.0, 1.0, 1.0))
        texts_mat.append(tm)
        subtitle_segments.append(
            {
                "id": _uid(),
                "material_id": tm["id"],
                "target_timerange": {"start": _us(st), "duration": _us(en - st)},
                "clip": {"transform": {"x": 0.0, "y": -0.72}},
            }
        )

    # 开头钩子贴片花字轨
    if hook_text:
        tm = _make_text_material(hook_text, font_size=12.0, color=(1.0, 0.85, 0.15))
        texts_mat.append(tm)
        hook_segments.append(
            {
                "id": _uid(),
                "material_id": tm["id"],
                "target_timerange": {"start": 0, "duration": _us(min(2200, max(500, total_ms)))},
                "clip": {"transform": {"x": 0.0, "y": 0.68}},
            }
        )

    # 情绪 BGM 轨（低音量铺底）
    if bgm_path and total_ms > 0:
        bgm_id = _uid()
        audios_mat.append(
            {
                "id": bgm_id,
                "type": "music",
                "name": Path(bgm_path).name,
                "path": str(Path(bgm_path).resolve()),
                "duration": _us(total_ms),
            }
        )
        bgm_segments.append(
            {
                "id": _uid(),
                "material_id": bgm_id,
                "source_timerange": {"start": 0, "duration": _us(total_ms)},
                "target_timerange": {"start": 0, "duration": _us(total_ms)},
                "volume": float(bgm_volume),
            }
        )

    tracks = [
        {"id": _uid(), "type": "video", "name": "main_video", "segments": video_segments},
        {"id": _uid(), "type": "text", "name": "subtitles", "segments": subtitle_segments},
        {"id": _uid(), "type": "text", "name": "hook_titles", "segments": hook_segments},
        {"id": _uid(), "type": "audio", "name": "transition_sfx", "segments": sfx_segments},
        {"id": _uid(), "type": "audio", "name": "mood_bgm", "segments": bgm_segments},
    ]

    draft_id = _uid()
    now_us = int(time.time() * 1_000_000)
    draft_content = {
        "id": draft_id,
        "version": 360000,
        "fps": float(fps),
        "duration": _us(total_ms),
        "canvas_config": {"width": width, "height": height, "ratio": "9:16" if height > width else "16:9"},
        "materials": {
            "videos": videos_mat,
            "audios": audios_mat,
            "texts": texts_mat,
            "speeds": speeds_mat,
        },
        "tracks": tracks,
    }
    draft_meta = {
        "draft_id": draft_id,
        "draft_name": draft_name,
        "draft_fold_path": str(root.resolve()),
        "draft_root_path": str(root.parent.resolve()),
        "tm_draft_create": now_us,
        "tm_draft_modified": now_us,
        "tm_duration": _us(total_ms),
        "draft_materials": [{"type": 0, "value": videos_mat}],
    }

    content_path = root / "draft_content.json"
    meta_path = root / "draft_meta_info.json"
    content_path.write_text(json.dumps(draft_content, ensure_ascii=False, indent=2), encoding="utf-8")
    meta_path.write_text(json.dumps(draft_meta, ensure_ascii=False, indent=2), encoding="utf-8")

    return {
        "draft_id": draft_id,
        "draft_name": draft_name,
        "draft_dir": str(root),
        "content_path": str(content_path),
        "meta_path": str(meta_path),
        "duration_ms": total_ms,
        "tracks": {t["name"]: len(t["segments"]) for t in tracks},
    }


def export_project_local_jianying(
    sf: sessionmaker[Session],
    project_id: str,
    out_root: str | Path,
    *,
    portrait: bool = True,
) -> dict:
    """将项目内已采纳 clips1（及其渲染剪辑决策）导出为本地多轨剪映草稿。"""
    from studio.engines.cache import project_transcript
    from studio.export.capcut_mate import DraftError
    from studio.review_service import current_review_condition

    with sf() as s:
        project = s.get(StudioProject, project_id)
        if project is None:
            raise DraftError(f"项目不存在: {project_id}")
        mat = s.get(StudioMaterial, project.material_id)
        source_path = mat.file_path if mat else ""
        adopted = s.execute(
            select(StudioCandidate).where(
                StudioCandidate.project_id == project_id,
                StudioCandidate.layer == "clips1",
                StudioCandidate.adopted.is_(True),
                current_review_condition(),
            )
        ).scalars().all()
        if not adopted:
            raise DraftError("无可导出候选：请先采纳 clips1")
        mp4s = {
            a.candidate_id: a
            for a in s.execute(
                select(StudioArtifact).where(
                    StudioArtifact.project_id == project_id,
                    StudioArtifact.kind == "mp4",
                )
            ).scalars().all()
        }
        tr = project_transcript(s, project)
        sentences = tr.sentences if tr else []
        clips = [(c.id, c.start_ms, c.end_ms, c.title or c.id) for c in adopted]

    width, height = (1080, 1920) if portrait else (1920, 1080)
    entries: list[dict] = []
    for cid, c_start, c_end, title in clips:
        art = mp4s.get(cid)
        meta = (art.meta or {}) if art else {}
        el = meta.get("editlist") or {}
        branding = meta.get("branding") or {}
        hooks = meta.get("hooks") or {}

        blocks: list[TimelineBlock] = []
        if branding.get("intro_video") and branding.get("intro_dur_s"):
            blocks.append(
                TimelineBlock("intro_asset", branding["intro_video"], 0, int(branding["intro_dur_s"] * 1000))
            )
        segs_raw = el.get("segments")
        if segs_raw:
            punch = bool(el.get("punch_in_zoom"))
            toggle = False
            for idx, seg in enumerate(segs_raw):
                z = 1.0
                if punch:
                    if seg["kind"] in ("cold_open", "flash"):
                        z = 1.08
                    elif idx > 0 and segs_raw[idx - 1]["kind"] == "body" and seg["start_ms"] - segs_raw[idx - 1]["end_ms"] >= 300:
                        toggle = not toggle
                        z = 1.14 if toggle else 1.0
                sfx = el.get("cold_open_sfx") if seg["kind"] == "cold_open" else ("whoosh" if seg["kind"] == "flash" else None)
                blocks.append(
                    TimelineBlock(seg["kind"], source_path or (art.file_path if art else ""), seg["start_ms"], seg["end_ms"], zoom=z, transition_sfx=sfx)
                )
        else:
            blocks.append(
                TimelineBlock("body", source_path or (art.file_path if art else ""), c_start, c_end)
            )
        if branding.get("outro_video") and branding.get("outro_dur_s"):
            blocks.append(
                TimelineBlock("outro_asset", branding["outro_video"], 0, int(branding["outro_dur_s"] * 1000))
            )

        offset_ms = int((branding.get("intro_dur_s") or 0.0) * 1000)
        captions: list[dict] = []
        for sen in sentences:
            ss, se = int(sen["start_ms"]), int(sen["end_ms"])
            if se <= c_start or ss >= c_end:
                continue
            mapped = _remap_sentence_times(meta, max(ss, c_start), min(se, c_end))
            if mapped is None:
                continue
            ms, me = mapped
            if me > ms:
                captions.append({"text": sen["text"], "start_ms": ms + offset_ms, "end_ms": me + offset_ms})

        hook_text = (hooks.get("l1_overlay") or {}).get("text")
        tl = TimelineSpec(blocks=tuple(blocks), punch_in_enabled=bool(el.get("punch_in_zoom")))
        draft_dir = Path(out_root) / f"jianying_{cid[:8]}"
        entry = export_timeline_to_jianying(
            draft_dir,
            draft_name=f"{title[:24]}_{cid[:6]}",
            timeline=tl,
            width=width,
            height=height,
            captions=captions,
            hook_text=hook_text,
            bgm_path=branding.get("bgm_path"),
        )
        entry["candidate_id"] = cid
        entries.append(entry)

    receipt = {
        "engine": "local_jianying_json",
        "zero_docker": True,
        "portrait": portrait,
        "drafts": entries,
    }
    with sf() as s:
        row = StudioArtifact(
            project_id=project_id,
            kind="draft_local",
            platform=None,
            file_path=str(out_root),
            size_bytes=0,
            meta=receipt,
        )
        s.add(row)
        s.commit()
        receipt["artifact_id"] = row.id
    return receipt
