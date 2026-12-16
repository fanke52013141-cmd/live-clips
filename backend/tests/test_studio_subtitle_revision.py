"""Offline coverage for project subtitle revisions and their rendered output."""

import json
import subprocess
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.services.studio import store
from backend.utils.ffmpeg_utils import get_ffmpeg_path


ORIGINAL = (
    '1\n00:00:00,500 --> 00:00:01,500\nOLD\n\n'
    '2\n00:00:02,000 --> 00:00:03,000\nSECOND WORD\n\n'
    '3\n00:00:03,250 --> 00:00:04,000\nOUTSIDE\n'
)


@pytest.fixture
def project(tmp_path, monkeypatch):
    monkeypatch.setenv('AUTOCLIP_DATA_DIR', str(tmp_path))
    root = store.directory('p')
    raw = root / 'raw'
    raw.mkdir(parents=True)
    srt = raw / 'input.srt'
    srt.write_text(ORIGINAL, encoding='utf-8')
    (root / 'metadata').mkdir()
    return root, srt


@pytest.fixture
def source_video(project):
    root, _ = project
    source = root / 'raw' / 'input.mp4'
    subprocess.run([
        get_ffmpeg_path(), '-v', 'error', '-f', 'lavfi', '-i', 'color=darkgreen:size=320x180:rate=30:duration=4',
        '-c:v', 'libx264', '-pix_fmt', 'yuv420p', '-threads', '1', '-y', str(source),
    ], check=True, timeout=30)
    return source


def _frame(path, at='1'):
    return subprocess.run([get_ffmpeg_path(), '-v', 'error', '-ss', at, '-i', str(path),
                           '-frames:v', '1', '-f', 'rawvideo', '-pix_fmt', 'rgb24', '-threads', '1', '-'],
                          check=True, capture_output=True, timeout=30).stdout


@pytest.fixture
def api_client(project, monkeypatch):
    from backend.api.v1 import projects, studio
    monkeypatch.setattr(studio, 'project_or_404', lambda *_: None)
    app = FastAPI()
    app.include_router(studio.router, prefix='/studio')
    app.include_router(projects.router, prefix='/projects')
    return TestClient(app)


def test_confirmed_text_preview_srt_and_restore_are_consistent(api_client, project):
    _, original = project
    url = '/studio/p/subtitle-revision'
    first = api_client.get(url).json()
    assert [row['text'] for row in first['cues']] == ['OLD', 'SECOND WORD', 'OUTSIDE']
    edit = {'revision': first['revision'], 'changes': {'1': 'CONFIRMED'}}
    saved = api_client.put(url, json=edit)
    assert saved.status_code == 200, saved.text
    confirmed = saved.json()
    assert confirmed['cues'][0] == {'id': 1, 'start': .5, 'end': 1.5, 'text': 'CONFIRMED'}
    assert api_client.get(url).json() == confirmed
    assert api_client.put(url, json=edit).json() == confirmed  # safe duplicate confirmation
    conflicting = api_client.put(url, json={**edit, 'changes': {'1': 'UNSAVED'}})
    assert conflicting.status_code == 409
    assert api_client.get('/studio/p/subtitles').json()['cues'][0]['text'] == 'CONFIRMED'
    srt = api_client.get(url + '/srt')
    assert '00:00:00,500 --> 00:00:01,500\nCONFIRMED' in srt.text
    assert original.read_text(encoding='utf-8') == ORIGINAL
    restored = api_client.post(url + '/restore', json={'revision': confirmed['revision']})
    assert restored.status_code == 200
    assert restored.json()['cues'] == first['cues']
    assert api_client.get(url + '/srt').text == ORIGINAL
    assert api_client.get(url + '/srt', params={'revision': confirmed['revision']}).status_code == 409


