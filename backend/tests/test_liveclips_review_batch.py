"""Atomic candidate decisions over the real Studio API and local FFmpeg."""
import pytest

from backend.services.studio import jobs, publishing, store
from backend.tests.test_liveclips_candidate_review import (  # noqa: F401 - pytest fixtures
    client, confirm, review_worker, root, source, upload_review,
)


def candidates(client, source, review_worker, monkeypatch):
    monkeypatch.setattr(jobs, 'run_content', lambda *_: [
        {'generated_title': '合成示例', 'start_time_seconds': .2, 'end_time_seconds': 2.8},
    ])
    monkeypatch.setattr(jobs, '_design_covers', lambda *_: None)
    project, plan_id = upload_review(client, source, review_worker)
    state = confirm(client, project, plan_id, review_worker)
    assert len(state['output_variants']) == 2 and not review_worker.calls
    return project, state


def command(state, key, action, *variants):
    return {'review_attempt_id': state['generation']['review_attempt_id'], 'idempotency_key': key,
            'action': action, 'variants': [{'variant_id': v['id'], 'review_revision': v['review_revision']} for v in variants]}


def rows(state):
    return {v['strategy_id']: v for v in state['output_variants']}


def drain(worker):
    while worker.calls:
        worker.one()


def variant_kit(project, item):
    return f"{project}/output-variants/{item['id']}/kit"


def export_video(project, item):
    return f"{project}/exports/{item['render_job_id']}/video?download=true"


def test_atomic_batch_rejects_wrong_revision_or_project_and_is_idempotent(client, source, review_worker, monkeypatch):
    project, state = candidates(client, source, review_worker, monkeypatch)
    another, different = candidates(client, source, review_worker, monkeypatch)
    a, b = rows(state).values()
    alien = next(iter(rows(different).values()))
    for invalid in (command(state, 'atomic-invalid-a', 'adopt', a, {**b, 'review_revision': 99}),
                    command(state, 'atomic-invalid-b', 'adopt', a, alien),
                    command(different, 'atomic-invalid-c', 'adopt', a, b)):
        response = client.post(project + '/review', json=invalid)
        assert response.status_code == 409, response.text
    assert not review_worker.calls
    assert all(v['review_decision'] == 'pending' for v in client.get(project).json()['output_variants'])
    assert all(v['review_decision'] == 'pending' for v in client.get(another).json()['output_variants'])
    reject = command(state, 'atomic-reject-001', 'reject', a)
    for _ in range(2):
        response = client.post(project + '/review', json=reject)
        assert response.status_code == 200, response.text
        [result] = response.json()['variants']
        assert result['review_decision'] == 'rejected' and result['review_revision'] == a['review_revision'] + 1
    assert 'review_commands' not in client.get(project).json()
    assert not review_worker.calls
    assert client.post(f"{project}/output-variants/{a['id']}/produce").status_code == 409
    assert client.post(f"{project}/drafts/{a['draft_id']}/export").status_code == 409
    assert client.get(variant_kit(project, a)).status_code == 409
    same_key_different = command(state, 'atomic-reject-001', 'reject', b)
    assert client.post(project + '/review', json=same_key_different).status_code == 409
    # Explicit restore uses the new decision revision, not the stale original row.
    restore = command(state, 'atomic-restore-001', 'adopt', result)
    for _ in range(2):
        response = client.post(project + '/review', json=restore)
        assert response.status_code == 200, response.text
        assert response.json()['variants'][0]['review_decision'] == 'adopted'
    assert len(review_worker.calls) == 1


