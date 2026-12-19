"""审核工作流服务（04 号方案 P1-6，clips0/clips1 双区间数据模型的操作层）。

铁律：
- clips0 只由 AI 写，人工只读；任何人工决定（采纳/否决/精修）落 clips1，parent_id 溯源。
- 渲染只读 adopted=True 的 clips1（P2 渲染引擎强制）。
- 人工边界修改校验 0 ≤ start < end ≤ 素材时长；操作者记 created_by=user:<id>。
"""
from __future__ import annotations

from sqlalchemy import and_, func, or_, select, text
from sqlalchemy.orm import Session, aliased, sessionmaker

from studio.models import (
    StudioCandidate,
    StudioMaterial,
    StudioProject,
)


class ReviewError(ValueError):
    pass


def _candidate_dict(c: StudioCandidate) -> dict:
    return {
        "id": c.id, "project_id": c.project_id, "layer": c.layer,
        "parent_id": c.parent_id, "start_ms": c.start_ms, "end_ms": c.end_ms,
        "clip_type": c.clip_type, "scores": c.scores, "rank_score": c.rank_score,
        "quote": c.quote, "reason": c.reason, "title": c.title, "caption": c.caption,
        "hook_plan": c.hook_plan, "adopted": c.adopted,
        "rejected_reason": c.rejected_reason, "created_by": c.created_by,
    }


def current_review_condition():
    """Current revision per source, also for databases that already contain duplicates."""
    newer = aliased(StudioCandidate)
    row = StudioCandidate
    return ~select(newer.id).where(
        newer.project_id == row.project_id,
        newer.layer == "clips1",
        func.coalesce(newer.parent_id, newer.id) == func.coalesce(row.parent_id, row.id),
        or_(newer.created_at > row.created_at,
            and_(newer.created_at == row.created_at, newer.id > row.id)),
    ).correlate(row).exists()


def _serialize_decisions(s: Session) -> None:
    # SQLite's deferred SELECT followed by INSERT otherwise admits two identical retries.
    if s.get_bind().dialect.name == "sqlite":
        s.execute(text("BEGIN IMMEDIATE"))


def _current(s: Session, source: StudioCandidate) -> StudioCandidate | None:
    family = source.parent_id or source.id
    return s.scalar(select(StudioCandidate).where(
        StudioCandidate.project_id == source.project_id, StudioCandidate.layer == "clips1",
        func.coalesce(StudioCandidate.parent_id, StudioCandidate.id) == family,
        current_review_condition(),
    ))


def _record(s: Session, source: StudioCandidate, head: StudioCandidate | None,
            user: str, **changes) -> StudioCandidate:
    base = head if head is not None else source
    fields = {name: getattr(base, name) for name in (
        "start_ms", "end_ms", "clip_type", "scores", "rank_score", "quote",
        "reason", "title", "caption", "hook_plan", "adopted", "rejected_reason",
    )}
    fields.update(changes)
    if head is not None and all(getattr(head, k) == v for k, v in fields.items()):
        return head
    # Monotonic ordering survives clock rollback and equal-microsecond writes.
    from datetime import datetime, timedelta, timezone
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    if head is not None and head.created_at is not None:
        now = max(now, head.created_at.replace(tzinfo=None) + timedelta(microseconds=1))
    row = StudioCandidate(project_id=source.project_id, layer="clips1",
                          parent_id=source.parent_id or source.id,
                          created_at=now, created_by=f"user:{user}", **fields)
    s.add(row)
    s.flush()
    return row


def list_candidates(
    sf: sessionmaker[Session], project_id: str, *, layer: str | None = None
) -> list[dict]:
    if layer is not None and layer not in ("clips0", "clips1"):
        raise ReviewError(f"非法 layer: {layer}")
    with sf() as s:
        q = select(StudioCandidate).where(StudioCandidate.project_id == project_id)
        q = q.where(or_(StudioCandidate.layer != "clips1", current_review_condition()))
        if layer:
            q = q.where(StudioCandidate.layer == layer)
        rows = s.execute(q.order_by(StudioCandidate.rank_score.desc())).scalars().all()
        return [_candidate_dict(c) for c in rows]