def test_source_change_does_not_reapply_edits_by_row_number(project):
    from backend.services.studio import subtitle_revision
    _, source = project
    first = subtitle_revision.editor('p')
    revised = subtitle_revision.confirm('p', first['revision'], {1: 'REVISED'})
    source.write_text(ORIGINAL.replace('00:00:00,500', '00:00:00,300'), encoding='utf-8')
    track = subtitle_revision.editor('p')
    assert track['source_changed'] and track['cues'][0]['text'] == 'OLD'
    with pytest.raises(store.ConflictError):
        subtitle_revision.confirm('p', revised['revision'], {1: 'BROWSER B'})


def test_saved_clip_srt_follows_scene_order_without_changing_source_clock(api_client, project):
    root, _ = project
    (root / 'metadata' / 'studio.json').write_text(json.dumps({'drafts': [{
        'id': 'cut', 'scenes': [{'id': 'late', 'start': 2.5, 'end': 3.5},
                               {'id': 'early', 'start': .75, 'end': 1.25}],
    }]}), encoding='utf-8')
    url = '/studio/p/subtitle-revision'
    track = api_client.get(url).json()
    assert api_client.put(url, json={'revision': track['revision'], 'changes': {'1': 'CONFIRMED'}}).status_code == 200
    assert api_client.get(url + '/srt', params={'draft_id': 'cut'}).text == (
        '1\n00:00:00,000 --> 00:00:00,500\nSECOND WORD\n\n'
        '2\n00:00:00,750 --> 00:00:01,000\nOUTSIDE\n\n'
        '3\n00:00:01,000 --> 00:00:01,500\nCONFIRMED\n'
    )


def test_only_overlapping_burned_outputs_are_outdated(project):
    from backend.services.studio import subtitle_revision
    root, _ = project
    def job(job_id, start, end, enabled=True):
        return {
            'job_id': job_id, 'status': 'completed',
            'snapshot': {'subtitles': enabled, 'scenes': [{'start': start, 'end': end}]},
        }
    (root / 'metadata' / 'studio.json').write_text(json.dumps({
        'jobs': [job('changed', 0, 1), job('outside', 1.5, 3), job('off', 0, 1, False)],
    }), encoding='utf-8')
    first = subtitle_revision.editor('p')
    updated = subtitle_revision.confirm('p', first['revision'], {1: 'NEW'})
    assert updated['outdated_job_ids'] == ['changed']
    assert subtitle_revision.editor('p') == updated
    assert not subtitle_revision.confirm('p', updated['revision'], {}, restore=True)['outdated_job_ids']


def test_ffmpeg_burn_and_legacy_cache_use_confirmed_revision(project, source_video, api_client, monkeypatch):
    from backend.services import publish_export
    from backend.services.studio import subtitle_revision
    root, _ = project
    assert source_video.is_file()
    (root / 'metadata' / 'clips_metadata.json').write_text(json.dumps([
        {'id': 1, 'title': 'test', 'start_time': '00:00:00,000', 'end_time': '00:00:04,000'},
    ]), encoding='utf-8')
    req = publish_export.ExportRequest('p', '1', title_card=False, layout='none')
    before = publish_export.export_clip(req)
    first = subtitle_revision.editor('p')
    confirmed = subtitle_revision.confirm('p', first['revision'], {1: 'CONFIRMED ENGLISH CAPTION'})
    after = publish_export.export_clip(req)
    assert after['path'] != before['path']
    assert Path(before['path']).is_file()
    assert _frame(after['path']) != _frame(before['path'])
    again = publish_export.export_clip(req)
    assert again['cached']
    unsubtitled = publish_export.export_clip(publish_export.ExportRequest(
        'p', '1', subtitles=False, title_card=False, layout='none'))
    outputs = {'before': before, 'after': after, 'cached': again, 'no-captions': unsubtitled}
    monkeypatch.setattr(publish_export, 'get_export_job', lambda job_id: {
        'project_id': 'p', 'clip_id': '1', 'status': 'completed', 'result': outputs[job_id],
    })
    def download(job_id):
        return api_client.get(f'/projects/p/exports/{job_id}/download')

    assert download('before').status_code == 409
    assert download('after').status_code == download('cached').status_code == download('no-captions').status_code == 200
    assert subtitle_revision.confirm('p', confirmed['revision'], {}, restore=True)
    assert publish_export.export_clip(req)['path'] == before['path']
    assert download('after').status_code == download('cached').status_code == 409
    assert download('before').status_code == 200


