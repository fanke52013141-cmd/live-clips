"""ffmpeg 渲染引擎（04 号方案 §10 的 P2-1 子集）。

本批实现：
1. 已采纳的入/出点原样切割；自动模式可显式启用 200ms 内吸附，偏移写回执
2. 30ms 音频淡化防爆音（afade in/out）
3. 两遍 loudnorm 响度归一（I=-14:TP=-1.5:LRA=11，第二遍用实测值 linear）
4. 逐词字幕：ASS 卡拉 OK 式高亮（当前词变色），语义断行（标点/≤12字），
   最后烧字幕（先无其他视频滤镜叠加）；竖屏 v1 为中心裁切（人物取景后续批）
5. 渲染自检：时长偏差≤0.25s、音视频流齐全、文件非空；不合格抛错不静默

明确不做（后续批）：stream-copy 快路径、人物取景竖屏、去气口、cold-open。
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

from studio.export.platforms import PLATFORMS
from studio.engines.base import (
    ArtifactRef,
    EngineContext,
    ProgressEvent,
    ProgressFn,
    RenderPlan,
    Sentence,
    Word,
)

FADE_S = 0.03
BROLL_IMAGE_S = 2.0  # L3 生图片头静帧时长（P3）
MAX_LINE_CHARS = 12
MAX_SNAP_MS = 200
CAPTION_BREAK_MS = 350  # 明显停顿分行；不提前显示下一句
_PUNCT = "，。！？、；：,.!?;:"
_HIGHLIGHT = r"{\c&H00FFFF&}"  # ASS BGR 黄色
_KEYWORD_POP = r"{\fscx118\fscy118\c&H0044FF&\t(0,120,\fscx108\fscy108)}"  # 关键词放大跳色弹跳
_NORMAL = r"{\c&HFFFFFF&\fscx100\fscy100}"


def snap_to_words(
    start_ms: int, end_ms: int, words: tuple[Word, ...] | list[Word]
) -> tuple[int, int, dict]:
    """显式辅助吸附；任一端超过上限则保留原区间，不放大用户选择。"""
    if not words:
        return start_ms, end_ms, {"snapped": False}
    starts = [w.start_ms for w in words]
    ends = [w.end_ms for w in words]
    ns = min(starts, key=lambda v: abs(v - start_ms))
    ne = min(ends, key=lambda v: abs(v - end_ms))
    if ne <= ns:  # 吸附后空区间 → 放弃吸附，保留原切点（回执记录）
        return start_ms, end_ms, {"snapped": False, "reason": "吸附后区间为空"}
    if max(abs(ns - start_ms), abs(ne - end_ms)) > MAX_SNAP_MS:
        return start_ms, end_ms, {"snapped": False, "reason": "词边界超过吸附上限",
                                   "max_offset_ms": MAX_SNAP_MS}
    return ns, ne, {
        "snapped": True,
        "start_offset_ms": abs(ns - start_ms),
        "end_offset_ms": abs(ne - end_ms),
    }


def group_lines(words: list[Word]) -> list[list[Word]]:
    """语义断行：标点收尾或超 12 字换行，不拦腰断词。"""
    lines: list[list[Word]] = []
    cur: list[Word] = []
    size = 0
    for w in words:
        if cur and w.start_ms - cur[-1].end_ms >= CAPTION_BREAK_MS:
            lines.append(cur)
            cur, size = [], 0
        cur.append(w)
        size += len(w.text)
        if (w.text and w.text[-1] in _PUNCT) or size >= MAX_LINE_CHARS:
            lines.append(cur)
            cur, size = [], 0
    if cur:
        lines.append(cur)
    return lines


def _ass_time(ms: int) -> str:
    ms = max(0, ms)
    cs = ms // 10
    h, rem = divmod(cs, 360000)
    m, rem = divmod(rem, 6000)
    s, c = divmod(rem, 100)
    return f"{h}:{m:02d}:{s:02d}.{c:02d}"


def _ass_escape(text: str) -> str:
    return text.replace("\\", "").replace("{", "(").replace("}", ")").replace("\n", " ")


def _target_portrait_size(platform: str) -> tuple[int, int]:
    # A manual portrait override on a landscape target historically means 9:16.
    preset = PLATFORMS.get(platform, {})
    if preset.get("height", 0) > preset.get("width", 0):
        return preset["width"], preset["height"]
    return 1080, 1920


def _ass_header(portrait: bool, with_hook: bool = False, with_aigc: bool = False,
                canvas_size: tuple[int, int] | None = None) -> str:
    res_x, res_y = canvas_size or ((1080, 1920) if portrait else (1920, 1080))
    font_size = 64 if portrait else 58
    margin_v = 160 if portrait else 80
    header = (
        "[Script Info]\nScriptType: v4.00+\n"
        f"PlayResX: {res_x}\nPlayResY: {res_y}\nWrapStyle: 2\n\n"
        "[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, "
        "OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, "
        "ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, "
        "Alignment, MarginL, MarginR, MarginV, Encoding\n"
        f"Style: Default,Microsoft YaHei,{font_size},&H00FFFFFF,&H0000FFFF,"
        "&H00000000,&H80000000,-1,0,0,0,100,100,0,0,1,3,0,2,60,60,"
        f"{margin_v},1\n"
    )
    if with_hook:
        # L1 贴片：上 1/3（Alignment 8 顶部居中，MarginV≈res_y/6）、大字描边
        hook_size = 96 if portrait else 80
        hook_mv = res_y // 6
        header += (
            f"Style: Hook,Microsoft YaHei,{hook_size},&H00FFFFFF,&H0000FFFF,"
            "&H00000000,&H80000000,-1,0,0,0,100,100,0,0,1,4,0,8,60,60,"
            f"{hook_mv},1\n"
        )
    if with_aigc:
        # AIGC 显式角标（P3）：右上角小字全程，半透明白+黑描边
        header += (
            "Style: AIGC,Microsoft YaHei,32,&H80FFFFFF,&H0000FFFF,"
            "&H00000000,&H80000000,0,0,0,0,100,100,0,0,1,2,0,9,40,40,40,1\n"
        )
    header += (
        "\n[Events]\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
    )
    return header


def _aigc_events(total_dur_ms: int) -> list[str]:
    """AIGC 显式角标：全程「AI生成」（显式标识义务，不可关闭）。"""
    if total_dur_ms <= 0:
        return []
    return [f"Dialogue: 2,0:00:00.00,{_ass_time(total_dur_ms)},AIGC,,0,0,0,,AI生成"]


def _hook_overlay_events(hook_overlay: dict) -> list[str]:
    """L1 贴片事件：输出时间轴 0→duration_s，淡入淡出（\\fad）。"""
    text = _ass_escape(str(hook_overlay.get("text", "")))
    if not text:
        return []
    dur_ms = int(float(hook_overlay.get("duration_s", 2.0)) * 1000)
    return [
        f"Dialogue: 1,0:00:00.00,{_ass_time(dur_ms)},Hook,,0,0,0,,{{\\fad(200,300)}}{text}"
    ]


def _ass_events(
    words: list[Word], clip_start_ms: int, clip_end_ms: int, offset_ms: int = 0,
    *, highlight_keywords: tuple[str, ...] = (),
) -> list[str]:
    """逐词高亮事件：每词一个事件，显示整行、当前词变色；命中关键词时放大跳色强调。"""
    events: list[str] = []
    kw_set = tuple(k.strip() for k in highlight_keywords if k and k.strip())
    for line in group_lines(words):
        line_start = max(line[0].start_ms, clip_start_ms)
        line_end = min(line[-1].end_ms, clip_end_ms)
        if line_end <= line_start:
            continue
        texts = [_ass_escape(w.text) for w in line]
        line_str = "".join(texts)
        kw_char_hit = [False] * len(texts)
        if kw_set:
            for kw in kw_set:
                pos = line_str.find(kw)
                if pos >= 0:
                    acc = 0
                    for idx, tk in enumerate(texts):
                        if acc + len(tk) > pos and acc < pos + len(kw):
                            kw_char_hit[idx] = True
                        acc += len(tk)
        for i, w in enumerate(line):
            ev_start = max(w.start_ms, clip_start_ms)
            # 结束于实际词尾；相邻词重叠时截到下一词开始，不把静音误作长词。
            ev_end = min(w.end_ms, clip_end_ms)
            if i + 1 < len(line):
                ev_end = min(ev_end, line[i + 1].start_ms)
            if ev_end <= ev_start:
                continue
            def _style_word(j: int, t: str) -> str:
                if j == i:
                    if kw_char_hit[j]:
                        return f"{_KEYWORD_POP}{t}{_NORMAL}"
                    return f"{_HIGHLIGHT}{t}{{\\c&HFFFFFF&}}"
                return t
            marked = "".join(_style_word(j, t) for j, t in enumerate(texts))
            events.append(
                f"Dialogue: 0,{_ass_time(ev_start - clip_start_ms + offset_ms)},"
                f"{_ass_time(ev_end - clip_start_ms + offset_ms)},Default,,0,0,0,,{marked}"
            )
    return events


def _sentence_events(sentences, start_ms: int, end_ms: int, offset_ms: int) -> list[str]:
    """只使用 ASR 提供的句级时间，不伪造词时间码。被剪区间与片头副本同样重映射。"""
    events = []
    for sentence in sentences:
        lo, hi = max(start_ms, sentence.start_ms), min(end_ms, sentence.end_ms)
        caption = _ass_escape(sentence.text).strip()
        if hi <= lo or not caption:
            continue
        # Override the header's no-wrap setting for potentially long, sentence-level text.
        events.append(
            f"Dialogue: 0,{_ass_time(lo - start_ms + offset_ms)},"
            f"{_ass_time(hi - start_ms + offset_ms)},Default,,0,0,0,,{{\\q0}}{caption}"
        )
    return events


def build_ass(
    words: list[Word], clip_start_ms: int, clip_end_ms: int, *, portrait: bool,
    hook_overlay: dict | None = None, time_offset_ms: int = 0,
    aigc_badge: bool = False, total_dur_ms: int = 0,
    sentences: tuple[Sentence, ...] = (), canvas_size: tuple[int, int] | None = None,
    highlight_keywords: tuple[str, ...] = (),
) -> str:
    """逐词高亮 ASS（无剪辑快路径）。time_offset_ms=前置段偏移（P3）。"""
    events = (_sentence_events(sentences, clip_start_ms, clip_end_ms, time_offset_ms)
              if sentences else _ass_events(words, clip_start_ms, clip_end_ms, time_offset_ms, highlight_keywords=highlight_keywords))
    if hook_overlay:
        events = _hook_overlay_events(hook_overlay) + events
    if aigc_badge:
        events = events + _aigc_events(total_dur_ms)
    return _ass_header(portrait, with_hook=bool(hook_overlay), with_aigc=aigc_badge, canvas_size=canvas_size) + "\n".join(events) + "\n"


def build_ass_segments(
    segments, words: tuple[Word, ...] | list[Word], *, portrait: bool,
    hook_overlay: dict | None = None, time_offset_ms: int = 0,
    aigc_badge: bool = False, total_dur_ms: int = 0,
    sentences: tuple[Sentence, ...] = (), canvas_size: tuple[int, int] | None = None,
    highlight_keywords: tuple[str, ...] = (),
) -> str:
    """段式 ASS（P2-2/P2-3）：每段取段内词，时间按段累计偏移到输出时间轴。

    被剪区间的词自然落选；cold_open 复制段的词在片头再次出现。
    L1 贴片事件在输出时间轴 0→2s，独立于段；time_offset_ms 为前置段偏移（P3）。
    """
    events: list[str] = []
    if hook_overlay:
        events.extend(_hook_overlay_events(hook_overlay))
    acc = time_offset_ms
    for seg in segments:
        if getattr(seg, "kind", "") == "speedup":
            acc += seg.duration_ms
            continue
        if sentences:
            events.extend(_sentence_events(sentences, seg.start_ms, seg.end_ms, acc))
        else:
            seg_words = [w for w in words if w.end_ms > seg.start_ms and w.start_ms < seg.end_ms]
            events.extend(_ass_events(seg_words, seg.start_ms, seg.end_ms, acc, highlight_keywords=highlight_keywords))
        acc += seg.duration_ms
    if aigc_badge:
        events.extend(_aigc_events(total_dur_ms))
    return _ass_header(portrait, with_hook=bool(hook_overlay), with_aigc=aigc_badge, canvas_size=canvas_size) + "\n".join(events) + "\n"


def _ass_filter_path(path: Path) -> str:
    """ffmpeg 滤镜路径转义：反斜杠→正斜杠；冒号需双反斜杠。

    滤镜字符串经两层解析（滤镜图解析器 + ass 选项解析器），每层各消耗
    一个反斜杠，故盘符冒号必须写成 ``\\\\:``（字面两个反斜杠+冒号），
    单层 ``\\:`` 会在第一层被吃掉导致路径被当作选项分隔截断。
    """
    return str(path).replace("\\", "/").replace(":", "\\\\:")


def _run(args: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(args, capture_output=True, text=True, encoding="utf-8", errors="replace")


def measure_loudness(source: str, start_s: float, end_s: float, target: float) -> dict:
    """loudnorm 第一遍：测量切片响度，返回实测参数 JSON。"""
    r = _run([
        "ffmpeg", "-nostdin", "-ss", f"{start_s:.3f}", "-to", f"{end_s:.3f}",
        "-i", source,
        "-af", f"loudnorm=I={target}:TP=-1.5:LRA=11:print_format=json",
        "-f", "null", "-",
    ])
    m = re.findall(r"\{[^{}]*\"input_i\"[^{}]*\}", r.stderr)
    if not m:
        raise RuntimeError(f"loudnorm 测量失败: {r.stderr[-500:]}")
    return json.loads(m[-1])


def scan_defects(path: str) -> list[dict]:
    """成片缺陷扫描（04 §10.10 v1）：黑屏≥0.5s / 静音≥1.5s / 冻结≥2s。

    返回问题列表写回执（警告级，不阻断交付）；主体出框需人脸检测，后续批。
    """
    r = _run([
        "ffmpeg", "-nostdin", "-v", "info", "-i", path,
        "-vf", "blackdetect=d=0.5:pix_th=0.10,freezedetect=n=-60dB:d=2",
        "-af", "silencedetect=n=-45dB:d=1.5",
        "-f", "null", "-",
    ])
    if r.returncode != 0:
        return [{"type": "scan_failed", "detail": r.stderr[-200:]}]
    issues: list[dict] = []
    for kind, start_pat, end_pat in (
        # 各滤镜输出格式不一：black_start:0 无空格，silence/freeze 冒号后带空格
        ("black", r"black_start:\s*([\d.]+)", r"black_end:\s*([\d.]+)"),
        ("freeze", r"freeze_start:\s*([\d.]+)", r"freeze_end:\s*([\d.]+)"),
        ("silence", r"silence_start:\s*([\d.]+)", r"silence_end:\s*([\d.]+)"),
    ):
        starts = [float(v) for v in re.findall(start_pat, r.stderr)]
        ends = [float(v) for v in re.findall(end_pat, r.stderr)]
        for i, st in enumerate(starts):
            en = ends[i] if i < len(ends) else None
            issues.append({"type": kind, "start_s": st, "end_s": en})
    return issues


def _video_concat_chain(
    segments,
    *,
    punch_in_zoom: bool = False,
    punch_in_scale: float = 1.14,
    src_size: tuple[int, int] | None = None,
) -> str:
    """段式视频链：trim+setpts 逐段重置时间戳（可选跳剪微推镜 1.0x<->1.14x）后 concat。"""
    parts = []
    zoom_toggle = False
    for i, seg in enumerate(segments):
        z = 1.0
        if punch_in_zoom:
            if seg.kind in ("cold_open", "flash"):
                z = 1.08
            else:
                prev_is_body = i > 0 and segments[i - 1].kind == "body"
                gap_removed = (seg.start_ms - segments[i - 1].end_ms) if prev_is_body else 0
                if prev_is_body and gap_removed >= 300:
                    zoom_toggle = not zoom_toggle
                z = punch_in_scale if zoom_toggle else 1.0
        if z > 1.001 and src_size is not None:
            sw, sh = src_size
            zoom_f = f",crop=iw/{z:.4f}:ih/{z:.4f},scale={sw}:{sh},setsar=1"
        elif z > 1.001:
            zoom_f = f",crop=iw/{z:.4f}:ih/{z:.4f},scale=iw*{z:.4f}:ih*{z:.4f},setsar=1"
        else:
            zoom_f = ",setsar=1" if punch_in_zoom else ""
        spd = float(getattr(seg, "speed", 1.0) or 1.0)
        pts_expr = f"(PTS-STARTPTS)/{spd:.4f}" if spd > 1.05 else "PTS-STARTPTS"
        parts.append(
            f"[0:v]trim=start={seg.start_ms / 1000:.3f}:end={seg.end_ms / 1000:.3f},"
            f"setpts={pts_expr}{zoom_f}[v{i}]"
        )
    labels = "".join(f"[v{i}]" for i in range(len(segments)))
    parts.append(f"{labels}concat=n={len(segments)}:v=1:a=0[vcat]")
    return ";".join(parts)


def _audio_concat_chain(
    segments,
    *,
    with_whoosh: bool = False,
    total_dur_s: float = 0.0,
    crossfade_ms: int = 0,
    cold_open_sfx: str | None = None,
) -> tuple[str, str]:
    """段式音频链；支持接缝 acrossfade 防爆音、flash whoosh 与暴论前置转场音效。"""
    fmt = "aresample=44100,aformat=sample_fmts=fltp:channel_layouts=stereo"
    parts = []
    for i, seg in enumerate(segments):
        spd = float(getattr(seg, "speed", 1.0) or 1.0)
        if spd > 1.05:
            out_s = seg.duration_ms / 1000.0
            parts.append(
                f"anullsrc=r=44100:cl=stereo,atrim=duration={out_s:.3f},asetpts=PTS-STARTPTS,{fmt}[a{i}]"
            )
        else:
            parts.append(
                f"[0:a]atrim=start={seg.start_ms / 1000:.3f}:end={seg.end_ms / 1000:.3f},"
                f"asetpts=PTS-STARTPTS,{fmt}[a{i}]"
            )
    # 仅在每段时长都明显大于 crossfade 时启用 acrossfade，避免短段报错
    cf_s = crossfade_ms / 1000.0
    use_cf = (
        cf_s > 0
        and len(segments) > 1
        and all(seg.duration_ms > crossfade_ms * 3 for seg in segments)
    )
    if use_cf:
        cur = "a0"
        for i in range(1, len(segments)):
            nxt = "acat" if i == len(segments) - 1 else f"acf{i}"
            parts.append(f"[{cur}][a{i}]acrossfade=d={cf_s:.3f}:c1=tri:c2=tri[{nxt}]")
            cur = nxt
    else:
        labels = "".join(f"[a{i}]" for i in range(len(segments)))
        parts.append(f"{labels}concat=n={len(segments)}:v=0:a=1[acat]")
    out_label = "acat"
    if with_whoosh:
        n_samples = max(1, int(total_dur_s * 44100))
        parts.append(
            "anoisesrc=color=pink:sample_rate=44100:duration=0.5,"
            "afade=t=in:d=0.08,afade=t=out:st=0.30:d=0.20,volume=0.6,"
            f"aformat=sample_fmts=fltp:channel_layouts=stereo,apad=whole_len={n_samples}[whp]"
        )
        parts.append(f"[{out_label}][whp]amix=inputs=2:duration=first:normalize=0[amixed]")
        out_label = "amixed"
    # 暴论前置转场音效：在 cold_open 结束切回正文前 0.15s 叠 0.30s whoosh/rewind
    if cold_open_sfx in ("whoosh", "rewind"):
        co_end_ms = None
        acc_ms = 0
        for seg in segments:
            acc_ms += seg.duration_ms
            if seg.kind == "cold_open":
                co_end_ms = acc_ms
                break
        if co_end_ms is not None and co_end_ms >= 200:
            delay_ms = max(0, co_end_ms - 150)
            n_samples = max(1, int(total_dur_s * 44100))
            sfx_src = (
                "anoisesrc=color=pink:sample_rate=44100:duration=0.30,"
                "highpass=f=600,lowpass=f=4200,afade=t=in:d=0.06,afade=t=out:st=0.14:d=0.16,volume=0.45"
                if cold_open_sfx == "whoosh"
                else "sine=frequency=980:sample_rate=44100:duration=0.26,"
                "afade=t=in:d=0.04,afade=t=out:st=0.12:d=0.14,volume=0.28"
            )
            parts.append(
                f"{sfx_src},aformat=sample_fmts=fltp:channel_layouts=stereo,"
                f"adelay={delay_ms}|{delay_ms},apad=whole_len={n_samples}[cosfx]"
            )
            parts.append(f"[{out_label}][cosfx]amix=inputs=2:duration=first:normalize=0[acotran]")
            out_label = "acotran"
    return ";".join(parts), out_label


def measure_loudness_graph(
    source: str, chain: str, label: str, target: float,
    extra_inputs: tuple[str, ...] = (),
) -> dict:
    """段式剪辑路径的 loudnorm 第一遍：对 concat 后的音频测量（含 whoosh/TTS）。"""
    args = ["ffmpeg", "-nostdin", "-i", source]
    for p in extra_inputs:
        args += ["-i", p]
    args += [
        "-filter_complex",
        chain + f";[{label}]loudnorm=I={target}:TP=-1.5:LRA=11:print_format=json[ameas]",
        "-map", "[ameas]", "-f", "null", "-",
    ]
    r = _run(args)
    m = re.findall(r"\{[^{}]*\"input_i\"[^{}]*\}", r.stderr)
    if not m:
        raise RuntimeError(f"loudnorm 段式测量失败: {r.stderr[-500:]}")
    return json.loads(m[-1])


def _probe_duration_s(path: str) -> float:
    r = _run([
        "ffprobe", "-v", "error", "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1", path,
    ])
    if r.returncode != 0:
        raise RuntimeError(f"TTS 音频探测失败: {r.stderr[-200:]}")
    return float(r.stdout.strip() or 0)


def _hook_audio_parts(
    in_label: str, duck: float, tts_dur_s: float, total_dur_s: float,
    input_idx: int = 1,
) -> tuple[list[str], str]:
    """L2 TTS 混音：TTS 输入叠片头，原声在 TTS 期间闪避（volume enable）。

    apad 必须用 whole_len 有限填充：无限 apad + amix duration=first 存在
    线程调度竞态，输出时长非确定截断（实测 2.3s/3.3s 随机）。先统一采样率
    再按输出总时长补零，保证确定性。
    """
    whole_len = max(1, int(total_dur_s * 44100))
    parts = [
        f"[{in_label}]volume=volume={duck}:enable='between(t,0,{tts_dur_s:.3f})'[ducked]",
        f"[{input_idx}:a]aresample=44100,apad=whole_len={whole_len}[hp]",
        "[ducked][hp]amix=inputs=2:duration=first:normalize=0[ahook]",
    ]
    return parts, "ahook"


def _probe_video_info(path: str) -> dict:
    r = _run([
        "ffprobe", "-v", "error", "-select_streams", "v:0",
        "-show_entries", "stream=width,height,r_frame_rate",
        "-print_format", "json", path,
    ])
    if r.returncode != 0:
        raise RuntimeError(f"视频探测失败: {r.stderr[-200:]}")
    st = (json.loads(r.stdout).get("streams") or [{}])[0]
    num, _, den = (st.get("r_frame_rate", "25/1") or "25/1").partition("/")
    fps = float(num) / float(den or 1)
    return {"width": int(st.get("width", 0)), "height": int(st.get("height", 0)), "fps": fps or 25.0}


def _prepend_video_chain(
    idx: int, asset: str, dur_s: float, info: dict, is_image: bool,
    *, ken_burns: bool = False, out_label: str = "pre",
) -> str:
    """前置/后置视频链：分辨率/帧率/SAR 对齐主视频，生图支持 Ken Burns 缓推运镜。"""
    w, h, fps = info["width"], info["height"], info["fps"]
    align = (
        f"fps={fps:.3f},scale={w}:{h}:force_original_aspect_ratio=decrease,"
        f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,setsar=1"
    )
    if is_image and ken_burns:
        frames = max(1, int(round(dur_s * fps)))
        return (
            f"[{idx}:v]scale={w}:{h}:force_original_aspect_ratio=decrease,"
            f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,"
            f"zoompan=z='min(zoom+0.0018,1.12)':d={frames}:x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':s={w}x{h}:fps={fps:.3f},"
            f"trim=duration={dur_s:.3f},setpts=PTS-STARTPTS,setsar=1[{out_label}]"
        )
    if is_image:
        return (
            f"[{idx}:v]loop=loop=-1:size=1:start=0,trim=duration={dur_s:.3f},"
            f"setpts=PTS-STARTPTS,{align}[{out_label}]"
        )
    return f"[{idx}:v]trim=duration={dur_s:.3f},setpts=PTS-STARTPTS,{align}[{out_label}]"


def _prepend_audio_parts(
    main_label: str, dur_s: float, asset_idx: int | None = None, has_audio: bool = False,
    *, ken_burns_sfx: bool = False, tag: str = "pre",
) -> tuple[list[str], str]:
    """前置段音频：生视频有音轨→原声；Ken Burns 生图→轻扫频音效不静音；否则等长静音。"""
    fmt = "aresample=44100,aformat=sample_fmts=fltp:channel_layouts=stereo"
    if has_audio and asset_idx is not None:
        pre = f"[{asset_idx}:a]atrim=duration={dur_s:.3f},asetpts=PTS-STARTPTS,{fmt}[{tag}a]"
    elif ken_burns_sfx:
        pre = (
            f"anoisesrc=color=pink:sample_rate=44100:duration={dur_s:.3f},"
            f"lowpass=f=1800,volume=0.14,afade=t=in:d=0.15,afade=t=out:st={max(0.05, dur_s - 0.35):.3f}:d=0.35,"
            f"{fmt}[{tag}a]"
        )
    else:
        pre = f"anullsrc=r=44100:cl=stereo,atrim=duration={dur_s:.3f},asetpts=PTS-STARTPTS,{fmt}[{tag}a]"
    parts = [
        pre,
        f"[{main_label}]{fmt}[amainf_{tag}]",
        f"[{tag}a][amainf_{tag}]concat=n=2:v=0:a=1[a{tag}]",
    ]
    return parts, f"a{tag}"


def _append_audio_parts(
    main_label: str, dur_s: float, asset_idx: int | None = None, has_audio: bool = False,
) -> tuple[list[str], str]:
    """片尾音频拼接（有音轨用原声，无音轨补等长静音）。"""
    fmt = "aresample=44100,aformat=sample_fmts=fltp:channel_layouts=stereo"
    if has_audio and asset_idx is not None:
        post = f"[{asset_idx}:a]atrim=duration={dur_s:.3f},asetpts=PTS-STARTPTS,{fmt}[posta]"
    else:
        post = f"anullsrc=r=44100:cl=stereo,atrim=duration={dur_s:.3f},asetpts=PTS-STARTPTS,{fmt}[posta]"
    parts = [
        post,
        f"[{main_label}]{fmt}[amainf_post]",
        "[amainf_post][posta]concat=n=2:v=0:a=1[apost]",
    ]
    return parts, "apost"


def _bgm_duck_parts(
    main_label: str, bgm_idx: int, bgm_volume: float, total_dur_s: float,
) -> tuple[list[str], str]:
    """情绪 BGM + sidechaincompress 侧链闪避：说话时自动压低 BGM，气口/片尾自然顶起。"""
    fmt = "aresample=44100,aformat=sample_fmts=fltp:channel_layouts=stereo"
    parts = [
        f"[{main_label}]{fmt},asplit=2[sp_main][sp_sc]",
        f"[{bgm_idx}:a]aloop=loop=-1:size=2e+09,atrim=duration={total_dur_s:.3f},"
        f"asetpts=PTS-STARTPTS,{fmt},volume={bgm_volume:.3f}[bgm_raw]",
        "[bgm_raw][sp_sc]sidechaincompress=threshold=0.02:ratio=10:attack=20:release=250[bgm_duck]",
        "[sp_main][bgm_duck]amix=inputs=2:duration=first:normalize=0[abgm]",
    ]
    return parts, "abgm"


class FfmpegRenderer:
    name = "x264"

    def available(self, ctx: EngineContext) -> tuple[bool, str]:
        if shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None:
            return False, "ffmpeg/ffprobe 不可用"
        return True, ""

    def render(self, plan: RenderPlan, progress: ProgressFn) -> ArtifactRef:
        from studio.pipeline.editlist import Cut, build_segments

        if not plan.source_path or not Path(plan.source_path).is_file():
            raise RuntimeError(f"源文件不存在: {plan.source_path}")
        out = Path(plan.out_path)
        out.parent.mkdir(parents=True, exist_ok=True)
        clip = plan.clip

        # 1) 词边界吸附
        if plan.snap_to_word_boundaries:
            start_ms, end_ms, snap_meta = snap_to_words(clip.start_ms, clip.end_ms, plan.words)
        else:
            start_ms, end_ms = clip.start_ms, clip.end_ms
            snap_meta = {"snapped": False, "reason": "保留确认的起止时间"}
        progress(ProgressEvent("rendering", 1, 4, "步", "确认剪辑边界"))

        # 极速草稿预览档（-c copy 流复制，1-2 秒出片供核对切点，不烧字幕/滤镜）
        if plan.render_quality == "draft":
            dur_s = max(0.1, (end_ms - start_ms) / 1000.0)
            progress(ProgressEvent("rendering", 2, 4, "步", "草稿快切"))
            r = _run([
                "ffmpeg", "-nostdin", "-y",
                "-ss", f"{start_ms / 1000:.3f}",
                "-i", plan.source_path,
                "-t", f"{dur_s:.3f}",
                "-c", "copy",
                "-avoid_negative_ts", "make_zero",
                "-movflags", "+faststart",
                str(out),
            ])
            if r.returncode != 0 or not out.is_file():
                raise RuntimeError(f"草稿快切失败: {r.stderr[-600:]}")
            progress(ProgressEvent("rendering", 4, 4, "步", "草稿完成"))
            probe = _run([
                "ffprobe", "-v", "error", "-print_format", "json",
                "-show_format", "-show_streams", str(out),
            ])
            info = json.loads(probe.stdout) if probe.returncode == 0 else {}
            out_dur = float(info.get("format", {}).get("duration", dur_s))
            video = next((s for s in info.get("streams", []) if s.get("codec_type") == "video"), {})
            return ArtifactRef(
                kind="mp4",
                file_path=str(out),
                size_bytes=out.stat().st_size,
                meta={
                    "platform": plan.platform,
                    "render_quality": "draft",
                    "encoder": "stream_copy",
                    "encoder_fallback": False,
                    "portrait": False,
                    "portrait_mode": None,
                    "snap": snap_meta,
                    "start_ms": start_ms,
                    "end_ms": end_ms,
                    "subtitles": None,
                    "video_width": video.get("width"),
                    "video_height": video.get("height"),
                    "selfcheck": {"duration_s": round(out_dur, 3), "streams": ["audio", "video"], "defects": [], "draft_note": "预览草稿（关键帧对齐）"},
                },
            )

        # 剪辑决策（P2-2/P2-3 + Batch 3）：cuts/cold_open/flash/body_spans/speedup 任一非空 → 段式路径
        has_edits = bool(
            plan.cuts or plan.cold_open or plan.flash_forward or plan.body_spans or plan.speedup_spans
        )
        segments = None
        cf_applied_s = 0.0
        if has_edits:
            segments = build_segments(
                start_ms, end_ms,
                [Cut(s, e, "cut", "渲染剪除") for s, e in plan.cuts],
                cold_open=plan.cold_open,
                cold_open_jumpcut=plan.cold_open_jumpcut,
                flash_forward=plan.flash_forward,
                body_spans=plan.body_spans,
                speedup_spans=plan.speedup_spans,
            )
            dur_s = sum(seg.duration_ms for seg in segments) / 1000
            if (
                plan.crossfade_ms > 0
                and len(segments) > 1
                and all(seg.duration_ms > plan.crossfade_ms * 3 for seg in segments)
            ):
                cf_applied_s = (len(segments) - 1) * (plan.crossfade_ms / 1000.0)
        else:
            dur_s = (end_ms - start_ms) / 1000

        # P3 前置段：L4 生视频冷开场 / L3 生图 B-roll（mock 素材禁入）+ 自定义片头 + 自定义/动态片尾
        prepend_asset = plan.hook_video or plan.broll_image
        is_image = bool(plan.broll_image) and not plan.hook_video
        prepend_dur_s = 0.0
        intro_dur_s = 0.0
        outro_asset = plan.outro_video
        outro_dur_s = 0.0
        src_info: dict | None = None
        if prepend_asset or plan.intro_video or outro_asset or plan.dynamic_outro or plan.punch_in_zoom:
            src_info = _probe_video_info(plan.source_path)
        if prepend_asset:
            pa = Path(prepend_asset)
            if not pa.is_file():
                raise RuntimeError(f"生成素材不存在: {prepend_asset}")
            with pa.open("rb") as f:
                if f.read(5) == b"MOCK_":
                    raise RuntimeError("mock 生成素材禁入真实渲染（meta.mock 防线）")
            prepend_dur_s = BROLL_IMAGE_S if is_image else _probe_duration_s(prepend_asset)
            if prepend_dur_s <= 0:
                raise RuntimeError(f"生成素材时长非法: {prepend_dur_s}")
        if plan.intro_video:
            if not Path(plan.intro_video).is_file():
                raise RuntimeError(f"自定义片头不存在: {plan.intro_video}")
            intro_dur_s = _probe_duration_s(plan.intro_video)
            if intro_dur_s <= 0:
                raise RuntimeError(f"自定义片头时长非法: {intro_dur_s}")
        # 动态 CTA 片尾（仅当未指定自定义片尾视频时生成）
        if not outro_asset and plan.dynamic_outro:
            from studio.engines.brand_kit import generate_dynamic_outro

            outro_path = out.with_name(f"outro_{clip.candidate_id}.mp4")
            ow = src_info["width"] if src_info else 1920
            oh = src_info["height"] if src_info else 1080
            ofps = src_info["fps"] if src_info else 25.0
            generate_dynamic_outro(
                outro_path,
                width=ow,
                height=oh,
                fps=ofps,
                duration_s=float(plan.dynamic_outro.get("duration_s", 2.5)),
                summary=str(plan.dynamic_outro.get("summary") or clip.title or ""),
                question=str(plan.dynamic_outro.get("question") or ""),
                cta=str(plan.dynamic_outro.get("cta") or "点赞收藏，评论区聊聊你的看法"),
            )
            outro_asset = str(outro_path)
        if outro_asset:
            if not Path(outro_asset).is_file():
                raise RuntimeError(f"片尾视频不存在: {outro_asset}")
            outro_dur_s = _probe_duration_s(outro_asset)
            if outro_dur_s <= 0:
                raise RuntimeError(f"片尾视频时长非法: {outro_dur_s}")

        bgm_path = plan.bgm_path if (plan.bgm_path and Path(plan.bgm_path).is_file()) else None
        total_dur_s = max(0.1, dur_s - cf_applied_s) + prepend_dur_s + intro_dur_s + outro_dur_s

        # 2) ASS：逐词字幕（前置段偏移）+ L1 贴片 + AIGC 显式角标；最后烧录
        ass_path: Path | None = None
        body_words = plan.words if plan.subtitles else ()
        body_sentences = plan.sentence_captions if plan.subtitles and not body_words else ()
        portrait_size = _target_portrait_size(plan.platform) if plan.portrait else None
        has_aigc = bool(plan.hook_audio or prepend_asset)
        show_badge = bool(plan.aigc_badge or has_aigc)
        body_events = 0
        need_ass = bool(body_words or body_sentences or plan.hook_overlay or show_badge)
        if need_ass:
            offset_ms = int((prepend_dur_s + intro_dur_s) * 1000)
            badge_kwargs = dict(aigc_badge=show_badge, total_dur_ms=int(total_dur_s * 1000),
                                sentences=body_sentences, canvas_size=portrait_size,
                                highlight_keywords=plan.highlight_keywords)
            if segments is not None:
                ass_text = build_ass_segments(
                    segments, body_words, portrait=plan.portrait,
                    hook_overlay=plan.hook_overlay, time_offset_ms=offset_ms, **badge_kwargs,
                )
            else:
                clip_words = [w for w in body_words if w.end_ms > start_ms and w.start_ms < end_ms]
                ass_text = build_ass(
                    clip_words, start_ms, end_ms, portrait=plan.portrait,
                    hook_overlay=plan.hook_overlay, time_offset_ms=offset_ms, **badge_kwargs,
                )
            body_events = sum(line.startswith("Dialogue: 0,") for line in ass_text.splitlines())
            if any(line.startswith("Dialogue:") for line in ass_text.splitlines()):
                ass_path = out.with_name(f"subs_{clip.candidate_id}.ass")
                ass_path.write_text(ass_text, encoding="utf-8")
        progress(ProgressEvent("rendering", 2, 4, "步", "响度测量"))

        # 3) 音频链 + 两遍 loudnorm（测量链与成片链一致：whoosh/TTS/片头/片尾/BGM闪避）
        with_whoosh = plan.flash_forward is not None
        tts_dur_s = _probe_duration_s(plan.hook_audio) if plan.hook_audio else 0.0
        graph_mode = (
            segments is not None
            or bool(plan.hook_audio)
            or bool(prepend_asset)
            or bool(plan.intro_video)
            or bool(outro_asset)
            or bool(bgm_path)
        )
        from studio.media import has_audio_stream

        extra_inputs: list[str] = []
        hook_audio_idx: int | None = None
        prepend_idx: int | None = None
        intro_idx: int | None = None
        outro_idx: int | None = None
        bgm_idx: int | None = None
        if plan.hook_audio:
            hook_audio_idx = 1 + len(extra_inputs)
            extra_inputs.append(plan.hook_audio)
        if prepend_asset:
            prepend_idx = 1 + len(extra_inputs)
            extra_inputs.append(prepend_asset)
        if plan.intro_video:
            intro_idx = 1 + len(extra_inputs)
            extra_inputs.append(plan.intro_video)
        if outro_asset:
            outro_idx = 1 + len(extra_inputs)
            extra_inputs.append(outro_asset)
        if bgm_path:
            bgm_idx = 1 + len(extra_inputs)
            extra_inputs.append(bgm_path)

        prepend_has_audio = bool(prepend_asset) and not is_image and has_audio_stream(prepend_asset)
        intro_has_audio = bool(plan.intro_video) and has_audio_stream(plan.intro_video)
        outro_has_audio = bool(outro_asset) and has_audio_stream(outro_asset)

        if graph_mode:
            if segments is not None:
                a_chain, a_label = _audio_concat_chain(
                    segments,
                    with_whoosh=with_whoosh,
                    total_dur_s=max(0.1, dur_s - cf_applied_s),
                    crossfade_ms=plan.crossfade_ms,
                    cold_open_sfx=plan.cold_open_sfx,
                )
                v_chain = _video_concat_chain(
                    segments,
                    punch_in_zoom=plan.punch_in_zoom,
                    src_size=(src_info["width"], src_info["height"]) if src_info else None,
                )
            else:
                a_chain = (
                    f"[0:a]atrim=start={start_ms / 1000:.3f}:end={end_ms / 1000:.3f},"
                    "asetpts=PTS-STARTPTS[acat]"
                )
                a_label = "acat"
                v_chain = (
                    f"[0:v]trim=start={start_ms / 1000:.3f}:end={end_ms / 1000:.3f},"
                    "setpts=PTS-STARTPTS[vcat]"
                )
            v_label = "vcat"
            if plan.hook_audio and hook_audio_idx is not None:
                hook_parts, a_label = _hook_audio_parts(
                    a_label, plan.hook_duck, tts_dur_s, max(0.1, dur_s - cf_applied_s), input_idx=hook_audio_idx
                )
                a_chain += ";" + ";".join(hook_parts)
            if prepend_asset and prepend_idx is not None:
                pre_parts, a_label = _prepend_audio_parts(
                    a_label, prepend_dur_s, prepend_idx, prepend_has_audio,
                    ken_burns_sfx=bool(is_image and plan.ken_burns_broll), tag="pre",
                )
                a_chain += ";" + ";".join(pre_parts)
                v_chain += ";" + _prepend_video_chain(
                    prepend_idx, prepend_asset, prepend_dur_s, src_info, is_image,
                    ken_burns=bool(is_image and plan.ken_burns_broll), out_label="pre",
                )
                v_chain += f";[{v_label}]setsar=1[vmain_pre];[pre][vmain_pre]concat=n=2:v=1:a=0[vpre]"
                v_label = "vpre"
            if plan.intro_video and intro_idx is not None:
                in_parts, a_label = _prepend_audio_parts(
                    a_label, intro_dur_s, intro_idx, intro_has_audio, tag="intro",
                )
                a_chain += ";" + ";".join(in_parts)
                v_chain += ";" + _prepend_video_chain(
                    intro_idx, plan.intro_video, intro_dur_s, src_info, False, out_label="vintro_seg",
                )
                v_chain += f";[{v_label}]setsar=1[vmain_in];[vintro_seg][vmain_in]concat=n=2:v=1:a=0[vwith_in]"
                v_label = "vwith_in"
            if outro_asset and outro_idx is not None:
                out_parts, a_label = _append_audio_parts(
                    a_label, outro_dur_s, outro_idx, outro_has_audio,
                )
                a_chain += ";" + ";".join(out_parts)
                v_chain += ";" + _prepend_video_chain(
                    outro_idx, outro_asset, outro_dur_s, src_info, False, out_label="voutro_seg",
                )
                v_chain += f";[{v_label}]setsar=1[vmain_out];[vmain_out][voutro_seg]concat=n=2:v=1:a=0[vwith_out]"
                v_label = "vwith_out"
            if bgm_path and bgm_idx is not None:
                bgm_parts, a_label = _bgm_duck_parts(a_label, bgm_idx, plan.bgm_volume, total_dur_s)
                a_chain += ";" + ";".join(bgm_parts)
            measured = measure_loudness_graph(
                plan.source_path, a_chain, a_label, plan.target_lufs, tuple(extra_inputs)
            )
        else:
            a_chain = v_chain = ""
            v_label = ""
            measured = measure_loudness(plan.source_path, start_ms / 1000, end_ms / 1000, plan.target_lufs)
        af_post = (
            f"loudnorm=I={plan.target_lufs}:TP=-1.5:LRA=11"
            f":measured_I={measured['input_i']}:measured_TP={measured['input_tp']}"
            f":measured_LRA={measured['input_lra']}:measured_thresh={measured['input_thresh']}"
            f":offset={measured['target_offset']}:linear=true"
            f",afade=t=in:st=0:d={FADE_S}"
            f",afade=t=out:st={max(0.0, total_dur_s - FADE_S):.3f}:d={FADE_S}"
        )
        vf_parts: list[str] = []
        portrait_mode: str | None = None
        framing_meta: dict | None = None
        if portrait_size:
            pw, ph = portrait_size
            face_cx: float | None = None
            if plan.framing_mode == "smart_face":
                from studio.engines.framing_adapter import portrait_crop_filter, sample_face_center_x

                face_cx, framing_meta = sample_face_center_x(
                    plan.source_path, start_ms / 1000.0, end_ms / 1000.0
                )
                portrait_mode = framing_meta["mode"]
                vf_parts.append(portrait_crop_filter(pw, ph, face_cx))
            else:
                portrait_mode = "center_crop_v1"
                vf_parts.append(f"scale={pw}:{ph}:force_original_aspect_ratio=increase,"
                                f"crop={pw}:{ph},setsar=1")
        if ass_path is not None:
            vf_parts.append(f"ass={_ass_filter_path(ass_path)}")  # 字幕最后烧
        vf_post = ",".join(vf_parts) if vf_parts else "null"
        progress(ProgressEvent("rendering", 3, 4, "步", "切割+归一+烧字幕"))

        from studio.engines.encoder_probe import SOFTWARE, choose_encoder, mark_broken, video_codec_args

        chosen_encoder = choose_encoder()
        encoder_fallback = False

        def _build_encode_cmd(enc: str, trim_start_s: float | None = None, trim_end_s: float | None = None) -> list[str]:
            c_args = [
                *video_codec_args(enc),
                "-vsync", "cfr",
                "-c:a", "aac", "-b:a", "192k",
                "-movflags", "+faststart+negative_cts_offsets",
            ]
            if has_aigc:
                c_args += ["-metadata", "comment=AIGC: AI-generated hook content (TTS/B-roll/video)"]
            if graph_mode:
                graph = (
                    v_chain + ";" + a_chain
                    + f";[{v_label}]{vf_post}[vout];[{a_label}]aresample=async=1,{af_post}[aout]"
                )
                cmd = ["ffmpeg", "-nostdin", "-y", "-i", plan.source_path]
                for ep in extra_inputs:
                    cmd += ["-i", ep]
                cmd += [
                    "-filter_complex", graph,
                    "-map", "[vout]", "-map", "[aout]",
                    *c_args, str(out),
                ]
                return cmd
            s_val = start_ms / 1000 if trim_start_s is None else trim_start_s
            e_val = end_ms / 1000 if trim_end_s is None else trim_end_s
            return [
                "ffmpeg", "-nostdin", "-y",
                "-ss", f"{s_val:.3f}", "-to", f"{e_val:.3f}",
                "-i", plan.source_path,
                "-vf", vf_post, "-af", f"aresample=async=1,{af_post}",
                *c_args, str(out),
            ]

        r = _run(_build_encode_cmd(chosen_encoder))
        if (r.returncode != 0 or not out.is_file()) and chosen_encoder != SOFTWARE:
            mark_broken(chosen_encoder)
            chosen_encoder = SOFTWARE
            encoder_fallback = True
            r = _run(_build_encode_cmd(SOFTWARE))
        if r.returncode != 0 or not out.is_file():
            raise RuntimeError(f"渲染失败: {r.stderr[-800:]}")

        # 4) 自检：时长/流/非空 + 首尾黑帧/超长静音缺陷自愈
        probe = _run([
            "ffprobe", "-v", "error", "-print_format", "json",
            "-show_format", "-show_streams", str(out),
        ])
        if probe.returncode != 0:
            raise RuntimeError(f"自检 ffprobe 失败: {probe.stderr[-300:]}")
        info = json.loads(probe.stdout)
        out_dur = float(info.get("format", {}).get("duration", 0))
        kinds = {s.get("codec_type") for s in info.get("streams", [])}
        problems: list[str] = []
        video = next((s for s in info.get("streams", []) if s.get("codec_type") == "video"), {})
        dimensions = (video.get("width"), video.get("height"))
        if portrait_size and dimensions != portrait_size:
            problems.append(f"成片尺寸 {dimensions} 与目标 {portrait_size} 不符")
        if abs(out_dur - total_dur_s) > 0.25:
            problems.append(f"时长偏差 {out_dur:.2f}s != {total_dur_s:.2f}s")
        if not {"video", "audio"} <= kinds:
            problems.append(f"流不全: {kinds}")
        if out.stat().st_size < 1000:
            problems.append("文件过小")
        if problems:
            raise RuntimeError(f"渲染自检不合格: {problems}")
        defects = scan_defects(str(out))
        self_heal_meta: dict | None = None
        if plan.self_heal and not graph_mode and total_dur_s > 3.0 and defects:
            has_lead_black = any(d.get("type") == "black" and float(d.get("start_s") or 0) < 0.2 for d in defects)
            has_tail_silence = any(
                d.get("type") == "silence"
                and d.get("end_s") is not None
                and float(d["end_s"]) >= out_dur - 0.25
                for d in defects
            )
            if has_lead_black or has_tail_silence:
                ns = start_ms / 1000 + (0.3 if has_lead_black else 0.0)
                ne = end_ms / 1000 - (0.3 if has_tail_silence else 0.0)
                if ne - ns >= 1.5:
                    hr = _run(_build_encode_cmd(chosen_encoder, ns, ne))
                    if hr.returncode == 0 and out.is_file():
                        defects = scan_defects(str(out))
                        hp = _run([
                            "ffprobe", "-v", "error", "-print_format", "json",
                            "-show_format", str(out),
                        ])
                        if hp.returncode == 0:
                            out_dur = float(json.loads(hp.stdout).get("format", {}).get("duration", out_dur))
                        self_heal_meta = {
                            "triggered": True,
                            "lead_black": has_lead_black,
                            "tail_silence": has_tail_silence,
                            "trimmed_start_s": round(ns, 3),
                            "trimmed_end_s": round(ne, 3),
                        }
        if plan.subtitles and body_events == 0:
            defects.append({"type": "no_dialogue_captions",
                            "detail": "已请求对白字幕，但本段无可用的字幕时间戳；请确认是否为无对白片段。"})
        progress(ProgressEvent("rendering", 4, 4, "步", "自检通过"))

        return ArtifactRef(
            kind="mp4", file_path=str(out), size_bytes=out.stat().st_size,
            meta={
                "platform": plan.platform,
                "render_quality": "final",
                "encoder": chosen_encoder,
                "encoder_fallback": encoder_fallback,
                "portrait": plan.portrait,
                "portrait_mode": portrait_mode,
                "framing": framing_meta,
                "snap": snap_meta,
                "start_ms": start_ms, "end_ms": end_ms,
                "loudnorm": {"target": plan.target_lufs, "measured_I": measured["input_i"]},
                "subtitles": ("ass_sentence" if body_sentences else "ass_word_highlight") if body_events else None,
                "video_width": dimensions[0], "video_height": dimensions[1],
                "body_caption_events": body_events,
                "selfcheck": {
                    "duration_s": round(out_dur, 3),
                    "streams": sorted(kinds),
                    "defects": defects,
                    "self_heal": self_heal_meta,
                },
                # 剪辑决策回执（P2-2/P2-3）：每一刀可审计
                "editlist": {
                    "segments": [
                        {"start_ms": s.start_ms, "end_ms": s.end_ms, "kind": s.kind}
                        for s in segments
                    ] if segments is not None else None,
                    "cuts": [{"start_ms": s, "end_ms": e} for s, e in plan.cuts],
                    "cold_open": plan.cold_open,
                    "cold_open_jumpcut": plan.cold_open_jumpcut if plan.cold_open else None,
                    "cold_open_sfx": plan.cold_open_sfx if plan.cold_open else None,
                    "flash_forward": plan.flash_forward,
                    "whoosh": with_whoosh if segments is not None else False,
                    "punch_in_zoom": plan.punch_in_zoom,
                    "crossfade_ms": plan.crossfade_ms if cf_applied_s > 0 else 0,
                },
                "branding": {
                    "intro_video": plan.intro_video,
                    "intro_dur_s": round(intro_dur_s, 3) if plan.intro_video else None,
                    "outro_video": outro_asset,
                    "outro_dur_s": round(outro_dur_s, 3) if outro_asset else None,
                    "dynamic_outro": bool(plan.dynamic_outro and not plan.outro_video),
                    "bgm_path": bgm_path,
                    "bgm_ducking": bool(bgm_path),
                },
                # 制作钩子回执（P2-4/P2-5/P3）
                "hooks": {
                    "l1_overlay": plan.hook_overlay,
                    "l2_audio": plan.hook_audio,
                    "l2_duck": plan.hook_duck if plan.hook_audio else None,
                    "l2_duration_s": round(tts_dur_s, 3) if plan.hook_audio else None,
                    "broll_image": plan.broll_image,
                    "hook_video": plan.hook_video,
                    "prepend_dur_s": round(prepend_dur_s, 3) if prepend_asset else None,
                    "prepend_audio": ("source" if prepend_has_audio else "silence") if prepend_asset else None,
                    "aigc_badge": show_badge,
                    "aigc_labeled": has_aigc and show_badge,
                },
            },
        )