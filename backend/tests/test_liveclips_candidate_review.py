"""Live Clips review gate through the homepage API, with synthetic media and no provider calls."""
from collections import deque
import subprocess

import pytest

from backend.core import database
from backend.models.project import Project, ProjectStatus
from backend.services.studio import jobs, store
from backend.tests.test_studio import client, root, source  # noqa: F401 - shared fixtures


class WorkerQueue:
    def __init__(self):
        self.calls = deque()

    def submit(self, fn, *args, **kwargs):
        self.calls.append((fn, args, kwargs))

    def one(self):
        fn, args, kwargs = self.calls.popleft()
        fn(*args, **kwargs)


@pytest.fixture
def review_worker(monkeypatch):
    from backend.pipeline import media_precheck
    from backend.services.studio import analysis_preferences, readiness
    monkeypatch.setattr(media_precheck, 'too_short', lambda duration: False)
    monkeypatch.setattr(analysis_preferences, 'load', lambda: analysis_preferences.AnalysisPreferences(analysis_mode='subtitle'))
    monkeypatch.setattr(readiness, 'ensure_analysis_usable', lambda: None)
    monkeypatch.setattr(jobs, '_complete_thought_bounds', lambda _pid, bounds: bounds)
    # Only the provider-dependent stages are doubled. Actual store/executor dispatch,
    # render service / FFmpeg and download endpoints remain in the test.
    monkeypatch.setattr(jobs, '_source_has_burned_subtitles', lambda *_: False)
    monkeypatch.setattr(jobs, '_apply_framing', lambda _p, draft, *_: (draft, None))
    monkeypatch.setattr(jobs, '_apply_packaging', lambda _p, draft, *_: draft)
    monkeypatch.setattr(jobs, '_posts_for', lambda *_: {})
    worker = WorkerQueue()
    monkeypatch.setattr(jobs, 'executor', worker)
    return worker


def upload_review(client, source, review_worker, **overrides):
    form = {'goal': 'content', 'platforms': ['original', 'bilibili'],
            'auto_start': 'false', 'review_before_render': 'true', 'brand_outro_enabled': 'false',
            'source_window_start': '0.5', 'source_window_end': '2.5', **overrides}
    response = client.post('/studio/import', data=form, files={'video': ('synthetic.mp4', source.read_bytes(), 'video/mp4')})
    assert response.status_code == 200, response.text
    project = '/studio/' + response.json()['project_id']
    review_worker.one()
    state = client.get(project).json()
    assert state['generation']['status'] == 'awaiting_confirmation'
    assert not state['output_variants'] and not state['jobs']
    return project, state['plan']['id']


def confirm(client, project, plan_id, review_worker, goals=None):
    req = {'plan_id': plan_id, 'goals': goals or ['content'], 'analysis_mode': 'subtitle'}
    response = client.post(project + '/start', json=req)
    assert response.status_code == 200, response.text
    assert client.post(project + '/start', json=req).status_code == 409  # no second task
    review_worker.one()
    return client.get(project).json()


def test_confirm_candidates_and_render_only_adopted_through_api(client, source, review_worker, monkeypatch):
    calls = []
    def analyze(pid, video):
        calls.append(pid)
        return [{'generated_title': '演示段落', 'start_time_seconds': 0.2,
                 'end_time_seconds': 2.8, 'final_score': 98}]
    monkeypatch.setattr(jobs, 'run_content', analyze)
    monkeypatch.setattr(jobs, '_design_covers', lambda *_: None)
    # Even an old client sending both flags can never bypass explicit confirmation.
    project, plan_id = upload_review(client, source, review_worker, auto_start='true')
    assert not calls and not review_worker.calls
    state = confirm(client, project, plan_id, review_worker)
    pid = project.rsplit('/', 1)[1]
    assert calls == [pid] and not review_worker.calls
    assert state['generation']['status'] == 'awaiting_review'
    assert state['generation']['review_candidate_count'] == 2
    selected = next(v for v in state['output_variants'] if v['strategy_id'] == 'original')
    unselected = next(v for v in state['output_variants'] if v['strategy_id'] == 'bilibili')
    assert all(v['status'] == 'on_demand' and v['produced_by_attempt'] == state['generation']['review_attempt_id']
               for v in state['output_variants'])
    assert all(d['scenes'][0]['start'] == .5 and d['scenes'][0]['end'] == 2.5 for d in state['drafts'])
    assert state['jobs'] == []
    assert client.post(project + '/drafts/' + selected['draft_id'] + '/export').status_code == 409
    assert not review_worker.calls
    with database.SessionLocal() as db:
        row = db.get(Project, pid)
        assert row.status == ProjectStatus.PENDING
        assert not row.processing_config['import_staging']
    # A new process shouldn't mark an untouched user gate failed or resume it.
    monkeypatch.setattr(store, 'INSTANCE', 'new-process-after-review')
    assert client.get(project).json()['generation']['status'] == 'awaiting_review'
    adopt = project + '/output-variants/' + selected['id'] + '/produce'
    for _ in range(2):
        response = client.post(adopt)
        assert response.status_code == 200, response.text
        assert response.json()['status'] == 'preparing'
    assert len(review_worker.calls) == 1
    review_worker.one()  # preparation -> queues exactly one real render
    assert len(review_worker.calls) == 1
    review_worker.one()  # FFmpeg -> job and index settle
    state = client.get(project).json()
    assert state['generation']['status'] == 'completed'
    statuses = {v['id']: v['status'] for v in state['output_variants']}
    assert statuses == {selected['id']: 'completed', unselected['id']: 'on_demand'}
    [job] = state['jobs']
    media = store.directory(pid) / 'output' / 'studio' / f"{job['job_id']}.mp4"
    assert job['status'] == 'completed' and media.stat().st_size > 0
    duration = float(subprocess.check_output(['ffprobe', '-v', 'error', '-show_entries', 'format=duration',
                                             '-of', 'csv=p=0', str(media)], text=True))
    assert duration == pytest.approx(2, abs=.15)
    packet = client.get(project + '/output-variants/' + selected['id'] + '/kit')
    assert packet.status_code == 200 and packet.content[:2] == b'PK'
    assert not review_worker.calls and calls == [pid]