def test_cached_studio_download_rechecks_current_caption_stamp(api_client, project, monkeypatch):
    from backend.services import publish_export
    from backend.services.studio import subtitle_revision
    root, _ = project
    job_id = 'a' * 32
    file = root / 'output' / 'studio' / f'{job_id}.mp4'
    file.parent.mkdir(parents=True)
    file.write_bytes(b'fixture video')
    (root / 'metadata' / 'studio.json').write_text(json.dumps({'jobs': [{
        'job_id': job_id, 'status': 'completed',
        'snapshot': {'subtitles': True, 'scenes': [{'start': 0, 'end': 2}]},
    }]}), encoding='utf-8')
    monkeypatch.setattr(publish_export, 'get_export_job', lambda _: {
        'project_id': 'p', 'clip_id': 'studio-' + job_id, 'status': 'completed', 'result': {'path': str(file)},
    })
    url = '/projects/p/exports/export-job/download'
    assert api_client.get(url).status_code == 200
    first = subtitle_revision.editor('p')
    revised = subtitle_revision.confirm('p', first['revision'], {1: 'NEW'})
    assert api_client.get(url).status_code == 409
    assert file.is_file()
    subtitle_revision.confirm('p', revised['revision'], {}, restore=True)
    assert api_client.get(url).status_code == 200


@pytest.mark.parametrize('template', [None, 'interview_zh'])
def test_studio_real_render_burns_revised_text_and_keeps_outside_track(
        project, source_video, monkeypatch, template):
    from backend.services.studio import packaging_render, render, subtitle_revision
    from backend.services.studio.models import Draft
    root, original = project
    snapshots = []
    if template:
        raw_ass = packaging_render.scene_ass
        def collect(*args, **kwargs):
            ass = raw_ass(*args, **kwargs)
            snapshots.append(ass)
            return ass
        monkeypatch.setattr(packaging_render, 'scene_ass', collect)
    else:
        raw_slice = render.slice_srt
        def collect(*args, **kwargs):
            srt = raw_slice(*args, **kwargs)
            snapshots.append(srt)
            return srt
        monkeypatch.setattr(render, 'slice_srt', collect)
    draft = Draft(id='cut', title='cut', original_audio=False, language='source',
                  scenes=[{'id': 'one', 'start': 0, 'end': 2}], aspect='portrait' if template else 'original',
                  layout='window' if template else 'fit',
                  packaging=None if not template else {
                      'template': template, 'audience_language': 'zh',
                      'cues': [{'start': .5, 'end': 1.5, 'text': 'OLD'}],
                  })
    before = render.render_draft('p', source_video, draft, 'old', lambda _: None)
    first = subtitle_revision.editor('p')
    confirmed = subtitle_revision.confirm('p', first['revision'], {1: 'CONFIRMED'})

    def forbidden(*_, **__):
        pytest.fail('Confirmed subtitle text must never be sent for automatic translation')

    monkeypatch.setattr(render, 'text_json', forbidden)
    result = render.render_draft('p', source_video, draft.model_copy(update={'language': 'en'}), 'new', lambda _: None)
    assert result['subtitle_stamp'] == subtitle_revision.load('p').stamp([(0, 2)])
    assert before['duration'] == result['duration'] and result['duration'] > 1.9
    assert 'OLD' in snapshots[0] and 'CONFIRMED' in snapshots[1] and 'OLD' not in snapshots[1]
    assert 'OUTSIDE' not in snapshots[1]
    assert 'CONFIRMED' in subtitle_revision.srt('p', revision=confirmed['revision'])
    assert original.read_text(encoding='utf-8') == ORIGINAL
    base = root / 'output' / 'studio'
    assert _frame(base / 'old.mp4') != _frame(base / 'new.mp4')
