"""Offline regressions for selective ASR, subtitle provenance and input-bound retries."""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path

import pytest

from backend.services import simple_pipeline_adapter as pipeline, subtitle_prefetch
from backend.services.studio import jobs, pipeline_resume as pr, store
from backend.utils import download_recovery, ffmpeg_utils


@pytest.fixture
def project(tmp_path, monkeypatch):
    root = tmp_path / 'project'
    video = root / 'raw' / 'input.mp4'
    video.parent.mkdir(parents=True)
    video.write_bytes(b'fixture')
    meta = root / 'metadata'
    meta.mkdir()
    monkeypatch.setattr(pr, 'current_model_stamp', lambda files=None: {
        'provider': 'fixture', 'model': 'fixture', 'prompt_hash': 'fixture',
    })
    monkeypatch.setattr('backend.core.path_utils.get_project_directory', lambda _: root)
    monkeypatch.setattr(store, 'read', lambda _: {})
    return video, video.with_suffix('.srt'), meta


def _cues(label='A'):
    return f'1\n00:00:02,000 --> 00:00:04,000\n{label}\n\n2\n00:01:03,000 --> 00:01:05,000\nB\n'


def test_manual_subtitle_summary_and_failed_probe_never_start_speculative_asr(project, monkeypatch):
    video, _, _ = project
    monkeypatch.setattr(ffmpeg_utils, 'get_ffmpeg_path', lambda: 'ffmpeg')
    monkeypatch.setattr(ffmpeg_utils, 'ytdlp_js_runtimes', lambda: {})
    monkeypatch.setattr(download_recovery, 'extract_info_with_recovery', lambda *_: {
        'language': 'zh', 'subtitles': {'zh-Hans': [{'ext': 'srt'}]},
    })
    downloads = []
    monkeypatch.setattr(download_recovery, 'download_with_recovery', lambda *args: downloads.append(args))
    assert jobs.inspect_url('offline')['has_manual_subtitle']
    subtitle_prefetch._prefetch_worker('p', video.parent, 'offline', None)
    assert not downloads
    assert subtitle_prefetch.read_status(video.parent)['reason'] == 'platform_subtitle_available'

    def fail_probe(*_):
        raise OSError('unavailable')

    monkeypatch.setattr(jobs, 'inspect_url', fail_probe)
    subtitle_prefetch._prefetch_worker('p', video.parent, 'offline', None)
    assert not downloads
    assert subtitle_prefetch.read_status(video.parent)['status'] == 'skipped'


def test_prefetch_respects_import_before_plan_and_persisted_window(project, monkeypatch):
    video, _, _ = project
    monkeypatch.setenv(subtitle_prefetch.FLAG_ENV, '1')
    monkeypatch.setattr(subtitle_prefetch, '_prefetch_worker', lambda *_: None)
    window = {'start': 0, 'end': 30}
    assert subtitle_prefetch.maybe_start('p', video.parent, 'offline', None, source_window=window) is None
    monkeypatch.setattr(store, 'read', lambda _: {'plan': {'overrides': {'source_window': window}}})
    assert subtitle_prefetch.maybe_start('p', video.parent, 'offline', None) is None


def test_srt_edit_even_same_size_and_mtime_invalidates_steps_only_on_run(project):
    video, srt, meta = project
    srt.write_text(_cues(), encoding='utf-8')
    pr.write_stamp(meta, video=video, extra={'srt_origin': 'attached'})
    titles = meta / 'step4_titles.json'
    titles.write_text('[{"title":"old"}]', encoding='utf-8')
    chunks = meta / 'step1_srt_chunks'
    chunks.mkdir()
    (chunks / 'chunk_1.json').write_text('[{"text":"old"}]', encoding='utf-8')
    info = srt.stat()
    srt.write_text(_cues('C'), encoding='utf-8')
    os.utime(srt, ns=(info.st_atime_ns, info.st_mtime_ns))
    args = dict(video=video, srt=srt, metadata_dir=meta, clips_only=True)
    assert pr.decide_resume(**args)['resumed_from'] == 'subtitle'
    assert titles.is_file()
    assert pr.decide_resume(**args, invalidate=True)['start_step'] == 'step1'
    assert not titles.exists()
    assert srt.read_text(encoding='utf-8') == _cues('C')
    from backend.pipeline.quality import load_srt_chunks
    assert load_srt_chunks(meta) == []


