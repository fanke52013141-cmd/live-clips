"""选段输出契约（04 号方案 §7.1，代码级铁律）。

流程：JSON Schema 强校验 → 时间戳越界检查 → 句/词边界吸附（偏移>2s 丢弃）
→ 时长硬约束 → quote 防幻觉（片段内精确原文及时间证据）→ NMS 去重 → 批内归一评分。
所有丢弃带原因，供任务回执审计。
"""
from __future__ import annotations

import re

import jsonschema

from studio.contracts.text import normalize_text
from studio.engines.base import TranscriptResult

# 时长硬约束（毫秒），live_type 预设；项目级覆盖经 duration_range 传入
DURATION_PRESETS: dict[str, tuple[int, int]] = {
    "ecommerce": (15_000, 60_000),
    "knowledge": (25_000, 120_000),
    "story": (60_000, 180_000),
    "entertainment": (15_000, 90_000),
    "game": (15_000, 90_000),
    "talent": (15_000, 90_000),
}
DEFAULT_DURATION = (15_000, 120_000)

MAX_SNAP_OFFSET_MS = 2_000
IOU_THRESHOLD = 0.5
WEAK_THRESHOLD = 60.0
HYBRID_WEAK_THRESHOLD = 65.0

_WEIGHTS = {"hook": 0.35, "flow": 0.25, "value": 0.25, "trend": 0.15}

# 分垂类权重（知识/口播访谈更看重 hook 与 value 密度）
LIVE_TYPE_WEIGHTS: dict[str, dict[str, float]] = {
    "knowledge": {"hook": 0.35, "value": 0.35, "flow": 0.20, "trend": 0.10},
    "ecommerce": {"hook": 0.30, "value": 0.30, "flow": 0.20, "trend": 0.20},
    "entertainment": {"hook": 0.40, "value": 0.15, "flow": 0.20, "trend": 0.25},
    "game": {"hook": 0.40, "value": 0.15, "flow": 0.20, "trend": 0.25},
}

_DANGLING_OPENERS = (
    "但是", "所以", "所以说", "不过", "而且", "接着", "刚才", "前面说",
    "他刚才", "那个东西", "这玩意", "这个事儿", "因此",
)
_CONTRAST_MARKERS = (
    "其实", "真相", "千万别", "不要", "错了", "反而", "本质", "根本",
    "最大", "唯一", "为什么", "怎么", "难道", "居然", "竟然", "90%", "99%",
)
_NUMBER_RE = re.compile(r"\d+|[一二三四五六七八九十百千万亿两]+[%％倍块元万亿年个月天小时分钟]")

_SCORE_DIM = {"type": "number", "minimum": 0, "maximum": 10}

CANDIDATE_SCHEMA: dict = {
    "type": "object",
    "required": ["candidates"],
    "properties": {
        "candidates": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["start_ms", "end_ms", "quote", "title", "scores"],
                "properties": {
                    "start_ms": {"type": "integer", "minimum": 0},
                    "end_ms": {"type": "integer", "minimum": 0},
                    "quote": {"type": "string", "minLength": 1},
                    "title": {"type": "string", "minLength": 1},
                    "clip_type": {"type": "string"},
                    "reason": {"type": "string"},
                    "caption": {"type": "string"},
                    "mood": {"type": "string"},
                    "editing_pattern": {"type": "string"},
                    "teaser_quote": {"type": "string"},
                    "scores": {
                        "type": "object",
                        "required": ["hook", "flow", "value", "trend"],
                        "properties": {
                            "hook": _SCORE_DIM,
                            "flow": _SCORE_DIM,
                            "value": _SCORE_DIM,
                            "trend": _SCORE_DIM,
                            "reasons": {"type": "object"},
                        },
                    },
                },
            },
        }
    },
}


class ContractError(ValueError):
    """LLM 输出不符合契约（重试后仍失败 → 任务 failed，不静默）。"""


def validate_selection_output(out: dict) -> None:
    try:
        jsonschema.validate(out, CANDIDATE_SCHEMA)
    except jsonschema.ValidationError as e:
        raise ContractError(f"选段输出不符合契约: {e.message} @ {list(e.absolute_path)}") from e