def test_no_eligible_candidates_is_a_user_state_not_failed(client, source, review_worker, monkeypatch):
    def empty(*_):
        raise jobs.NoContentCandidates('没有合格片段')
    monkeypatch.setattr(jobs, 'run_content', empty)
    project, plan_id = upload_review(client, source, review_worker)
    state = confirm(client, project, plan_id, review_worker)
    assert state['generation']['status'] == 'no_candidates'
    assert state['generation']['review_candidate_count'] == 0
    assert state['analysis']['status'] == 'completed'
    assert not state['output_variants'] and not state['jobs'] and not review_worker.calls
    with database.SessionLocal() as db:
        row = db.get(Project, project.rsplit('/', 1)[1])
        assert row.status == ProjectStatus.PENDING


def test_adjust_plan_keeps_review_platforms_and_window(client, source, review_worker):
    project, old_plan = upload_review(client, source, review_worker)
    resp = client.put(project + '/plan', json={'goal': 'highlight', 'auto_start': True})
    assert resp.status_code == 200, resp.text
    review_worker.one()
    result = client.get(project).json()
    assert result['plan']['id'] != old_plan
    assert result['generation']['review_before_render'] is True
    assert result['generation']['auto_start'] is False
    assert result['generation']['status'] == 'awaiting_confirmation'
    assert result['generation']['requested_platforms'] == ['original', 'bilibili']
    assert result['plan']['overrides']['source_window'] == {'start': .5, 'end': 2.5}


def test_long_candidate_growth_does_not_leave_user_selected_range():
    draft = {'id': 'd', 'title': 'T', 'scenes': [{'start': 1790.0, 'end': 1800.0}]}
    rows = jobs._long_drafts_in_window([draft], 3600, 180, {'overrides': {'source_window': {'start': 1400, 'end': 1800}}})
    long = next(d for d in rows if d.get(jobs.LONG_ONLY_KEY))
    assert long['scenes'][0]['start'] == 1620.0
    assert long['scenes'][0]['end'] == 1800.0



def test_retry_after_restart_renders_only_the_previously_selected_variant(client, source, review_worker, monkeypatch):
    monkeypatch.setattr(jobs, 'run_content', lambda *_: [{'generated_title': '演示候选', 'start_time_seconds': 0, 'end_time_seconds': 2}])
    monkeypatch.setattr(jobs, '_design_covers', lambda *_: None)
    project, plan_id = upload_review(client, source, review_worker)
    state = confirm(client, project, plan_id, review_worker)
    chosen = next(v['id'] for v in state['output_variants'] if v['strategy_id'] == 'original')
    assert client.post(project + '/output-variants/' + chosen + '/produce').status_code == 200
    assert len(review_worker.calls) == 1
    # A dead process lost the worker queue. Reopening must keep unselected clips
    # pending without replaying any stale job (no analysis or render is automatic).
    review_worker.calls.clear()
    monkeypatch.setattr(store, 'INSTANCE', 'new-process-after-selection')
    state = client.get(project).json()
    by_id = {v['id']: v for v in state['output_variants']}
    assert state['generation']['status'] == 'failed'
    assert by_id[chosen]['status'] == 'failed' and by_id[chosen]['needs_prepare']
    assert [v['status'] for v in by_id.values() if v['id'] != chosen] == ['on_demand']
    assert not review_worker.calls and not state['jobs']
    parent = next(a['attempt_id'] for a in state['attempts'] if a['state'] == 'failed')
    request = {'scope': 'variant', 'variant_id': chosen, 'idempotency_key': 'retry-review-001', 'parent_attempt_id': parent}
    for _ in range(2):
        response = client.post(project + '/retry', json=request)
        assert response.status_code == 200, response.text
        assert response.json()['variant']['status'] == 'preparing'
    assert len(review_worker.calls) == 1
    review_worker.one()
    review_worker.one()
    state = client.get(project).json()
    assert state['generation']['status'] == 'completed'
    assert sorted(v['status'] for v in state['output_variants']) == ['completed', 'on_demand']
    assert len(state['jobs']) == 1 and not review_worker.calls



def test_review_window_restricts_auxiliary_caption_frame_payload(monkeypatch, tmp_path):
    from pathlib import Path
    from backend.services import publish_export
    from backend.services.studio import vision_settings
    monkeypatch.setattr(jobs.intelligence, 'source_frame_analysis_allowed', lambda: True)
    monkeypatch.setattr(publish_export, '_probe', lambda _video: {'duration': 1000})
    monkeypatch.setattr(vision_settings, 'effective', lambda: {})
    timestamps = []
    def fake_frame(command, **kwargs):
        timestamps.append(float(command[command.index('-ss') + 1]))
        Path(command[-1]).write_bytes(b'synthetic frame stub')
    monkeypatch.setattr(subprocess, 'run', fake_frame)
    monkeypatch.setattr(jobs.intelligence, 'vision_call', lambda parts, _settings: {'language': 'ja'} if len(parts) == 4 else {})
    assert jobs._burned_caption_language(tmp_path / 'synthetic.mp4', True, source_window=(100, 200)) == 'ja'
    assert timestamps == [130.0, 150.0, 170.0]
