"""交付身份与真实媒体检查；正式包不信任文件名、画幅开关或仅有的数据库记录。"""

from __future__ import annotations

import hashlib
import json
import math
import subprocess
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from studio.models import StudioCandidate, StudioReviewHead, StudioTranscript

DELIVERY_SCHEMA = 1
COPY_BLOCK_BYTES = 1024 * 1024


class DeliveryError(RuntimeError):
    pass


def canonical_hash(value) -> str:
    return hashlib.sha256(
        json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def file_hash(path: str | Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as f:
        for block in iter(lambda: f.read(COPY_BLOCK_BYTES), b""):
            digest.update(block)
    return digest.hexdigest()


def newest_transcript(s: Session, material_id: str) -> StudioTranscript | None:
    return s.execute(
        select(StudioTranscript).where(StudioTranscript.material_id == material_id)
        .order_by(StudioTranscript.created_at.desc(), StudioTranscript.id.desc()).limit(1)
    ).scalar_one_or_none()


def media_revision(
    c: StudioCandidate, head: StudioReviewHead | None, source_fingerprint: str,
    transcript: StudioTranscript | None,
) -> str:
    return canonical_hash({
        "candidate": c.id, "revision": head.media_revision if head else 0,
        "source": source_fingerprint, "transcript": transcript.id if transcript else None,
        "start": c.start_ms, "end": c.end_ms, "title": c.title, "quote": c.quote,
        "hook_plan": c.hook_plan, "rank": c.rank_score,
    })


def check_encoded_media(
    path: str | Path, expected_width: int, expected_height: int, *,
    expected_duration: float, expect_aigc_metadata: bool = False,
) -> dict:
    """核对真实 MP4 双轨、方像素与时长，并完整解码（不是只读容器头）。"""
    file_path = Path(path)
    try:
        if not file_path.is_file() or file_path.stat().st_size < 1000:
            raise DeliveryError("成片文件缺失或过小")
        probe = subprocess.run(
            [
                "ffprobe", "-v", "error", "-protocol_whitelist", "file",
                "-show_format", "-show_streams", "-of", "json", str(file_path),
            ],
            capture_output=True, check=True, timeout=30,
        )
        data = json.loads(probe.stdout)
        container = data["format"]
        video = next(
            stream for stream in data["streams"]
            if stream["codec_type"] == "video" and not stream.get("disposition", {}).get("attached_pic")
        )
        audio = next(stream for stream in data["streams"] if stream["codec_type"] == "audio")
        duration = float(container["duration"])
        size = (int(video["width"]), int(video["height"]))
        if "mp4" not in container.get("format_name", "").split(","):
            raise DeliveryError("成片不是 MP4 容器")
        if (
            not math.isfinite(duration) or not math.isfinite(expected_duration)
            or duration <= 0 or expected_duration <= 0 or abs(duration - expected_duration) > 0.25
        ):
            raise DeliveryError(f"成片时长不匹配（实测 {duration:.3f}s）")
        if (
            size != (expected_width, expected_height)
            or video.get("sample_aspect_ratio") != "1:1"
            or any(int(side.get("rotation", 0)) % 360 for side in video.get("side_data_list", []))
        ):
            raise DeliveryError(
                f"实测画幅 {size[0]}×{size[1]} 与目标 {expected_width}×{expected_height} 不匹配"
            )
        if video.get("codec_name") != "h264" or audio.get("codec_name") != "aac":
            raise DeliveryError("成片音视频编码须为 H.264 + AAC")
        aigc_metadata = str((container.get("tags") or {}).get("comment", "")).startswith("AIGC:")
        if expect_aigc_metadata and not aigc_metadata:
            raise DeliveryError("成片缺少可核对的 AIGC 元数据标识")
        subprocess.run(
            [
                "ffmpeg", "-nostdin", "-v", "error", "-xerror", "-protocol_whitelist", "file",
                "-i", str(file_path), "-map", "0:v:0", "-map", "0:a:0", "-f", "null", "-",
            ],
            capture_output=True, check=True, timeout=300,
        )
        return {
            "width": size[0], "height": size[1], "duration_s": round(duration, 3),
            "video_codec": "h264", "audio_codec": "aac", "decode_verified": True,
            "aigc_metadata": aigc_metadata,
        }
    except (KeyError, StopIteration, TypeError, ValueError, OSError, subprocess.SubprocessError) as e:
        raise DeliveryError(f"成片不可完整读取或解码（{type(e).__name__}）") from e