def _get_checked(s: Session, candidate_id: str, expect_layer: str) -> StudioCandidate:
    c = s.get(StudioCandidate, candidate_id)
    if c is None:
        raise ReviewError(f"候选不存在: {candidate_id}")
    if c.layer != expect_layer:
        raise ReviewError(f"只能操作 {expect_layer}，实际 {c.layer}")
    return c


def _material_duration(s: Session, project_id: str) -> int:
    p = s.get(StudioProject, project_id)
    if p is None:
        raise ReviewError(f"项目不存在: {project_id}")
    m = s.get(StudioMaterial, p.material_id)
    return (m.duration_ms if m else None) or 0


def _check_bounds(start_ms: int, end_ms: int, duration_ms: int) -> None:
    if not (0 <= start_ms < end_ms):
        raise ReviewError(f"非法区间: {start_ms}-{end_ms}")
    if duration_ms and end_ms > duration_ms:
        raise ReviewError(f"出点超素材时长: {end_ms} > {duration_ms}")


def adopt_candidate(
    sf: sessionmaker[Session],
    candidate_id: str,
    *,
    user: str,
    start_ms: int | None = None,
    end_ms: int | None = None,
    title: str | None = None,
    caption: str | None = None,
) -> str:
    """采纳 clips0 → 生成 clips1（可带入出点/标题/文案修改）。返回 clips1 id。"""
    with sf.begin() as s:
        _serialize_decisions(s)
        src = _get_checked(s, candidate_id, "clips0")
        head = _current(s, src)
        base = head if head is not None else src
        changes = {k: v for k, v in dict(start_ms=start_ms, end_ms=end_ms,
                                          title=title, caption=caption).items() if v is not None}
        _check_bounds(changes.get("start_ms", base.start_ms), changes.get("end_ms", base.end_ms),
                      _material_duration(s, src.project_id))
        return _record(s, src, head, user, adopted=True, rejected_reason=None, **changes).id


def reject_candidate(
    sf: sessionmaker[Session], candidate_id: str, *, user: str, reason: str
) -> str:
    """否决也落 clips1（adopted=False + 理由），AI 原始候选保留可审计。"""
    if not reason.strip():
        raise ReviewError("否决必须给理由")
    with sf.begin() as s:
        _serialize_decisions(s)
        src = _get_checked(s, candidate_id, "clips0")
        return _record(s, src, _current(s, src), user, adopted=False,
                       rejected_reason=reason.strip()).id


def update_clips1(
    sf: sessionmaker[Session],
    clips1_id: str,
    *,
    user: str,
    start_ms: int | None = None,
    end_ms: int | None = None,
    title: str | None = None,
    caption: str | None = None,
    hook_plan: dict | None = None,
    adopted: bool | None = None,
) -> dict:
    """人工精修 clips1。clips0 不可改（_get_checked 强制）。"""
    with sf.begin() as s:
        _serialize_decisions(s)
        c = _get_checked(s, clips1_id, "clips1")
        head = _current(s, c)
        if head is None or c.id != head.id:
            raise ReviewError("这条审核版本已经过期，请刷新并编辑当前版本")
        changes = {k: v for k, v in dict(start_ms=start_ms, end_ms=end_ms, title=title,
                                          caption=caption, hook_plan=hook_plan,
                                          adopted=adopted).items() if v is not None}
        _check_bounds(changes.get("start_ms", c.start_ms), changes.get("end_ms", c.end_ms),
                      _material_duration(s, c.project_id))
        if adopted:
            changes["rejected_reason"] = None
        return _candidate_dict(_record(s, c, c, user, **changes))


def get_transcript(sf: sessionmaker[Session], project_id: str) -> dict | None:
    """逐字稿页数据源：项目素材的最新转写（句级+词级）。"""
    with sf() as s:
        p = s.get(StudioProject, project_id)
        if p is None:
            raise ReviewError(f"项目不存在: {project_id}")
        from studio.engines.cache import project_transcript

        tr = project_transcript(s, p)
        if tr is None:
            return None
        return {
            "engine": tr.engine, "model": tr.model, "word_level": tr.word_level,
            "words": tr.words, "sentences": tr.sentences, "hotwords": tr.hotwords,
        }