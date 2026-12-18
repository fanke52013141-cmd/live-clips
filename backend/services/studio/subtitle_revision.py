"""Project-local, text-only subtitle corrections on the original source clock."""
from __future__ import annotations

import hashlib
import json
import math
import re
from dataclasses import dataclass

from backend.pipeline.quality import load_srt_chunks, to_seconds, to_srt_time
from backend.services.studio import audio, store

FILENAME = 'subtitle_revision.json'
MAX_TEXT = 600
MAX_PATCH_BYTES = 2 * 1024 * 1024
CONFLICT = '字幕已更新，请重新加载后再保存'
BUSY = '项目正在处理，请完成后再保存字幕'
NO_CUES = '当前项目没有可编辑的字幕'
OUTDATED = '字幕已改，请重新导出'


def _hash(value) -> str:
    encoded = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
    return hashlib.sha256(encoded).hexdigest()


def _source_cues(project_id):
    from backend.services.publish_export import find_source_srt
    from backend.utils.text_processor import TextProcessor

    source = find_source_srt(project_id)
    rows = TextProcessor.parse_srt(source) if source else []
    if not rows:
        rows = load_srt_chunks(store.directory(project_id) / 'metadata')
    cues = []
    for row in rows:
        try:
            start, end = to_seconds(row['start_time']), to_seconds(row['end_time'])
            text = str(row.get('text') or '').strip()
        except (KeyError, TypeError, ValueError, AttributeError):
            continue
        if math.isfinite(start) and math.isfinite(end) and 0 <= start < end and text:
            cues.append({'id': len(cues) + 1, 'start': start, 'end': end, 'text': text})
    return cues


def _path(project_id):
    return store.directory(project_id) / 'metadata' / FILENAME


def _load_record(project_id):
    try:
        raw = _path(project_id).read_text(encoding='utf-8')
    except FileNotFoundError:
        return {}
    try:
        record = json.loads(raw)
        edits = record['changes']
        if (record['schema'] != 1 or not isinstance(record['source'], str) or not isinstance(edits, dict)
                or any(not key.isascii() or not key.isdigit() or not isinstance(text, str) for key, text in edits.items())):
            raise ValueError
        return record
    except (TypeError, ValueError, KeyError, AttributeError):
        # Never silently render or overwrite the original when a confirmed revision is unreadable.
        raise store.ConflictError('已保存的字幕修订无法读取，原字幕未改动') from None


@dataclass(frozen=True)
class Track:
    source: str
    original: list[dict]
    changes: dict[int, str]
    source_changed: bool

    @property
    def revision(self) -> str:
        # The source prefix also fences off idempotent replays after a source change.
        return f'{self.source}.{_hash(self.changes)}'

    @property
    def cues(self) -> list[dict]:
        return [{**cue, 'text': self.changes.get(cue['id'], cue['text'])} for cue in self.original]

    @property
    def entries(self) -> list[dict]:
        return [{'start_time': to_srt_time(cue['start']), 'end_time': to_srt_time(cue['end']),
                 'text': cue['text'], 'index': cue['id']} for cue in self.cues]

    def stamp(self, windows) -> str | None:
        if not self.changes:
            return None
        selected = [
            [cue['start'], cue['end'], cue['text'], self.changes[cue['id']]]
            for cue in self.original
            if cue['id'] in self.changes and any(cue['start'] < end and cue['end'] > start for start, end in windows)
        ]
        return _hash(selected) if selected else None


def _build_track(project_id, record) -> Track:
    original = _source_cues(project_id)
    source = _hash(original)
    source_changed = bool(record.get('changes') and record.get('source') != source)
    if source_changed or not record:
        changes = {}
    else:
        changes = {int(key): text for key, text in record['changes'].items()}
        if any(key < 1 or key > len(original) for key in changes):
            raise store.ConflictError('已保存的字幕修订无法读取，原字幕未改动')
    return Track(source, original, changes, source_changed)


def load(project_id) -> Track:
    return _build_track(project_id, _load_record(project_id))


def active(project_id) -> Track | None:
    record = _load_record(project_id)
    return _build_track(project_id, record) if record.get('changes') else None


def burns_captions(draft: dict) -> bool:
    pack = draft.get('packaging')
    return pack.get('captions_enabled', True) if isinstance(pack, dict) else bool(draft.get('subtitles'))


def _job_outdated(track, job):
    if job.get('status') != 'completed':
        return False
    prior = (job.get('result') or {}).get('subtitle_stamp')
    snapshot = job.get('snapshot') or {}
    if not track or not track.changes or not burns_captions(snapshot):
        return prior is not None
    windows = [(s['start'], s['end']) for s in snapshot.get('scenes', [])]
    return track.stamp(windows) != prior


def is_job_outdated(project_id, job):
    """Compare a completed snapshot without deleting history or changing job state."""
    if not _needs_delivery_check(job):
        return False
    return _job_outdated(active(project_id), job)