def test_withdraw_one_completed_platform_and_readopt_without_reusing_its_old_export(client, source, review_worker, monkeypatch):
    project, state = candidates(client, source, review_worker, monkeypatch)
    pid = project.rsplit('/', 1)[1]
    a, b = (rows(state)[name] for name in ('original', 'bilibili'))
    adopt = command(state, 'both-platforms-001', 'adopt', a, b)
    assert client.post(project + '/review', json=adopt).status_code == 200
    assert len(review_worker.calls) == 2
    drain(review_worker)
    state = client.get(project).json()
    a, b = (rows(state)[name] for name in ('original', 'bilibili'))
    assert a['status'] == b['status'] == 'completed'
    a_id, b_id = a['render_job_id'], b['render_job_id']
    old_a = store.directory(pid) / 'output' / 'studio' / f'{a_id}.mp4'
    before = old_a.read_bytes()
    assert client.get(export_video(project, a)).content == before
    old_kit_url = variant_kit(project, a) + '?job_id=' + a_id
    assert client.get(old_kit_url).content[:2] == b'PK'
    assert client.get(variant_kit(project, b)).content[:2] == b'PK'

    withdraw = command(state, 'withdraw-A-001', 'withdraw', a)
    for _ in range(2):
        response = client.post(project + '/review', json=withdraw)
        assert response.status_code == 200, response.text
    assert not review_worker.calls and old_a.read_bytes() == before
    assert client.get(export_video(project, a)).status_code == 409
    assert client.get(old_kit_url).status_code == 409
    assert client.post(f"{project}/drafts/{a['draft_id']}/export").status_code == 409
    with pytest.raises(FileNotFoundError, match='撤回'):
        publishing.export_meta(pid, 'studio-' + a_id)
    assert client.get(export_video(project, b)).status_code == 200

    state = client.get(project).json()
    a_withdrawn = rows(state)['original']
    assert state['generation']['completed_variant_count'] == 1
    assert a_withdrawn['review_decision'] == 'withdrawn'
    assert next(job for job in state['jobs'] if job['job_id'] == a_id)['review_withdrawn'] is True
    assert client.post(project + '/review', json=command(state, 'restore-A-001', 'adopt', a_withdrawn)).status_code == 200
    drain(review_worker)
    state = client.get(project).json()
    revised_a, unaffected_b = (rows(state)[name] for name in ('original', 'bilibili'))
    assert revised_a['render_job_id'] != a_id and unaffected_b['render_job_id'] == b_id
    assert old_a.read_bytes() == before and client.get(export_video(project, a)).status_code == 409
    assert client.get(export_video(project, revised_a)).status_code == 200
    assert client.get(old_kit_url).status_code == 409
    assert client.get(variant_kit(project, revised_a) + '?job_id=' + revised_a['render_job_id']).content[:2] == b'PK'

    # A new recommendation invalidates decisions against an old review run,
    # not the unchanged completed outputs the user had authorized before it.
    changed = client.put(project + '/plan', json={'goal': 'content'})
    assert changed.status_code == 200, changed.text
    drain(review_worker)
    assert client.post(project + '/review', json=command(state, 'old-run-001', 'withdraw', unaffected_b)).status_code == 409
    assert client.get(export_video(project, unaffected_b)).status_code == 200


def test_withdraw_and_reapprove_while_first_preparation_is_queued(client, source, review_worker, monkeypatch):
    project, state = candidates(client, source, review_worker, monkeypatch)
    a = rows(state)['original']
    assert client.post(project + '/review', json=command(state, 'prep-adopt-001', 'adopt', a)).status_code == 200
    assert len(review_worker.calls) == 1
    first = client.get(project).json()
    a_old = rows(first)['original']
    assert client.post(project + '/review', json=command(first, 'prep-withdraw-001', 'withdraw', a_old)).status_code == 200
    second = client.get(project).json()
    assert second['generation']['status'] == 'awaiting_review'
    a_dropped = rows(second)['original']
    assert client.post(project + '/review', json=command(second, 'prep-readopt-001', 'adopt', a_dropped)).status_code == 200
    assert len(review_worker.calls) == 2
    review_worker.one()
    assert len(review_worker.calls) == 1 and not client.get(project).json()['jobs']  # stale callback did nothing
    drain(review_worker)
    final = client.get(project).json()
    assert len(final['jobs']) == 1
    assert rows(final)['original']['status'] == 'completed'
    assert rows(final)['bilibili']['review_decision'] == 'pending'


def test_batch_retry_only_selected_failed_platform(client, source, review_worker, monkeypatch):
    project, state = candidates(client, source, review_worker, monkeypatch)
    a, b = (rows(state)[name] for name in ('original', 'bilibili'))
    real = jobs.render_draft
    calls = []
    def fail_b_once(pid, video, draft, job_id, *args, **kwargs):
        calls.append(draft.id)
        if draft.id == b['draft_id'] and calls.count(draft.id) == 1:
            raise RuntimeError('synthetic encoder failure for one selected platform')
        return real(pid, video, draft, job_id, *args, **kwargs)
    monkeypatch.setattr(jobs, 'render_draft', fail_b_once)
    assert client.post(project + '/review', json=command(state, 'retry-initial-001', 'adopt', a, b)).status_code == 200
    drain(review_worker)
    state = client.get(project).json()
    a, b = (rows(state)[name] for name in ('original', 'bilibili'))
    assert a['status'] == 'completed' and b['status'] == 'failed'
    assert client.post(project + '/review', json=command(state, 'retry-invalid-001', 'retry', a, b)).status_code == 409
    assert not review_worker.calls
    retry = command(state, 'retry-one-001', 'retry', b)
    for _ in range(2):
        response = client.post(project + '/review', json=retry)
        assert response.status_code == 200, response.text
    assert len(review_worker.calls) == 1
    drain(review_worker)
    state = client.get(project).json()
    assert rows(state)['original']['render_job_id'] == a['render_job_id']
    assert rows(state)['bilibili']['render_job_id'] != b['render_job_id']
    assert calls.count(a['draft_id']) == 1 and calls.count(b['draft_id']) == 2



def test_phase_one_review_without_explicit_revision_defaults_to_pending(client, source, review_worker, monkeypatch):
    project, _ = candidates(client, source, review_worker, monkeypatch)
    pid = project.rsplit('/', 1)[1]
    def simulate_previous_version(data):
        for item in data['output_variants']:
            item.pop('review_decision')
            item.pop('review_revision')
    store.change(pid, simulate_previous_version)
    state = client.get(project).json()
    item = rows(state)['original']
    assert item['review_decision'] == 'pending' and item['review_revision'] == 1
    result = client.post(project + '/review', json=command(state, 'prev-build-001', 'reject', item))
    assert result.status_code == 200 and result.json()['variants'][0]['review_revision'] == 2
    assert not review_worker.calls



