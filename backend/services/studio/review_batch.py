"""One atomic decision ledger for platform variants in the current candidate review run.

Decisions govern authorization to deliver; job status reports how rendering went. A
withdrawal invalidates future app downloads, never erases an existing file or pretends
to retrieve a copy the user already downloaded.
"""
from hashlib import sha256
import json
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

Decision = Literal['pending', 'adopted', 'rejected', 'withdrawn']
Action = Literal['adopt', 'reject', 'withdraw', 'retry']
KEEP_COMMANDS = 200


class ReviewLine(BaseModel):
    model_config = ConfigDict(extra='forbid')
    variant_id: str = Field(min_length=1, max_length=100)
    review_revision: int = Field(ge=1)


class ReviewCommand(BaseModel):
    model_config = ConfigDict(extra='forbid')
    review_attempt_id: str = Field(min_length=1, max_length=100)
    action: Action
    idempotency_key: str = Field(min_length=8, max_length=100, pattern=r'^[A-Za-z0-9_.:-]+$')
    variants: list[ReviewLine] = Field(min_length=1, max_length=100)

    @model_validator(mode='after')
    def unique_variants(self):
        if len({row.variant_id for row in self.variants}) != len(self.variants):
            raise ValueError('同一条成片不能在一批中重复提交')
        return self


def managed(data, item):
    # Phase 1 already stamped variant output ownership. Its manual confirmation
    # is the production receipt; automatic output ownership is generation.
    source = item.get('produced_by_attempt')
    current = (data.get('generation') or {}).get('review_attempt_id')
    return bool(item.get('review_decision') or (source and (
        source == current or any(a.get('attempt_id') == source and a.get('kind') == 'production'
                                 for a in data.get('attempts') or []))))


def decision(item):
    return item.get('review_decision') or ('pending' if item.get('status') == 'on_demand' else 'adopted')


def revision(item):
    return int(item.get('review_revision') or 1)


def public_variant(data, item):
    return {**item, 'review_decision': decision(item), 'review_revision': revision(item)} if managed(data, item) else item


def job_withdrawn(data, job):
    return bool(job.get('review_withdrawn')) or any(
        v.get('draft_id') == job.get('draft_id') and v.get('review_decision') in ('withdrawn', 'rejected')
        for v in data.get('output_variants') or []
    )


def delivery_allowed(data, job):
    if job_withdrawn(data, job):
        return False
    # Older jobs didn't consistently store variant links. Draft ownership covers
    # their output history too, while truly standalone/manual drafts still work.
    return all(not managed(data, v) or decision(v) == 'adopted'
               for v in data.get('output_variants') or [] if v.get('draft_id') == job.get('draft_id'))


def record_decision(item, state):
    item.update(review_decision=state, review_revision=revision(item) + 1)


def _withdraw(data, item):
    for job in data.get('jobs') or []:
        if job.get('draft_id') == item['draft_id'] or job['job_id'] == item.get('render_job_id'):
            job['review_withdrawn'] = True
            if job.get('status') == 'queued':
                job.update(status='cancelled', error_code='cancelled')
    # Isolate callbacks already in flight; do not delete existing media or mutate
    # historical job snapshots. A later explicit adoption gets a new job id.
    item['status'] = 'on_demand'
    for key in ('error', 'error_code', 'instance', 'needs_prepare', 'preparation_run_id',
                'render_attempt_id', 'render_dispatch_claimed', 'render_dispatch_instance'):
        item.pop(key, None)


def _after_withdrawal(data):
    from backend.services.studio import attempts, store
    generation = data['generation']
    adopted = [v for v in data['output_variants']
               if v.get('produced_by_attempt') == generation['review_attempt_id'] and decision(v) == 'adopted']
    live = attempts.current(data)
    scope = attempts.round_outputs(data)
    if live and live['kind'] == 'generation':
        if any(v.get('status') != 'on_demand' and decision(v) == 'adopted' for v in scope or ()):
            store.settle_generation(data)
        else:
            live.update(state='abandoned', finished_at=store.now())
            generation.pop('attempt_id', None)  # withdrawal is not a failed production
    if any(v.get('status') in ('preparing', 'queued', 'running') for v in adopted):
        return
    complete = sum(v.get('status') == 'completed' for v in adopted)
    failed = [v for v in adopted if v.get('status') == 'failed']
    status = ('partial' if complete and failed else 'completed' if complete else 'failed' if failed
              else 'awaiting_review')
    generation.update(status=status, completed_variant_count=complete, not_redone_failed_count=0)
    for key in ('error', 'error_code', 'failure_stage', 'upstream_error_type', 'secondary_error_codes',
                'secondary_upstream_error_types', 'secondary_failure_stages', 'finished_at'):
        generation.pop(key, None)
    if failed:
        generation.update(error=failed[0].get('error'), error_code=failed[0].get('error_code'),
                          failure_stage='render', finished_at=store.now())
    elif complete:
        generation['finished_at'] = store.now()
    analysis = data.get('analysis') or {}
    if analysis.get('phase') == 'rendering' and (analysis.get('status') == 'running' or not failed):
        for key in ('message', 'instance', 'percent', 'error', 'error_code', 'failure_stage',
                    'upstream_error_type', 'secondary_error_codes', 'secondary_failure_stages', 'secondary_upstream_error_types'):
            analysis.pop(key, None)
        analysis.update(status='failed' if status == 'failed' else 'completed',
                        outcome=status if status in ('completed', 'partial', 'failed') else 'completed')


