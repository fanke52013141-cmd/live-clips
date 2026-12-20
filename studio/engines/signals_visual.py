"""视觉钩子与 3×3 九宫格接触表引擎（Batch 3.1）。

两级低成本视觉管道：
1. 纯 CPU 秒级粗扫（YuNet）：检测前 1.5s 正脸占比与画面运动，输出 visual_entry_score (0..100)。
2. 3×3 九宫格 Contact Sheet 生成：抽取前 2s(3 帧) + 峰值(3 帧) + 尾段(3 帧)，
   拼成 960×540 带时间戳水印的单张 JPEG，供多模态 VLM 极低成本复核前 3 秒视觉钩子。
"""
from __future__ import annotations

from pathlib import Path
from typing import Callable

from studio.engines.base import EngineContext, MaterialRef, ProgressFn, SignalTrack
from studio.engines.framing_adapter import framing_available, sample_face_center_x

BUCKET_MS = 5_000


def score_opening_visual(video_path: str | Path, start_s: float, end_s: float) -> dict:
    """评估候选前 1.5s 视觉钩子（人脸存在性 + 画面运动度），不可用时返回中性分 60。"""
    ok, reason = framing_available()
    if not ok:
        return {"visual_entry_score": 60.0, "opening_face_found": False, "motion": 0.0, "fallback": reason}

    import cv2
    import numpy as np

    cx, fmeta = sample_face_center_x(video_path, start_s, min(end_s, start_s + 2.0), num_samples=2)
    face_found = bool(fmeta.get("opening_face_found")) or (cx is not None)

    cap = cv2.VideoCapture(str(video_path))
    motion = 0.0
    if cap.isOpened():
        try:
            frames = []
            for dt in (0.1, 0.7, 1.3):
                t = min(end_s, start_s + dt)
                cap.set(cv2.CAP_PROP_POS_MSEC, t * 1000.0)
                ret, frm = cap.read()
                if ret and frm is not None:
                    gray = cv2.cvtColor(cv2.resize(frm, (160, 90)), cv2.COLOR_BGR2GRAY)
                    frames.append(gray.astype(np.float32))
            if len(frames) >= 2:
                diffs = [float(np.abs(frames[i] - frames[i - 1]).mean()) for i in range(1, len(frames))]
                motion = round(sum(diffs) / len(diffs), 2)
        finally:
            cap.release()

    score = 45.0
    if face_found:
        score += 35.0
    if motion >= 3.0:
        score += min(20.0, motion * 2.0)
    return {
        "visual_entry_score": round(min(100.0, score), 1),
        "opening_face_found": face_found,
        "face_cx": cx,
        "motion": motion,
    }


def build_contact_sheet(
    video_path: str | Path,
    start_s: float,
    end_s: float,
    out_jpg: str | Path,
    *,
    peak_s: float | None = None,
    tile_size: tuple[int, int] = (320, 180),
) -> Path:
    """抽取 9 帧（前 2s×3 + 峰值×3 + 尾段×3）拼成 3×3 接触表 JPEG。"""
    import cv2
    import numpy as np

    cap = cv2.VideoCapture(str(video_path))
    if not cap.isOpened():
        raise RuntimeError(f"无法打开视频生成九宫格: {video_path}")

    dur = max(0.3, end_s - start_s)
    mid = peak_s if (peak_s is not None and start_s <= peak_s <= end_s) else (start_s + dur * 0.5)
    open_ts = [start_s + min(dur * 0.25, x) for x in (0.1, 0.8, 1.6)]
    peak_ts = [max(start_s, min(end_s, mid + dx)) for dx in (-0.6, 0.0, 0.6)]
    tail_ts = [max(start_s, end_s - dx) for dx in (2.0, 1.0, 0.2)]
    timestamps = open_ts + peak_ts + tail_ts

    tw, th = tile_size
    canvas = np.zeros((th * 3, tw * 3, 3), dtype=np.uint8)
    try:
        for idx, t in enumerate(timestamps[:9]):
            cap.set(cv2.CAP_PROP_POS_MSEC, max(0.0, t) * 1000.0)
            ret, frame = cap.read()
            if not ret or frame is None:
                tile = np.zeros((th, tw, 3), dtype=np.uint8)
            else:
                tile = cv2.resize(frame, (tw, th))
            cv2.putText(
                tile, f"{t:.1f}s", (8, 22), cv2.FONT_HERSHEY_SIMPLEX, 0.6, (0, 255, 255), 2
            )
            r, c = divmod(idx, 3)
            canvas[r * th : (r + 1) * th, c * tw : (c + 1) * tw] = tile
    finally:
        cap.release()

    out = Path(out_jpg)
    out.parent.mkdir(parents=True, exist_ok=True)
    cv2.imwrite(str(out), canvas, [int(cv2.IMWRITE_JPEG_QUALITY), 85])
    return out


def review_contact_sheet_vlm(
    sheet_path: str | Path,
    vlm_call: Callable[[Path, str], dict],
) -> dict:
    """调用可注入的多模态 VLM 函数复核九宫格，返回视觉钩子分与建议入点偏移。"""
    prompt = (
        "这是一张 3x3 直播切片九宫格（上排前 2s、中排峰值、下排结尾）。"
        "判断前 1.5s 是否有表情丰富的人脸或明显实物/操作演示，输出 JSON："
        '{"has_expressive_face":true,"has_visual_demo":false,"visual_hook_score":8.0,'
        '"suggested_entry_shift_ms":0,"visual_summary":"..."}'
    )
    out = vlm_call(Path(sheet_path), prompt)
    return {
        "has_expressive_face": bool(out.get("has_expressive_face", False)),
        "has_visual_demo": bool(out.get("has_visual_demo", False)),
        "visual_hook_score": max(0.0, min(10.0, float(out.get("visual_hook_score", 5.0)))),
        "suggested_entry_shift_ms": int(out.get("suggested_entry_shift_ms", 0)),
        "visual_summary": str(out.get("visual_summary") or "")[:120],
    }


class VisualSignal:
    """画面运动度信号抽取器（按 5s 桶采帧计算帧差能量，纯 CPU 轻量）。"""

    name = "visual"

    def available(self, ctx: EngineContext) -> tuple[bool, str]:
        return framing_available()

    def extract(self, material: MaterialRef, progress: ProgressFn) -> SignalTrack:
        ok, _ = framing_available()
        if not ok or not material.file_path or not Path(material.file_path).is_file():
            return SignalTrack(bucket_ms=BUCKET_MS, series={})
        import cv2
        import numpy as np

        cap = cv2.VideoCapture(material.file_path)
        if not cap.isOpened():
            return SignalTrack(bucket_ms=BUCKET_MS, series={})
        n = max(1, (material.duration_ms + BUCKET_MS - 1) // BUCKET_MS)
        motion: list[float] = []
        prev = None
        try:
            for b in range(n):
                t_ms = b * BUCKET_MS + BUCKET_MS // 2
                cap.set(cv2.CAP_PROP_POS_MSEC, float(t_ms))
                ret, frame = cap.read()
                if not ret or frame is None:
                    motion.append(0.0)
                    continue
                gray = cv2.cvtColor(cv2.resize(frame, (160, 90)), cv2.COLOR_BGR2GRAY).astype(np.float32)
                val = float(np.abs(gray - prev).mean()) / 255.0 if prev is not None else 0.0
                motion.append(round(val, 4))
                prev = gray
        finally:
            cap.release()
        return SignalTrack(bucket_ms=BUCKET_MS, series={"visual_motion": tuple(motion)})
