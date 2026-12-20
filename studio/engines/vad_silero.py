"""神经 Silero VAD ONNX 封装 + 金句蓄力停顿保护（Batch 3.2）。

- 当 onnxruntime 已安装且 models_dir/silero_vad.onnx 存在时，运行真实 Silero VAD 推理。
- 否则优雅降级回自适应噪底能量 VAD（adaptive_rms_v2），并在回执如实标注后端名称。
- 内置金句前蓄力停顿保护：紧邻核心金句前 600ms 内的停顿最多压到 220ms，不破坏演讲节奏。
"""
from __future__ import annotations

import importlib.util
import subprocess
from pathlib import Path

from studio.media import estimate_noise_floor, scan_silence


def silero_available(models_dir: Path | None) -> tuple[bool, Path | None]:
    if models_dir is None:
        return False, None
    model_path = Path(models_dir) / "silero_vad.onnx"
    if not model_path.is_file():
        return False, None
    if importlib.util.find_spec("onnxruntime") is None:
        return False, None
    return True, model_path


def detect_non_speech_spans(
    source_path: str | Path,
    start_s: float,
    end_s: float,
    *,
    models_dir: Path | None = None,
    min_silence_ms: int = 300,
    speech_threshold: float = 0.5,
) -> tuple[list[tuple[int, int]], str, float]:
    """返回 (非人声静音区间 ms 列表, vad_backend_name, adaptive_energy_threshold)。"""
    ok, model_path = silero_available(models_dir)
    if ok and model_path is not None:
        try:
            spans = _run_silero_onnx(
                source_path, start_s, end_s, model_path,
                min_silence_ms=min_silence_ms, threshold=speech_threshold,
            )
            return spans, "silero_onnx", 0.01
        except Exception:
            pass  # 推理异常安全回退自适应能量 VAD

    eth = estimate_noise_floor(source_path, start_s, end_s)
    silences = scan_silence(source_path, start_s, end_s, min_d=max(0.2, min_silence_ms / 1000.0))
    return silences, "adaptive_rms_v2", eth


def _run_silero_onnx(
    source_path: str | Path,
    start_s: float,
    end_s: float,
    model_path: Path,
    *,
    min_silence_ms: int = 300,
    threshold: float = 0.5,
) -> list[tuple[int, int]]:
    import numpy as np
    import onnxruntime as ort

    r = subprocess.run(
        [
            "ffmpeg", "-nostdin", "-v", "error",
            "-ss", f"{start_s:.3f}", "-to", f"{end_s:.3f}", "-i", str(source_path),
            "-vn", "-ac", "1", "-ar", "16000", "-f", "s16le", "-",
        ],
        capture_output=True,
    )
    if r.returncode != 0:
        raise RuntimeError("Silero VAD 音频解码失败")
    pcm = np.frombuffer(r.stdout, dtype=np.int16).astype(np.float32) / 32768.0
    sess = ort.InferenceSession(str(model_path), providers=["CPUExecutionProvider"])
    state = np.zeros((2, 1, 128), dtype=np.float32)
    sr = np.array(16000, dtype=np.int64)
    chunk = 512  # 32ms @ 16kHz
    silences: list[tuple[int, int]] = []
    sil_start: int | None = None
    base_ms = int(start_s * 1000)

    for offset in range(0, len(pcm) - chunk + 1, chunk):
        frame = pcm[offset : offset + chunk].reshape(1, chunk)
        prob, state = sess.run(None, {"input": frame, "state": state, "sr": sr})
        is_speech = float(prob[0][0]) >= threshold
        t_ms = base_ms + int(offset * 1000 / 16000)
        if not is_speech and sil_start is None:
            sil_start = t_ms
        elif is_speech and sil_start is not None:
            if t_ms - sil_start >= min_silence_ms:
                silences.append((sil_start, t_ms))
            sil_start = None
    if sil_start is not None:
        end_ms = int(end_s * 1000)
        if end_ms - sil_start >= min_silence_ms:
            silences.append((sil_start, end_ms))
    return silences


def protect_quote_leadup(
    cuts: list,
    quote_start_ms: int | None,
    *,
    leadup_window_ms: int = 600,
    min_kept_pause_ms: int = 220,
) -> list:
    """保护核心金句前的蓄力停顿：避免一刀切死破坏包袱/演讲节奏。"""
    if quote_start_ms is None:
        return cuts
    from dataclasses import replace

    out = []
    for c in cuts:
        if c.end_ms <= quote_start_ms and (quote_start_ms - c.end_ms) <= leadup_window_ms:
            # 最多保留 min_kept_pause_ms 蓄力停顿
            new_end = min(c.end_ms, quote_start_ms - min_kept_pause_ms)
            if new_end > c.start_ms + 80:
                out.append(replace(c, end_ms=new_end, reason=c.reason + "（金句蓄力保护）"))
        else:
            out.append(c)
    return out