def _at_review_gate(data, run_id):
    from backend.services.studio import store
    generation = data.get('generation') or {}
    if (generation.get('review_attempt_id') != run_id
            or generation.get('status') not in ('awaiting_review', 'rendering', 'completed', 'partial', 'failed')):
        raise store.ConflictError('审核轮次已变化或候选还没就绪，请刷新后重试')


def _validate_rows(data, command):
    from backend.services.studio import store
    by_id = {v['id']: v for v in data.get('output_variants') or []}
    source_drafts = {d['id'] for d in data.get('drafts') or []}
    rows = []
    for request in command.variants:
        item = by_id.get(request.variant_id)
        if not item or item.get('produced_by_attempt') != command.review_attempt_id:
            raise store.ConflictError('所选候选不属于当前项目的审核轮次，请刷新后重试')
        if revision(item) != request.review_revision:
            raise store.ConflictError('候选已在另一窗口更新，请刷新后重试')
        chosen = decision(item)
        if command.action == 'adopt' and (chosen not in ('pending', 'rejected', 'withdrawn') or item.get('status') != 'on_demand'):
            raise store.ConflictError('所选版本已经采纳，请刷新后重试')
        if command.action == 'reject' and chosen != 'pending':
            raise store.ConflictError('只能拒绝未审核的候选；已采纳版本可撤回')
        if command.action == 'withdraw' and chosen != 'adopted':
            raise store.ConflictError('只能撤回已采纳版本')
        if command.action == 'retry' and (chosen != 'adopted' or item.get('status') != 'failed'):
            raise store.ConflictError('只能重试已采纳且失败的所选版本')
        if command.action in ('adopt', 'retry') and item.get('draft_id') not in source_drafts:
            raise store.ConflictError('所选候选缺少来源草稿，请刷新后重试')
        rows.append(item)
    return rows


def execute(project_id, command: ReviewCommand):
    from backend.core.failure_codes import UserFacingError
    from backend.services.studio import jobs, store
    from backend.services.studio.project_completion import sync_project_completion

    fingerprint = sha256(json.dumps(command.model_dump(exclude={'idempotency_key'}), sort_keys=True).encode()).hexdigest()
    requested_ids = [r.variant_id for r in command.variants]

    def reserve(data):
        _at_review_gate(data, command.review_attempt_id)
        ledger = data.setdefault('review_commands', [])
        previous = next((r for r in ledger if r['key'] == command.idempotency_key), None)
        if previous:
            if previous['fingerprint'] != fingerprint:
                raise store.ConflictError('同一次请求不能变更所选候选或操作')
            return [], False, True
        rows = _validate_rows(data, command)  # validate the entire batch before altering any decision
        prepare, dispatch = [], False
        for item in rows:
            if command.action == 'adopt':
                jobs._claim_review_selection(data, item)
                record_decision(item, 'adopted')
                token = jobs._start_preparing(data, item)
                prepare.append((item['id'], token))
            elif command.action == 'reject':
                record_decision(item, 'rejected')
            elif command.action == 'withdraw':
                record_decision(item, 'withdrawn')
                _withdraw(data, item)
            else:
                record_decision(item, 'adopted')
                token = jobs.claim_variant_retry(data, item)
                if token:
                    prepare.append((item['id'], token))
                else:
                    dispatch = True
        if command.action == 'withdraw':
            _after_withdrawal(data)
        ledger.append({'key': command.idempotency_key, 'fingerprint': fingerprint})
        del ledger[:-KEEP_COMMANDS]
        return prepare, dispatch, False

    prepare, dispatch, replayed = store.change(project_id, reserve)
    for variant_id, token in prepare:
        try:
            jobs._submit_on_demand(project_id, variant_id, token)
        except UserFacingError:
            # Dispatch refusal is already written to this version. Keep working
            # on the remaining selected platforms instead of losing the batch.
            continue
    if dispatch:
        jobs._dispatch_pending_variants(project_id)
    if not replayed:
        sync_project_completion(project_id)
    data = store.read(project_id)
    rows = {row['id']: row for row in data.get('output_variants') or []}
    return {'action': command.action, 'variants': [public_variant(data, rows[vid]) for vid in requested_ids if vid in rows]}
