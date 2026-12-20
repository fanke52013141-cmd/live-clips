"""Smart portrait face-framing adapter reusing backend's bundled YuNet ONNX model.

Samples representative frames within a clip, detects faces with OpenCV YuNet,
and returns a normalized horizontal center (0..1) so portrait cropping tracks
the active speaker instead of blindly center-cropping.

Gracefully returns None (fallback to center_crop_v1) if cv2 or the ONNX model
is unavailable or no confident face is found.
"""
from __future__ import annotations

from pathlib import Path

_YUNET_MODEL = (
    Path(__file__).resolve().parents[2]
    / "backend"
    / "assets"
    / "models"
    / "face_detection_yunet_2023mar.onnx"
)


def framing_available() -> tuple[bool, str]:
    try:
        import cv2  # noqa: F401
    except ImportError:
        return False, "opencv-python-headless 未安装"
    if not _YUNET_MODEL.is_file():
        return False, f"YuNet 人脸模型缺失: {_YUNET_MODEL}"
    return True, ""


def sample_face_center_x(
    video_path: str | Path,
    start_s: float,
    end_s: float,
    *,
    num_samples: int = 5,
    min_score: float = 0.65,
) -> tuple[float | None, dict]:
    """Sample frames in [start_s, end_s] and return (median_face_cx_0_to_1, meta)."""
    ok, reason = framing_available()
    if not ok:
        return None, {"mode": "center_crop_v1", "fallback_reason": reason}

    import cv2

    cap = cv2.VideoCapture(str(video_path))
    if not cap.isOpened():
        return None, {"mode": "center_crop_v1", "fallback_reason": "无法打开视频文件"}

    centers: list[float] = []
    opening_face_found = False
    dur = max(0.1, end_s - start_s)
    timestamps = [
        start_s + dur * (i + 0.5) / max(1, num_samples) for i in range(max(1, num_samples))
    ]
    # Always probe opening 1.0s for visual hook check
    opening_t = min(end_s, start_s + min(1.0, dur * 0.25))
    probe_times = [opening_t, *timestamps]

    detector = None
    try:
        for idx, t in enumerate(probe_times):
            cap.set(cv2.CAP_PROP_POS_MSEC, t * 1000.0)
            ret, frame = cap.read()
            if not ret or frame is None:
                continue
            h, w = frame.shape[:2]
            if w <= 0 or h <= 0:
                continue
            scale = min(1.0, 480.0 / w)
            sw, sh = max(32, int(w * scale)), max(32, int(h * scale))
            resized = cv2.resize(frame, (sw, sh)) if scale < 1.0 else frame
            if detector is None:
                detector = cv2.FaceDetectorYN.create(
                    str(_YUNET_MODEL), "", (sw, sh), min_score, 0.3, 5000
                )
            else:
                detector.setInputSize((sw, sh))
            _, faces = detector.detect(resized)
            if faces is None or len(faces) == 0:
                continue
            # Pick highest-confidence / largest primary face
            best = max(faces, key=lambda f: float(f[2] * f[3]) * float(f[-1]))
            cx = (float(best[0]) + float(best[2]) * 0.5) / sw
            cx = max(0.15, min(0.85, cx))
            if idx == 0:
                opening_face_found = True
            centers.append(cx)
    finally:
        cap.release()

    if not centers:
        return None, {
            "mode": "center_crop_v1",
            "fallback_reason": "未检测到高置信人脸",
            "opening_face_found": False,
        }
    centers.sort()
    median_cx = round(centers[len(centers) // 2], 4)
    return median_cx, {
        "mode": "smart_face_yunet",
        "face_cx": median_cx,
        "samples_hit": len(centers),
        "opening_face_found": opening_face_found,
    }


def portrait_crop_filter(
    pw: int, ph: int, face_cx: float | None = None
) -> str:
    """Build FFmpeg scale+crop filter centered on face_cx (0..1) when available."""
    base = f"scale={pw}:{ph}:force_original_aspect_ratio=increase"
    if face_cx is None:
        return f"{base},crop={pw}:{ph},setsar=1"
    # Clamp crop x inside [0, iw - pw] while centering around iw * face_cx
    expr_x = f"max(0,min(iw-{pw},iw*{face_cx:.4f}-{pw}/2))"
    return f"{base},crop={pw}:{ph}:'{expr_x}':(ih-{ph})/2,setsar=1"
