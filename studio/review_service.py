"""审核工作流服务（04 号方案 P1-6，clips0/clips1 双区间数据模型的操作层）。

铁律：
- clips0 只由 AI 写，人工只读；任何人工决定（采纳/否决/精修）落 clips1，parent_id 溯源。
- 渲染只读 adopted=True 的 clips1（P2 渲染引擎强制）。
- 人工边界修改校验 0 ≤ start < end ≤ 素材时长；操作者记 created_by=user:<id>。
"""
from __future__ import annotations

from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from studio.models import (
    StudioCandidate,
    StudioMaterial,
    StudioProject,
    StudioReviewHead,
    StudioTranscript,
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


def list_candidates(
    sf: sessionmaker[Session], project_id: str, *, layer: str | None = None
) -> list[dict]:
    if layer is not None and layer not in ("clips0", "clips1"):
        raise ReviewError(f"非法 layer: {layer}")
    with sf() as s:
        if layer == "clips1":
            return [_candidate_dict(c) for c, _ in current_decisions(s, project_id)]
        q = select(StudioCandidate).where(StudioCandidate.project_id == project_id)
        if layer:
            q = q.where(StudioCandidate.layer == layer)
        rows = s.execute(q.order_by(StudioCandidate.rank_score.desc())).scalars().all()
        return [_candidate_dict(c) for c in rows]


def begin_review_write(s: Session) -> None:
    """SQLite 先拿写锁再读，避免两个重复采纳都看到「没有决定」。"""
    if s.get_bind().dialect.name == "sqlite":
        s.connection().exec_driver_sql("BEGIN IMMEDIATE")


def lock_review_project(s: Session, project_id: str) -> None:
    if s.get_bind().dialect.name != "sqlite":
        s.execute(select(StudioProject.id).where(StudioProject.id == project_id).with_for_update())


def current_decisions(
    s: Session, project_id: str, *, approved_only: bool = False,
) -> list[tuple[StudioCandidate, StudioReviewHead | None]]:
    """每个 clips0 唯一有效决定。升级前无指针的数据取最新历史行，包括最后的否决。"""
    rows = s.execute(
        select(StudioCandidate, StudioReviewHead)
        .outerjoin(
            StudioReviewHead,
            StudioReviewHead.source_id == func.coalesce(StudioCandidate.parent_id, StudioCandidate.id),
        )
        .where(StudioCandidate.project_id == project_id, StudioCandidate.layer == "clips1")
        .order_by(StudioCandidate.created_at.desc(), StudioCandidate.adopted.asc(), StudioCandidate.id.desc())
    ).all()
    seen: set[str] = set()
    current = []
    for c, head in rows:
        key = c.parent_id or c.id
        if key in seen or (head is not None and head.candidate_id != c.id):
            continue
        seen.add(key)
        if not approved_only or c.adopted is True:
            current.append((c, head))
    return sorted(current, key=lambda pair: (-(pair[0].rank_score or 0), pair[0].id))


def _current_for(
    s: Session, source_id: str, project_id: str,
) -> tuple[StudioCandidate | None, StudioReviewHead | None]:
    head = s.get(StudioReviewHead, source_id)
    if head:
        return s.get(StudioCandidate, head.candidate_id), head
    row = s.execute(
        select(StudioCandidate)
        .where(
            StudioCandidate.project_id == project_id, StudioCandidate.layer == "clips1",
            StudioCandidate.parent_id == source_id,
        )
        .order_by(StudioCandidate.created_at.desc(), StudioCandidate.adopted.asc(), StudioCandidate.id.desc())
        .limit(1)
    ).scalar_one_or_none()
    return row, None


def _set_head(
    s: Session, source_id: str, candidate: StudioCandidate, head: StudioReviewHead | None,
    *, invalidate_media: bool,
) -> None:
    s.flush()
    if head is None:
        s.add(StudioReviewHead(
            source_id=source_id, candidate_id=candidate.id,
            revision=1, media_revision=int(invalidate_media),
        ))
    else:
        head.candidate_id = candidate.id
        head.revision += 1
        head.media_revision += int(invalidate_media)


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
    with sf() as s:
        begin_review_write(s)
        src = _get_checked(s, candidate_id, "clips0")
        lock_review_project(s, src.project_id)
        current, head = _current_for(s, src.id, src.project_id)
        dur = _material_duration(s, src.project_id)
        base = current if current is not None and current.adopted else src
        new_start = start_ms if start_ms is not None else base.start_ms
        new_end = end_ms if end_ms is not None else base.end_ms
        new_title = title if title is not None else base.title
        new_caption = caption if caption is not None else base.caption
        _check_bounds(new_start, new_end, dur)
        if current is not None and current.adopted:
            media_changed = (current.start_ms, current.end_ms, current.title) != (new_start, new_end, new_title)
            if media_changed or new_caption != current.caption:
                current.start_ms, current.end_ms = new_start, new_end
                current.title, current.caption = new_title, new_caption
                current.created_by = f"user:{user}"
                _set_head(s, src.id, current, head, invalidate_media=media_changed)
                s.commit()
            return current.id
        c1 = StudioCandidate(
            project_id=src.project_id, layer="clips1", parent_id=src.id,
            start_ms=new_start, end_ms=new_end, clip_type=src.clip_type,
            scores=src.scores, rank_score=src.rank_score, quote=src.quote,
            reason=src.reason,
            title=new_title,
            caption=new_caption,
            hook_plan=src.hook_plan, adopted=True,
            created_by=f"user:{user}",
        )
        s.add(c1)
        _set_head(s, src.id, c1, head, invalidate_media=True)
        s.commit()
        return c1.id


def reject_candidate(
    sf: sessionmaker[Session], candidate_id: str, *, user: str, reason: str
) -> str:
    """否决也落 clips1（adopted=False + 理由），AI 原始候选保留可审计。"""
    if not reason.strip():
        raise ReviewError("否决必须给理由")
    reason = reason.strip()
    with sf() as s:
        begin_review_write(s)
        src = _get_checked(s, candidate_id, "clips0")
        lock_review_project(s, src.project_id)
        current, head = _current_for(s, src.id, src.project_id)
        if current is not None and current.adopted is False and current.rejected_reason == reason:
            return current.id
        c1 = StudioCandidate(
            project_id=src.project_id, layer="clips1", parent_id=src.id,
            start_ms=src.start_ms, end_ms=src.end_ms, clip_type=src.clip_type,
            scores=src.scores, rank_score=src.rank_score, quote=src.quote,
            reason=src.reason, title=src.title, caption=src.caption,
            adopted=False, rejected_reason=reason,
            created_by=f"user:{user}",
        )
        s.add(c1)
        _set_head(s, src.id, c1, head, invalidate_media=True)
        s.commit()
        return c1.id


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
    with sf() as s:
        begin_review_write(s)
        c = _get_checked(s, clips1_id, "clips1")
        lock_review_project(s, c.project_id)
        head = s.get(StudioReviewHead, c.id) if c.parent_id is None else None
        if c.parent_id:
            current, head = _current_for(s, c.parent_id, c.project_id)
            if current is None or current.id != c.id:
                raise ReviewError("这条决定已被替换，请刷新审核台后操作当前决定")
        dur = _material_duration(s, c.project_id)
        new_start = start_ms if start_ms is not None else c.start_ms
        new_end = end_ms if end_ms is not None else c.end_ms
        _check_bounds(new_start, new_end, dur)
        media_changed = (
            (c.start_ms, c.end_ms) != (new_start, new_end)
            or (title is not None and title != c.title)
            or (hook_plan is not None and hook_plan != c.hook_plan)
            or (adopted is not None and adopted != c.adopted)
        )
        if not media_changed and (caption is None or caption == c.caption):
            return _candidate_dict(c)
        c.start_ms, c.end_ms = new_start, new_end
        if title is not None:
            c.title = title
        if caption is not None:
            c.caption = caption
        if hook_plan is not None:
            c.hook_plan = hook_plan
        if adopted is not None:
            c.adopted = adopted
            c.rejected_reason = None if adopted else "撤回采纳"
        c.created_by = f"user:{user}"
        _set_head(s, c.parent_id or c.id, c, head, invalidate_media=media_changed)
        s.commit()
        return _candidate_dict(c)


def get_transcript(sf: sessionmaker[Session], project_id: str) -> dict | None:
    """逐字稿页数据源：项目素材的最新转写（句级+词级）。"""
    with sf() as s:
        p = s.get(StudioProject, project_id)
        if p is None:
            raise ReviewError(f"项目不存在: {project_id}")
        tr = s.execute(
            select(StudioTranscript)
            .where(StudioTranscript.material_id == p.material_id)
            .order_by(StudioTranscript.created_at.desc())
            .limit(1)
        ).scalar_one_or_none()
        if tr is None:
            return None
        return {
            "engine": tr.engine, "model": tr.model, "word_level": tr.word_level,
            "words": tr.words, "sentences": tr.sentences, "hotwords": tr.hotwords,
        }