def test_withdraw_running_encode_does_not_deliver_late_ffmpeg_result(client, source, review_worker, monkeypatch):
    project, state = candidates(client, source, review_worker, monkeypatch)
    a = rows(state)['original']
    real_render = jobs.render_draft
    cancelled = []
    def finish_local_encoding_after_withdrawal(pid, video, draft, job_id, *args, **kwargs):
        current = client.get(project).json()
        approved = rows(current)['original']
        result = client.post(project + '/review', json=command(current, 'running-withdraw-001', 'withdraw', approved))
        assert result.status_code == 200, result.text
        cancelled.append(job_id)
        return real_render(pid, video, draft, job_id, *args, **kwargs)
    monkeypatch.setattr(jobs, 'render_draft', finish_local_encoding_after_withdrawal)
    assert client.post(project + '/review', json=command(state, 'running-adopt-001', 'adopt', a)).status_code == 200
    drain(review_worker)
    [job_id] = cancelled
    current = client.get(project).json()
    assert rows(current)['original']['review_decision'] == 'withdrawn'
    assert current['generation']['status'] == 'awaiting_review'
    assert current['jobs'][0]['status'] == 'cancelled' and current['jobs'][0]['review_withdrawn']
    pid = project.rsplit('/', 1)[1]
    # No process kill and no destructive removal: the locally finished bytes are
    # retained, but no version or historic download becomes eligible again.
    assert (store.directory(pid) / 'output' / 'studio' / f'{job_id}.mp4').stat().st_size > 0
    assert client.get(project + f'/exports/{job_id}/video').status_code == 409
    assert client.get(variant_kit(project, a) + '?job_id=' + job_id).status_code == 409



def test_corrected_subtitles_block_old_delivery_and_explicit_reexport_replaces_platform(client, source, review_worker, monkeypatch):
    project, state = candidates(client, source, review_worker, monkeypatch)
    pid = project.rsplit('/', 1)[1]
    source_srt = store.directory(pid) / 'raw' / 'input.srt'
    source_srt.write_text('1\n00:00:00,500 --> 00:00:02,100\nold caption\n', encoding='utf-8')
    a = rows(state)['original']
    assert client.post(project + '/review', json=command(state, 'sub-adopt-001', 'adopt', a)).status_code == 200
    drain(review_worker)
    state = client.get(project).json()
    a = rows(state)['original']
    old_id = a['render_job_id']
    old_path = store.directory(pid) / 'output' / 'studio' / f'{old_id}.mp4'
    old_data = old_path.read_bytes()
    old_kit = variant_kit(project, a) + '?job_id=' + old_id
    assert client.get(old_kit).status_code == 200

    editor = client.get(project + '/subtitle-revision').json()
    assert editor['cues'][0]['text'] == 'old caption'
    fixed = client.put(project + '/subtitle-revision',
                       json={'revision': editor['revision'], 'changes': {1: 'corrected caption'}})
    assert fixed.status_code == 200, fixed.text
    assert old_id in fixed.json()['outdated_job_ids']
    for url in (export_video(project, a), old_kit):
        response = client.get(url)
        assert response.status_code == 409 and '字幕已改' in response.text
    with pytest.raises(FileNotFoundError, match='字幕已改'):
        publishing.validate_export_delivery(pid, 'studio-' + old_id)

    # Same action as StudioEditor with ?variant=...: the old platform pointer
    # stays frozen until the new file (with its reviewed subtitle stamp) exists.
    response = client.post(f"{project}/drafts/{a['draft_id']}/export",
                           json={'revision': a['draft_revision'], 'variant_id': a['id']})
    assert response.status_code == 200, response.text
    fresh_id = response.json()['job_id']
    assert fresh_id != old_id and rows(client.get(project).json())['original']['render_job_id'] == old_id
    drain(review_worker)
    state = client.get(project).json()
    a_new = rows(state)['original']
    assert a_new['render_job_id'] == fresh_id and a_new['review_revision'] == a['review_revision'] + 1
    assert next(job for job in state['jobs'] if job['job_id'] == fresh_id)['result']['subtitle_stamp']
    assert old_path.read_bytes() == old_data and client.get(old_kit).status_code == 409
    assert client.get(export_video(project, a_new)).status_code == 200
    assert client.get(variant_kit(project, a_new) + '?job_id=' + fresh_id).content[:2] == b'PK'
    assert publishing.validate_export_delivery(pid, 'studio-' + fresh_id)[0]['job_id'] == fresh_id

    assert client.post(project + '/review', json=command(state, 'sub-withdraw-001', 'withdraw', a_new)).status_code == 200
    assert client.get(export_video(project, a_new)).status_code == 409
    assert client.get(old_kit).status_code == 409 and old_path.read_bytes() == old_data
