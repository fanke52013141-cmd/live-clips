"""剪辑决策纯逻辑（04 号方案 §10.5/10.6，P2-2/P2-3）。

无 IO、可单测：
- detect_breaths：去气口三重判定（词间隙>0.6s ∧ silencedetect 确认 ∧ 能量 VAD 无人声）
- detect_fillers：口头禅保守剪除（单字语气词+两侧停顿，默认关）
- subtract_intervals / build_segments：段列表（输出顺序=段顺序）
- remap_ms：源时间轴 → 输出时间轴（字幕重映射用）

铁律：
- 三条件缺一不剪；笑声/尾音有能量 → 能量 VAD 拒绝（不误删）
- 每个剪除决定带理由，供回执审计
- 能量 VAD 为 v1（RMS 阈值），神经 VAD 需模型批准后升级，回执如实标注
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

from studio.engines.base import Word

# 保守口头禅词表：仅单字语气词，不含「那个/就是」等可能有语义的词
FILLER_VOCAB = frozenset({"嗯", "呃", "唔"})
EXTENDED_FILLER_VOCAB = frozenset({"嗯", "呃", "唔", "那个", "就是", "就是说", "然后", "对吧", "怎么说呢"})

# 三档去气口节奏预设（单位 ms）
PACING_PRESETS: dict[str, dict[str, int]] = {
    "natural": {"min_gap_ms": 450, "keep_breath_ms": 200},
    "tight": {"min_gap_ms": 300, "keep_breath_ms": 140},
    "aggressive": {"min_gap_ms": 220, "keep_breath_ms": 100},
}


@dataclass(frozen=True)
class Cut:
    start_ms: int
    end_ms: int
    kind: str  # breath | filler
    reason: str


def detect_breaths(
    words: list[Word] | tuple[Word, ...],
    clip_start_ms: int,
    clip_end_ms: int,
    silences: list[tuple[int, int]],
    rms_fn: Callable[[float, float], float],
    *,
    min_gap_ms: int = 600,
    keep_breath_ms: int = 250,
    energy_threshold: float = 0.01,
) -> list[Cut]:
    """三重判定去气口。silences 为 silencedetect 实测区间（源绝对 ms）。

    rms_fn(start_s, end_s) 返回间隙 RMS（能量 VAD v1）。
    保留呼吸口：间隙两端各留 keep_breath_ms/2。
    """
    cuts: list[Cut] = []
    inside = [w for w in words if w.end_ms > clip_start_ms and w.start_ms < clip_end_ms]
    inside = sorted(inside, key=lambda w: w.start_ms)
    for prev, nxt in zip(inside, inside[1:]):
        gap_start, gap_end = prev.end_ms, nxt.start_ms
        gap = gap_end - gap_start
        if gap <= min_gap_ms:
            continue  # 条件一：间隙时长
        covered = sum(
            max(0, min(gap_end, se) - max(gap_start, ss)) for ss, se in silences
        )
        if covered < 0.8 * gap:
            continue  # 条件二：silencedetect 确认≥80%覆盖
        rms = rms_fn(gap_start / 1000, gap_end / 1000)
        if rms >= energy_threshold:
            continue  # 条件三：能量 VAD——有声音（笑声/尾音/环境人声）不剪
        half = keep_breath_ms // 2
        cs, ce = gap_start + half, gap_end - half
        if ce <= cs:
            continue
        cuts.append(Cut(cs, ce, "breath",
                        f"间隙{gap}ms 静音覆盖{covered}ms RMS={rms:.4f} 三重判定通过"))
    return cuts


def detect_fillers(
    words: list[Word] | tuple[Word, ...],
    clip_start_ms: int,
    clip_end_ms: int,
    *,
    min_side_gap_ms: int = 250,
    max_filler_ms: int = 600,
) -> list[Cut]:
    """保守口头禅剪除：仅独立单字语气词（两侧均有停顿），语流中的不剪。"""
    cuts: list[Cut] = []
    inside = sorted(
        (w for w in words if w.end_ms > clip_start_ms and w.start_ms < clip_end_ms),
        key=lambda w: w.start_ms,
    )
    for i, w in enumerate(inside):
        if w.text not in FILLER_VOCAB or len(w.text) != 1:
            continue
        if w.end_ms - w.start_ms > max_filler_ms:
            continue
        left_gap = w.start_ms - (inside[i - 1].end_ms if i > 0 else clip_start_ms)
        right_gap = (inside[i + 1].start_ms if i + 1 < len(inside) else clip_end_ms) - w.end_ms
        if left_gap < min_side_gap_ms or right_gap < min_side_gap_ms:
            continue  # 语流中的语气词不剪（保守）
        cuts.append(Cut(w.start_ms, w.end_ms, "filler",
                        f"独立语气词「{w.text}」两侧停顿{left_gap}/{right_gap}ms"))
    return cuts


def subtract_intervals(
    base: tuple[int, int], cuts: list[Cut] | list[tuple[int, int]]
) -> list[tuple[int, int]]:
    """从 base 区间减去剪除区间，返回保留段（源时间轴，升序不重叠）。"""
    spans = [(c.start_ms, c.end_ms) if isinstance(c, Cut) else c for c in cuts]
    kept = [base]
    for cs, ce in sorted(spans):
        nxt: list[tuple[int, int]] = []
        for ks, ke in kept:
            if ce <= ks or cs >= ke:
                nxt.append((ks, ke))
                continue
            if ks < cs:
                nxt.append((ks, cs))
            if ce < ke:
                nxt.append((ce, ke))
        kept = nxt
    return kept


@dataclass(frozen=True)
class Segment:
    start_ms: int
    end_ms: int
    kind: str  # flash | cold_open | body | speedup
    speed: float = 1.0

    @property
    def duration_ms(self) -> int:
        raw = max(0, self.end_ms - self.start_ms)
        return max(1, int(round(raw / max(self.speed, 0.25)))) if raw > 0 else 0


def build_segments(
    clip_start_ms: int,
    clip_end_ms: int,
    cuts: list[Cut],
    *,
    cold_open: tuple[int, int] | None = None,
    cold_open_jumpcut: bool = False,
    flash_forward: tuple[int, int] | None = None,
    body_spans: tuple[tuple[int, int], ...] | list[tuple[int, int]] = (),
    speedup_spans: tuple[tuple[int, int, float], ...] | list[tuple[int, int, float]] = (),
) -> list[Segment]:
    """输出顺序 = 段顺序：[flash] + [cold_open] + 正文保留段（支持 qa_compress 多区间与动作 4x 变速）。

    cold_open/flash 区间必须在切片内且非空，否则 ValueError（上层捕获后自动跳过）。
    jumpcut=True 时正文中挖掉钩子原位（避免重复）；默认原位保留。
    """
    for name, span in (("cold_open", cold_open), ("flash_forward", flash_forward)):
        if span is not None:
            s, e = span
            if not (clip_start_ms <= s < e <= clip_end_ms):
                raise ValueError(f"{name} 区间非法或越界: {span}不在[{clip_start_ms},{clip_end_ms}]")
    body_cuts = list(cuts)
    if cold_open is not None and cold_open_jumpcut:
        body_cuts.append(Cut(cold_open[0], cold_open[1], "cold_open", "跳剪原位"))

    # 支持 qa_compress 非连续多段正文区间
    bases = list(body_spans) if body_spans else [(clip_start_ms, clip_end_ms)]
    kept: list[tuple[int, int]] = []
    for base in bases:
        kept.extend(subtract_intervals(base, body_cuts))

    # 将动作气口 speedup_spans 切入正文段中（替代硬删，以 speed 倍速滑过）
    body_segs: list[Segment] = []
    valid_speedups = sorted(
        (s, e, sp) for s, e, sp in speedup_spans if e > s and sp > 1.05
    )
    for ks, ke in kept:
        cur = ks
        for ss, se, sp in valid_speedups:
            if se <= cur or ss >= ke:
                continue
            ov_s, ov_e = max(cur, ss), min(ke, se)
            if ov_s > cur:
                body_segs.append(Segment(cur, ov_s, "body", 1.0))
            if ov_e > ov_s:
                body_segs.append(Segment(ov_s, ov_e, "speedup", float(sp)))
            cur = ov_e
        if cur < ke:
            body_segs.append(Segment(cur, ke, "body", 1.0))

    segs: list[Segment] = []
    if flash_forward is not None:
        segs.append(Segment(flash_forward[0], flash_forward[1], "flash"))
    if cold_open is not None:
        segs.append(Segment(cold_open[0], cold_open[1], "cold_open"))
    segs.extend(body_segs)
    return segs


def remap_ms(t_ms: int, segments: list[Segment]) -> int | None:
    """源时间轴时刻 → 输出时间轴；落在被剪区间返回 None。

    同一源时刻可能出现在多个段（cold_open 复制）：取第一个匹配段。
    """
    acc = 0
    for seg in segments:
        if seg.start_ms <= t_ms < seg.end_ms:
            return acc + (t_ms - seg.start_ms)
        acc += seg.duration_ms
    return None


@dataclass(frozen=True)
class TimelineBlock:
    """声明式非线性剪辑块（FFmpeg 渲染与剪映多轨草稿共用唯一真相源）。"""
    kind: str  # intro_asset | intro_gen | flash | cold_open | body | speedup | outro_asset | outro_gen
    source_path: str
    start_ms: int
    end_ms: int
    speed: float = 1.0
    zoom: float = 1.0
    transition_sfx: str | None = None  # whoosh | rewind | ding | pop | None
    overlay_tag: str | None = None
    audio_mode: str = "source"  # source | mute | jcut

    @property
    def output_duration_ms(self) -> int:
        raw = max(0, self.end_ms - self.start_ms)
        return max(1, int(round(raw / max(self.speed, 0.25)))) if raw > 0 else 0


@dataclass(frozen=True)
class TimelineSpec:
    """完整非线性时间轴：片头 + 暴论前置/闪现 + 精剪正文 + 片尾。"""
    blocks: tuple[TimelineBlock, ...]
    punch_in_enabled: bool = False
    crossfade_ms: int = 18

    @property
    def total_duration_ms(self) -> int:
        return sum(b.output_duration_ms for b in self.blocks)

    def to_dict(self) -> dict:
        return {
            "punch_in_enabled": self.punch_in_enabled,
            "crossfade_ms": self.crossfade_ms,
            "total_duration_ms": self.total_duration_ms,
            "blocks": [
                {
                    "kind": b.kind,
                    "source_path": b.source_path,
                    "start_ms": b.start_ms,
                    "end_ms": b.end_ms,
                    "speed": b.speed,
                    "zoom": b.zoom,
                    "transition_sfx": b.transition_sfx,
                    "overlay_tag": b.overlay_tag,
                    "audio_mode": b.audio_mode,
                    "output_duration_ms": b.output_duration_ms,
                }
                for b in self.blocks
            ],
        }


def should_skip_cold_open(clip_start_ms: int, cold_open: tuple[int, int] | None, min_offset_ms: int = 5000) -> bool:
    """若暴论本来就在切片前 5 秒内，自动跳过前置避免尴尬重复。"""
    if cold_open is None:
        return True
    return (cold_open[0] - clip_start_ms) < min_offset_ms


def build_timeline(
    source_path: str,
    clip_start_ms: int,
    clip_end_ms: int,
    cuts: list[Cut] | list[tuple[int, int]],
    *,
    cold_open: tuple[int, int] | None = None,
    cold_open_jumpcut: bool = False,
    cold_open_sfx: str | None = "whoosh",
    cold_open_tag: str | None = None,
    flash_forward: tuple[int, int] | None = None,
    punch_in_zoom: bool = False,
    punch_in_scale: float = 1.14,
    intro_asset: tuple[str, int] | None = None,  # (path, duration_ms)
    outro_asset: tuple[str, int] | None = None,  # (path, duration_ms)
    crossfade_ms: int = 18,
    skip_near_start_cold_open: bool = False,
) -> TimelineSpec:
    """构建带微推镜交替、转场音效与片头片尾的非线性 TimelineSpec。"""
    eff_co = None if (skip_near_start_cold_open and should_skip_cold_open(clip_start_ms, cold_open)) else cold_open
    norm_cuts = [c if isinstance(c, Cut) else Cut(c[0], c[1], "cut", "cut") for c in cuts]
    segs = build_segments(
        clip_start_ms,
        clip_end_ms,
        norm_cuts,
        cold_open=eff_co,
        cold_open_jumpcut=cold_open_jumpcut,
        flash_forward=flash_forward,
    )
    blocks: list[TimelineBlock] = []
    if intro_asset is not None:
        blocks.append(TimelineBlock("intro_asset", intro_asset[0], 0, intro_asset[1]))

    zoom_toggle = False
    for idx, seg in enumerate(segs):
        if seg.kind == "flash":
            blocks.append(TimelineBlock("flash", source_path, seg.start_ms, seg.end_ms, zoom=1.08, transition_sfx="whoosh"))
        elif seg.kind == "cold_open":
            blocks.append(
                TimelineBlock(
                    "cold_open",
                    source_path,
                    seg.start_ms,
                    seg.end_ms,
                    zoom=1.08 if punch_in_zoom else 1.0,
                    transition_sfx=cold_open_sfx,
                    overlay_tag=cold_open_tag,
                )
            )
        else:
            # 跳剪微推镜：相邻 body 段存在剪除缝隙时交替 1.0x <-> 1.14x，模拟双机位
            z = 1.0
            if punch_in_zoom:
                prev_is_body = idx > 0 and segs[idx - 1].kind == "body"
                gap_removed = (seg.start_ms - segs[idx - 1].end_ms) if prev_is_body else 0
                if prev_is_body and gap_removed >= 300:
                    zoom_toggle = not zoom_toggle
                z = punch_in_scale if zoom_toggle else 1.0
            blocks.append(TimelineBlock("body", source_path, seg.start_ms, seg.end_ms, zoom=z))

    if outro_asset is not None:
        blocks.append(TimelineBlock("outro_asset", outro_asset[0], 0, outro_asset[1]))

    return TimelineSpec(blocks=tuple(blocks), punch_in_enabled=punch_in_zoom, crossfade_ms=crossfade_ms)