def _needs_delivery_check(job):
    return job.get('status') == 'completed' and (
        (job.get('result') or {}).get('subtitle_stamp') is not None
        or burns_captions(job.get('snapshot') or {})
    )


def outdated_ids(project_id, data):
    """One track read for a workspace, with recovery outside the failing caption layer."""
    jobs = [job for job in data.get('jobs', []) if _needs_delivery_check(job)]
    if not jobs:
        return set()
    try:
        track = active(project_id)
    except store.ConflictError:
        return {job['job_id'] for job in jobs}
    return {job['job_id'] for job in jobs if _job_outdated(track, job)}


def is_clip_export_outdated(project_id, result):
    """Generic export jobs store the exact cut they burned; old no-caption jobs need no check."""
    window = result.get('subtitle_range')
    if not window:
        return False
    track = active(project_id)
    stamp = track.stamp([window]) if track else None
    return stamp != result.get('subtitle_stamp')


def _outdated_jobs(track, data):
    return [job['job_id'] for job in data.get('jobs', []) if _job_outdated(track, job)]


def _editor(track, data):
    return {
        'revision': track.revision, 'cues': track.cues, 'edited': bool(track.changes),
        'source_changed': track.source_changed, 'outdated_job_ids': _outdated_jobs(track, data),
    }


def editor(project_id):
    track = load(project_id)
    return _editor(track, store.read(project_id))


def _text(value):
    text = ' '.join(value.splitlines()).strip()
    if not text or len(text) > MAX_TEXT or re.search(r'[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]', value):
        raise ValueError('字幕每句需保留 1–600 个字符')
    return text


def confirm(project_id, revision, changes, *, restore=False):
    """Update only cue text. Save no script/analysis/output changes alongside it."""
    with store.lock:
        track = load(project_id)
        data = store.read(project_id)
        if not track.original:
            raise FileNotFoundError(NO_CUES)
        patch = {key: _text(value) for key, value in changes.items()}
        if any(key < 1 or key > len(track.original) for key in patch):
            raise ValueError('有字幕编号不存在，请重新加载')
        if revision != track.revision:
            same_source = revision.partition('.')[0] == track.source
            already = not track.changes if restore else all(
                track.changes.get(key, track.original[key - 1]['text']) == text for key, text in patch.items()
            )
            if same_source and already:
                return _editor(track, data)
            raise store.ConflictError(CONFLICT)
        edits = {} if restore else {**track.changes, **patch}
        edits = {key: text for key, text in edits.items() if text != track.original[key - 1]['text']}
        if edits == track.changes and not track.source_changed:
            return _editor(track, data)
        if (any(j.get('status') in ('queued', 'running') for j in data.get('jobs', []))
                or (data.get('analysis') or {}).get('status') in ('queued', 'running')
                or any(v.get('status') in ('queued', 'running', 'preparing') for v in data.get('output_variants', []))):
            raise store.ConflictError(BUSY)
        destination = _path(project_id)
        if not destination.parent.parent.is_dir():
            raise FileNotFoundError('项目不存在')
        payload = json.dumps({'schema': 1, 'source': track.source, 'changes': edits}, ensure_ascii=False)
        if len(payload.encode('utf-8')) > MAX_PATCH_BYTES:
            raise ValueError('字幕修改过多，请先缩减修改内容')
        destination.parent.mkdir(exist_ok=True)
        store._publish(destination, payload, 'utf-8')
        return _editor(Track(track.source, track.original, edits, False), data)


def srt(project_id, draft_id=None, *, revision=None):
    """The same confirmed track, optionally rebased to a saved draft's scene order."""
    track = load(project_id)
    if revision is not None and revision != track.revision:
        raise store.ConflictError(CONFLICT)
    cues = track.cues
    if draft_id:
        from backend.services.studio.models import Scene
        draft = next((row for row in store.read(project_id)['drafts'] if row['id'] == draft_id), None)
        if not draft:
            raise FileNotFoundError('草稿不存在')
        offset = 0.0
        timeline = []
        for scene in map(Scene.model_validate, draft['scenes']):
            duration = audio.scene_duration(scene)
            for cue in cues:
                start = max(cue['start'], scene.start) - scene.start
                end = min(cue['end'], scene.end) - scene.start
                if end > start and start < duration:
                    timeline.append({
                        **cue, 'start': offset + start, 'end': offset + min(end, duration),
                    })
            offset += duration
        cues = timeline
    blocks = []
    for cue in cues:
        start, end = to_srt_time(cue['start']), to_srt_time(cue['end'])
        if start != end:
            blocks.append(f"{len(blocks) + 1}\n{start} --> {end}\n{cue['text']}\n")
    if not blocks:
        raise FileNotFoundError(NO_CUES)
    return '\n'.join(blocks)