def weighted(scores: dict, live_type: str | None = None) -> float:
    weights = LIVE_TYPE_WEIGHTS.get((live_type or "").strip().lower(), _WEIGHTS)
    return sum(float(scores.get(k, 0)) * w for k, w in weights.items())


def evaluate_hard_metrics(c: dict, tr: TranscriptResult) -> dict:
    """Layer 1 代码确定性硬指标（零 LLM 幻觉）：悬空指代检测 + 前 3 秒信息密度。"""
    start_ms = int(c["start_ms"])
    end_ms = int(c["end_ms"])
    opening_end = min(end_ms, start_ms + 3_500)
    opening_text = "".join(
        s.text for s in tr.sentences if s.end_ms > start_ms and s.start_ms < opening_end
    ).strip()
    head = opening_text[:12]
    dangling = any(head.startswith(p) for p in _DANGLING_OPENERS)
    dangling_penalty = 12.0 if dangling else 0.0

    density = 45.0
    if _NUMBER_RE.search(opening_text):
        density += 20.0
    if any(m in opening_text for m in _CONTRAST_MARKERS):
        density += 20.0
    if "？" in opening_text or "?" in opening_text:
        density += 15.0
    density = min(100.0, density)
    return {
        "dangling_ref": dangling,
        "dangling_penalty": dangling_penalty,
        "opening_density": round(density, 1),
    }


def hybrid_score_candidates(
    candidates: list[dict],
    tr: TranscriptResult,
    *,
    live_type: str = "knowledge",
) -> None:
    """三层混合绝对评分（废除盲目 Min-Max 40-99 拉伸，保留绝对淘汰门槛）。"""
    for c in candidates:
        scores = c.setdefault("scores", {})
        sem = weighted(scores, live_type=live_type) * 10.0  # 0..100
        hard = evaluate_hard_metrics(c, tr)
        hard_score = hard["opening_density"]
        raw = 0.72 * sem + 0.28 * hard_score - hard["dangling_penalty"]
        final = round(max(0.0, min(99.0, raw)), 1)
        scores["hybrid"] = {
            "semantic_score": round(sem, 1),
            **hard,
            "live_type": live_type,
        }
        c["rank_score"] = final
        scores["not_recommended"] = final < HYBRID_WEAK_THRESHOLD


def rank_normalize(candidates: list[dict]) -> None:
    """批内归一 40-99：分数是排序器不是预言机；<60 标 not_recommended。"""
    if not candidates:
        return
    vals = [weighted(c.get("scores", {})) for c in candidates]
    lo, hi = min(vals), max(vals)
    for c, v in zip(candidates, vals):
        c["rank_score"] = round(40 + 59 * (v - lo) / (hi - lo), 1) if hi > lo else 76.0
        c.setdefault("scores", {})["not_recommended"] = c["rank_score"] < WEAK_THRESHOLD


def _nearest(value: int, options: list[int]) -> tuple[int, int]:
    best = min(options, key=lambda o: abs(o - value))
    return best, abs(best - value)


def snap_boundaries(c: dict, tr: TranscriptResult) -> str | None:
    """句→词边界吸附（镜头级在 P2）。返回丢弃原因或 None；偏移写入 c['snap']。"""
    starts = [s.start_ms for s in tr.sentences]
    ends = [s.end_ms for s in tr.sentences]
    if tr.word_level and tr.words:
        starts = [w.start_ms for w in tr.words]
        ends = [w.end_ms for w in tr.words]
    if not starts or not ends:
        return "转写无边界可吸附"
    new_start, off_s = _nearest(int(c["start_ms"]), starts)
    new_end, off_e = _nearest(int(c["end_ms"]), ends)
    if off_s > MAX_SNAP_OFFSET_MS or off_e > MAX_SNAP_OFFSET_MS:
        return f"吸附偏移超限(>{MAX_SNAP_OFFSET_MS}ms): start={off_s} end={off_e}"
    c["snap"] = {"start_offset_ms": off_s, "end_offset_ms": off_e}
    c["start_ms"], c["end_ms"] = new_start, new_end
    if new_end <= new_start:
        return "吸附后区间为空"
    return None


