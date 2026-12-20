"""Top-K Pairwise/Listwise relative reranker (Clips Kitty add-only bonus pattern).

Absolute LLM scores tend to cluster around 7-8. Comparing the top-K candidates
side-by-side in a single call produces much sharper ordering.
Bonus is strictly add-only (0..+8) so reranking never degrades a valid candidate
or crashes the pipeline on LLM failure.
"""
from __future__ import annotations

from studio.engines.base import LLMClient

RERANK_BONUS = (8.0, 6.0, 4.5, 3.0, 2.0, 1.0, 0.5, 0.0)

RERANK_SYSTEM = (
    "你是资深短视频主编。请把下面这组候选切片横向两两对比，按「用户在信息流刷到时停下来看完并转发」"
    "的真实概率从强到弱严格排序（不得并列）。优先看：前 3 秒钩子是否反常识/有冲突、"
    "观点密度是否高、脱离上下文能否独立看懂。只输出 JSON。"
)

RERANK_SCHEMA = {
    "type": "object",
    "required": ["ranking"],
    "properties": {
        "ranking": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["index", "reason"],
                "properties": {
                    "index": {"type": "integer", "minimum": 0},
                    "reason": {"type": "string"},
                },
            },
        }
    },
}


def rerank_top_candidates(
    candidates: list[dict],
    llm: LLMClient,
    *,
    top_k: int = 8,
    enabled: bool = True,
) -> tuple[list[dict], dict]:
    """Rerank top-K candidates by relative comparison; returns (candidates, receipt)."""
    if not enabled or len(candidates) < 2:
        return candidates, {"applied": False, "reason": "skipped_or_too_few"}

    ordered = sorted(
        candidates,
        key=lambda c: float(c.get("rank_score") or 0.0),
        reverse=True,
    )
    pool = ordered[: min(top_k, len(ordered))]
    lines = []
    for idx, c in enumerate(pool):
        dur_s = round((int(c["end_ms"]) - int(c["start_ms"])) / 1000.0, 1)
        lines.append(
            f"[{idx}] 标题:{c.get('title', '')} | 时长:{dur_s}s | "
            f"初评:{c.get('rank_score', 0)} | 金句:{c.get('quote', '')} | 理由:{c.get('reason', '')}"
        )
    user = (
        "请对以下候选从最强到最弱排序，每个 index 仅出现一次：\n"
        + "\n".join(lines)
        + '\n输出 {"ranking":[{"index":0,"reason":"胜出理由"}]}'
    )
    try:
        out = llm.chat_json(RERANK_SYSTEM, user, RERANK_SCHEMA)
    except Exception as err:
        return candidates, {"applied": False, "reason": f"llm_error: {type(err).__name__}: {err}"}

    seen: set[int] = set()
    valid_ranks: list[tuple[int, str]] = []
    for item in out.get("ranking", []):
        idx = item.get("index")
        if isinstance(idx, int) and 0 <= idx < len(pool) and idx not in seen:
            seen.add(idx)
            valid_ranks.append((idx, str(item.get("reason") or "")[:80]))

    if not valid_ranks:
        return candidates, {"applied": False, "reason": "empty_valid_ranking"}

    applied_log: list[dict] = []
    for rank_pos, (idx, reason) in enumerate(valid_ranks):
        bonus = RERANK_BONUS[rank_pos] if rank_pos < len(RERANK_BONUS) else 0.0
        c = pool[idx]
        scores = c.setdefault("scores", {})
        scores["rerank_position"] = rank_pos + 1
        scores["rerank_bonus"] = bonus
        scores["rerank_reason"] = reason
        base = float(c.get("rank_score") or 0.0)
        c["rank_score"] = min(99.0, round(base + bonus, 1))
        applied_log.append({"title": c.get("title"), "rank": rank_pos + 1, "bonus": bonus, "reason": reason})

    candidates.sort(
        key=lambda c: (
            float(c.get("rank_score") or 0.0),
            -int((c.get("scores") or {}).get("rerank_position", 999)),
        ),
        reverse=True,
    )
    return candidates, {"applied": True, "count": len(valid_ranks), "ranking": applied_log}
