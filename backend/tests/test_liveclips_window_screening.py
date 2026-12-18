"""The import screen and both visual passes must inspect only the selected interval."""
from pathlib import Path
from types import SimpleNamespace

import pytest

from backend.services import subtitle_prefetch
from backend.services.studio import analysis_preferences, intelligence, jobs, planning, store, vision_settings
from backend.services.studio.models import ImportOptions, Preferences
from backend.utils import download_recovery, ffmpeg_utils


def test_url_download_does_not_start_full_prefetch_before_plan(tmp_path, monkeypatch):
    monkeypatch.setenv(subtitle_prefetch.FLAG_ENV, '1')
    monkeypatch.setattr(store, 'directory', lambda _: tmp_path)
    monkeypatch.setattr(store, 'read', lambda _: {})
    monkeypatch.setattr(ffmpeg_utils, 'get_ffmpeg_path', lambda: 'ffmpeg')
    monkeypatch.setattr(ffmpeg_utils, 'ytdlp_js_runtimes', lambda: {})
    prefetch = []
    monkeypatch.setattr(subtitle_prefetch, '_prefetch_worker', lambda *a: prefetch.append(a))

    def stop(*_):
        raise OSError('end of offline test')

    monkeypatch.setattr(download_recovery, 'download_with_recovery', stop)
    opts = ImportOptions(source_window={'start': 50, 'end': 90})
    with pytest.raises(OSError, match='end of offline test'):
        jobs.download('p', 'offline', None, opts)
    assert not prefetch


@pytest.fixture
def screen(monkeypatch, tmp_path):
    video = tmp_path / 'input.mp4'
    video.write_bytes(b'offline')
    video.with_suffix('.srt').write_text(
        '1\n00:00:01,000 --> 00:00:09,000\nearly\n\n'
        '2\n00:02:28,000 --> 00:02:32,000\ncrossing\n\n'
        '3\n00:02:36,000 --> 00:02:40,000\ninside\n', encoding='utf-8')
    monkeypatch.setattr(analysis_preferences, 'load', lambda: analysis_preferences.AnalysisPreferences())
    monkeypatch.setattr(intelligence, 'ready', lambda: True)
    monkeypatch.setattr(intelligence, '_probe', lambda _: {'duration': 210.0})
    monkeypatch.setattr(vision_settings, 'effective', lambda: {})
    samples = []

    def sample(_, times, *a, **k):
        samples.append(times)
        return []

    monkeypatch.setattr(intelligence, 'sample', sample)
    monkeypatch.setattr(intelligence, 'vision_call', lambda *a, **k: {
        'goal': 'highlight', 'content_type': 'sport', 'reason': 'test', 'confidence': 0.8,
    })
    return video, samples


def test_screening_handles_nonzero_start_and_clips_end_to_source(screen):
    video, samples = screen
    options = ImportOptions(source_window={'start': 150, 'end': 420})
    plan = planning.recommend(video, options)
    assert plan['source_duration'] == 60
    assert plan['overrides']['source_window'] == {'start': 150, 'end': 210}
    assert len(samples) == 1 and len(samples[0]) == 4
    assert samples[0][0] == 150 and max(samples[0]) < 210
    assert options.source_window.end == 420  # no mutation of the import request


def test_out_of_bounds_window_fails_before_sampling(screen):
    from backend.pipeline.failures import PipelineFailure
    video, samples = screen
    with pytest.raises(PipelineFailure) as caught:
        planning.recommend(video, ImportOptions(source_window={'start': 220, 'end': 270}))
    assert caught.value.code == 'source_too_short'
    assert samples == []


def test_local_cues_use_absolute_window_not_first_duration_seconds(screen, monkeypatch):
    video, samples = screen
    monkeypatch.setattr(analysis_preferences, 'load', lambda: analysis_preferences.AnalysisPreferences(
        analysis_mode='subtitle'))
    plan = planning.recommend(video, ImportOptions(source_window={'start': 150, 'end': 180}))
    assert plan['local_evidence'] == {'subtitle_status': 'available', 'valid_cues': 2, 'covered_seconds': 6.0}
    assert samples == []


def test_visual_scan_refine_and_draft_padding_remain_inside_absolute_window(screen, monkeypatch):
    video, samples = screen
    prefs = Preferences(goal='highlight')
    window = {'start': 150, 'end': 180}

    def pick(stage, *_):
        return {'events': [{'id': stage, 'start': 150, 'end': 155}]}

    monkeypatch.setattr(intelligence, 'vision_call_at', pick)
    events, _ = intelligence.analyze(video, prefs, source_window=window)
    assert len(samples) == 2
    assert all(150 <= t < 180 for batch in samples for t in batch)
    assert samples[0][0] == samples[1][0] == 150
    events.append(events[0].model_copy(update={'start': 175, 'end': 180}))
    drafts = intelligence.make_drafts(events, prefs, source_duration=210, source_window=window)
    assert drafts[0]['scenes'][0]['start'] == 150
    assert drafts[1]['scenes'][0]['end'] == 180


def test_tail_seek_retry_never_moves_before_selected_start(monkeypatch, tmp_path):
    seeks = []
    monkeypatch.setattr(intelligence, '_sampling_bounds', lambda _: (9.5, 1.0))
    monkeypatch.setattr(intelligence, 'get_ffmpeg_path', lambda: 'ffmpeg')

    def extract(command, **kwargs):
        seeks.append(float(command[command.index('-ss') + 1]))
        if len(seeks) == 1:
            raise OSError('tail seek failed')
        Path(command[-1]).write_bytes(b'fake jpg')
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(intelligence.subprocess, 'run', extract)
    intelligence.sample(tmp_path / 'v', [9.5], tmp_path, bounds=(9.0, 10))
    assert seeks == [9.5, 9.0]
    with pytest.raises(intelligence.FrameExtractError):
        intelligence.sample(tmp_path / 'v', [9.6], tmp_path, bounds=(9.6, 12))
    assert seeks == [9.5, 9.0]
