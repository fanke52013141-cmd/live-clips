"""LLM 文本级废话精剪（Text-based Rough Cut，吸收 autocut / livestream-clip-editor 思路）。

在单条切片内识别可安全挖除的冗余子句：
- 读弹幕歪楼插播（如“谢谢某某送的小心心”）
- 口误重说的前半截（如“我觉得其实——不是，我意思是……”）
- 连续车轱辘话/冗长口头禅

代码级护栏：
1. 绝不删掉 quote（核心金句）所在词区间
2. 总删减时长占比不得超过 max_cut_ratio（默认 35%）
3. 所有删减区间必须严格对齐词级时间戳，拒绝模型凭空编造时间
4. 失败或 LLM 不可用时自动跳过并记录回执，绝不阻断渲染
"""
from __future__ import annotations

from studio.contracts.text import normalize_text
from studio.engines.base import LLMClient, Word
from studio.pipeline.editlist import Cut

ROUGH_CUT_SYSTEM = (
    "你是资深口播精剪师。给你一条切片的逐词列表（格式: 词索引|文本），请找出**可安全删除**的冗余片段：\n"
    "1. 直播间临时歪楼插播（如感谢礼物、读无关弹幕）\n"
    "2. 口误重说的前半截\n"
    "3. 明显拖沓的连续口头禅（那个那个/就是说/然后然后）\n"
    "原则：宁缺毋滥，绝不破坏正常论述逻辑，绝不删除核心观点/金句。只输出 JSON。"
)

ROUGH_CUT_SCHEMA = {
    "type": "object",
    "required": ["cuts"],
    "properties": {
        "cuts": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["start_idx", "end_idx", "reason"],
                "properties": {
                    "start_idx": {"type": "integer", "minimum": 0},
                    "end_idx": {"type": "integer", "minimum": 0},
                    "reason": {"type": "string"},
                },
            },
        }
    },
}


def _find_quote_word_range(words: list[Word], quote: str) -> tuple[int, int] | None:
    q = normalize_text(quote)
    if not q or not words:
        return None
    parts: list[str] = []
    owners: list[int] = []
    for idx, w in enumerate(words):
        part = normalize_text(w.text)
        parts.append(part)
        owners.extend([idx] * len(part))
    pos = "".join(parts).find(q)
    if pos < 0:
        return None
    return owners[pos], owners[pos + len(q) - 1]


def detect_redundant_clauses(
    words: list[Word] | tuple[Word, ...],
    clip_start_ms: int,
    clip_end_ms: int,
    *,
    quote: str = "",
    llm: LLMClient,
    max_cut_ratio: float = 0.35,
) -> tuple[list[Cut], dict]:
    """返回 (合法 Cut 列表, 审计回执)。"""
    inside = sorted(
        (w for w in words if w.end_ms > clip_start_ms and w.start_ms < clip_end_ms),
        key=lambda w: w.start_ms,
    )
    if len(inside) < 8:
        return [], {"applied": False, "reason": "words_too_few", "cuts": []}

    quote_span = _find_quote_word_range(inside, quote)
    indexed = " ".join(f"{i}:{w.text}" for i, w in enumerate(inside))
    user = (
        f"核心金句（严禁删除）: {quote or '无'}\n"
        f"逐词列表:\n{indexed}\n"
        '输出 {"cuts":[{"start_idx":0,"end_idx":2,"reason":"理由"}]}，无冗余则输出 {"cuts":[]}'
    )
    try:
        out = llm.chat_json(ROUGH_CUT_SYSTEM, user, ROUGH_CUT_SCHEMA)
    except Exception as err:
        return [], {"applied": False, "reason": f"llm_error: {type(err).__name__}: {err}", "cuts": []}

    clip_dur = max(1, clip_end_ms - clip_start_ms)
    budget_ms = int(clip_dur * max_cut_ratio)
    used_ms = 0
    cuts: list[Cut] = []
    rejected: list[dict] = []

    for item in out.get("cuts", []):
        si, ei = int(item["start_idx"]), int(item["end_idx"])
        reason = str(item.get("reason") or "冗余句")[:60]
        if not (0 <= si <= ei < len(inside)):
            rejected.append({"start_idx": si, "end_idx": ei, "why": "词索引越界"})
            continue
        if quote_span is not None and not (ei < quote_span[0] or si > quote_span[1]):
            rejected.append({"start_idx": si, "end_idx": ei, "why": "触及核心金句，禁止删除"})
            continue
        s_ms = max(clip_start_ms, inside[si].start_ms)
        e_ms = min(clip_end_ms, inside[ei].end_ms)
        dur = e_ms - s_ms
        if dur < 150:
            continue
        if used_ms + dur > budget_ms:
            rejected.append({"start_idx": si, "end_idx": ei, "why": "超出最大删减比例护栏"})
            continue
        used_ms += dur
        cuts.append(Cut(s_ms, e_ms, "rough_cut", f"废话精剪: {reason}"))

    return cuts, {
        "applied": True,
        "removed_ms": used_ms,
        "ratio": round(used_ms / clip_dur, 3),
        "cuts": [{"start_ms": c.start_ms, "end_ms": c.end_ms, "reason": c.reason} for c in cuts],
        "rejected": rejected,
    }