def quote_ok(quote: str, text_norm: str) -> bool:
    """引语不是摘要：可忽略空白，不能替换数字、地名或一个短词。"""
    q = normalize_text(quote)
    return bool(q) and q in text_norm


def quote_evidence(quote: str, tr: TranscriptResult, start: int, end: int) -> dict | None:
    """Return the timestamped *source* match, never a timestamp proposed by the LLM.

    Prefer words for precise bounds. Some engines omit punctuation in the word
    track: a fully contained sentence is still valid evidence at sentence precision.
    Never use a partially intersecting sentence to authenticate an outside quote.
    """
    q = normalize_text(quote)
    if not q:
        return None
    tracks = []
    if tr.word_level and tr.words:
        tracks.append(("word", tr.words))
    tracks.append(("sentence", tr.sentences))
    for precision, track in tracks:
        parts = []
        owners = []
        for unit in track:
            if start <= unit.start_ms < unit.end_ms <= end:
                part = normalize_text(unit.text)
                parts.append(part)
                owners.extend([unit] * len(part))
        index = "".join(parts).find(q)
        if index >= 0:
            return {"start_ms": owners[index].start_ms,
                    "end_ms": owners[index + len(q) - 1].end_ms,
                    "precision": precision, "match": "exact"}
    return None


def _iou(a: dict, b: dict) -> float:
    inter = max(0, min(a["end_ms"], b["end_ms"]) - max(a["start_ms"], b["start_ms"]))
    union = max(a["end_ms"], b["end_ms"]) - min(a["start_ms"], b["start_ms"])
    return inter / union if union > 0 else 0.0


def nms(candidates: list[dict], threshold: float = IOU_THRESHOLD) -> tuple[list[dict], list[dict]]:
    """IoU>threshold 保留高分。返回 (保留, 丢弃带原因)。"""
    ordered = sorted(candidates, key=lambda c: weighted(c.get("scores", {})), reverse=True)
    kept: list[dict] = []
    dropped: list[dict] = []
    for c in ordered:
        if any(_iou(c, k) > threshold for k in kept):
            dropped.append({"title": c.get("title"), "reason": "重叠去重(NMS)"})
        else:
            kept.append(c)
    return kept, dropped


def process_candidates(
    out: dict,
    tr: TranscriptResult,
    *,
    live_type: str,
    duration_ms: int | None = None,
    duration_range: tuple[int, int] | None = None,
) -> tuple[list[dict], list[dict]]:
    """契约主入口。返回 (kept 含 rank_score, discarded 含原因)。

    Schema 不合法抛 ContractError（任务 failed）；单条违规只丢弃该条并留证。
    """
    validate_selection_output(out)
    lo, hi = duration_range or DURATION_PRESETS.get(live_type, DEFAULT_DURATION)
    limit = duration_ms if duration_ms is not None else (tr.sentences[-1].end_ms if tr.sentences else 0)

    kept: list[dict] = []
    discarded: list[dict] = []
    for c in out.get("candidates", []):
        c = dict(c)  # 不改 LLM 原始输出，留证用原始值
        why: str | None = None
        if not (0 <= c["start_ms"] < c["end_ms"] <= limit):
            why = "时间戳越界"
        if why is None:
            why = snap_boundaries(c, tr)
        if why is None and not (lo <= c["end_ms"] - c["start_ms"] <= hi):
            why = f"时长不符({(c['end_ms'] - c['start_ms']) / 1000:.1f}s, 要求{lo / 1000:.0f}-{hi / 1000:.0f}s)"
        if why is None:
            evidence = quote_evidence(c["quote"], tr, c["start_ms"], c["end_ms"])
            if evidence is None:
                why = "quote 非本片段转写原文（防幻觉）"
            else:
                # scores already persists with the candidate; overwrite any model-supplied evidence.
                c["scores"] = {**c["scores"], "quote_evidence": evidence}
        if why:
            discarded.append({"title": c.get("title"), "reason": why})
        else:
            kept.append(c)

    kept, nms_dropped = nms(kept)
    discarded.extend(nms_dropped)
    rank_normalize(kept)
    return kept, discarded