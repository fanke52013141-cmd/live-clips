"""GPU H.264 硬件编码器真实参数探针与逐条回退（吸收 backend/video_encoder & Clips Kitty 实测经验）。

- 进程内按需探测一次：Windows/Linux 依次探测 h264_nvenc → h264_qsv → h264_amf → libx264；
  macOS 探测 h264_videotoolbox → libx264。
- 真实素材编码失败时调用 mark_broken()，当条自动原地回退 libx264，避免整批 0 产出。
- 环境变量 SLICE_STUDIO_VIDEO_ENCODER=x264 可强制软编。
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import threading

SOFTWARE = "libx264"
_lock = threading.Lock()
_chosen: str | None = None
_broken: set[str] = set()


def _candidates() -> tuple[str, ...]:
    if sys.platform == "darwin":
        return ("h264_videotoolbox",)
    return ("h264_nvenc", "h264_qsv", "h264_amf")


def video_codec_args(encoder: str) -> list[str]:
    if encoder == "h264_nvenc":
        return ["-c:v", "h264_nvenc", "-preset", "p4", "-rc", "vbr", "-cq", "21", "-pix_fmt", "yuv420p"]
    if encoder == "h264_qsv":
        return ["-c:v", "h264_qsv", "-preset", "medium", "-global_quality", "21", "-pix_fmt", "nv12"]
    if encoder == "h264_amf":
        return ["-c:v", "h264_amf", "-quality", "balanced", "-pix_fmt", "yuv420p"]
    if encoder == "h264_videotoolbox":
        return ["-c:v", "h264_videotoolbox", "-profile:v", "high", "-b:v", "6M", "-pix_fmt", "yuv420p"]
    return ["-c:v", SOFTWARE, "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p"]


def _probe_works(ffmpeg: str, encoder: str) -> bool:
    cmd = [
        ffmpeg, "-nostdin", "-v", "error",
        "-f", "lavfi", "-i", "color=c=black:s=320x568:r=30:d=0.25",
        *video_codec_args(encoder),
        "-f", "null", "-",
    ]
    try:
        return subprocess.run(cmd, capture_output=True, timeout=15).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def choose_encoder(ffmpeg_path: str | None = None) -> str:
    """探测并返回当前可用最优 H.264 编码器。"""
    global _chosen
    forced = os.environ.get("SLICE_STUDIO_VIDEO_ENCODER", "").strip().lower()
    if forced in ("x264", "libx264", "software"):
        return SOFTWARE
    ffmpeg = ffmpeg_path or shutil.which("ffmpeg")
    if not ffmpeg:
        return SOFTWARE
    with _lock:
        if _chosen is None or _chosen in _broken:
            _chosen = next(
                (enc for enc in _candidates() if enc not in _broken and _probe_works(ffmpeg, enc)),
                SOFTWARE,
            )
        return _chosen


def mark_broken(encoder: str) -> None:
    if encoder != SOFTWARE:
        with _lock:
            _broken.add(encoder)


def reset_probe() -> None:
    global _chosen
    with _lock:
        _chosen = None
        _broken.clear()