@pytest.fixture
def adapter(monkeypatch):
    adapter = pipeline.SimplePipelineAdapter('p', 't')
    monkeypatch.setattr(adapter, '_prompt_files', lambda _: {})
    monkeypatch.setattr(adapter, '_preflight_llm', lambda: None)
    monkeypatch.setattr(pipeline, 'clear_progress', lambda *_: None)
    monkeypatch.setattr(pipeline, 'emit_progress', lambda *a, **k: None)
    monkeypatch.setattr('backend.core.project_cancellation.checkpoint', lambda *_: None)
    monkeypatch.setattr('backend.services.data_sync_service.DataSyncService.sync_project_from_filesystem',
                        lambda *_: {'success': True})

    def select(srt, meta, *_):
        from backend.utils.text_processor import TextProcessor
        cues = TextProcessor.parse_srt(Path(srt))
        clips = [{'title': item['text']} for item in cues]
        (meta / 'step4_titles.json').write_text(json.dumps(clips), encoding='utf-8')
        return clips

    monkeypatch.setattr(adapter, '_find_clips_in_one_pass', select)
    return adapter


@pytest.mark.parametrize('origin', ['attached', 'platform'])
def test_fresh_keeps_manual_captions_and_new_window_never_replays_old_titles(
        project, monkeypatch, adapter, origin):
    video, srt, meta = project
    srt.write_text(_cues(), encoding='utf-8')
    pr.record_srt_origin(meta, origin, video=video)
    window = {'start': 0, 'end': 30}
    monkeypatch.setattr(store, 'read', lambda _: {'plan': {'overrides': {'source_window': window}}})

    async def no_asr(*a, **k):
        pytest.fail('attached and platform SRT must not trigger ASR')

    monkeypatch.setattr(adapter, '_generate_subtitle_automatically', no_asr)

    def run(fresh=False):
        result = asyncio.run(adapter.process_project_sync(str(video), str(srt), clips_only=True, fresh=fresh))
        assert result['status'] == 'succeeded', result
        return result['result']['titled_clips']

    assert run() == [{'title': 'A'}]
    window.update(start=60, end=90)
    assert run() == [{'title': 'B'}]
    assert run(fresh=True) == [{'title': 'B'}]
    assert srt.read_text(encoding='utf-8') == _cues()


def test_windowed_asr_reuses_matching_cache_but_not_other_ranges(project, monkeypatch, adapter):
    video, _, _ = project
    window = {'start': 0, 'end': 30}
    monkeypatch.setattr(store, 'read', lambda _: {'plan': {'overrides': {'source_window': window}}})
    cuts = []

    def cut(_, start, end, output):
        cuts.append((start, end))
        output.write_bytes(b'wav')
        return output

    def transcribe(_, output_path, **kwargs):
        output_path.write_text(f'1\n00:00:01,000 --> 00:00:03,000\ncut-{len(cuts)}\n', encoding='utf-8')
        return output_path

    monkeypatch.setattr(pipeline, '_cut_audio_window', cut)
    monkeypatch.setattr('backend.utils.speech_recognizer.generate_subtitle_for_video', transcribe)
    monkeypatch.setattr(pipeline.TranscriptionProgress, 'finish_studio', lambda _: None)
    monkeypatch.setattr('backend.services.simple_progress.emit_progress', lambda *a, **k: None)

    def run():
        result = asyncio.run(adapter.process_project_sync(str(video), None, clips_only=True))
        assert result['status'] == 'succeeded', result
        return result['result']['titled_clips']

    assert run() == run() == [{'title': 'cut-1'}]
    window.update(start=60, end=90)
    assert run() == [{'title': 'cut-2'}]
    assert cuts == [(0, 30), (60, 90)]
