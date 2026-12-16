"""Bounded local subtitle evidence, without model calls or transcription."""
from pathlib import Path
import pysrt

MAX_SUBTITLE_BYTES = 256 * 1024


def inspect_subtitles(video: Path, duration: float, *, bounds: tuple[float, float] | None = None):
    path = video.parent / 'input.srt'
    evidence = {'subtitle_status': 'missing', 'valid_cues': 0, 'covered_seconds': 0.0}
    try:
        with path.open('rb') as stream:
            raw = stream.read(MAX_SUBTITLE_BYTES + 1)
    except FileNotFoundError:
        return evidence
    except OSError:
        return {**evidence, 'subtitle_status': 'unreadable'}
    if len(raw) > MAX_SUBTITLE_BYTES:
        return {**evidence, 'subtitle_status': 'too_large'}
    try:
        cues = pysrt.from_string(raw.decode('utf-8-sig'))
    except (ValueError, UnicodeError):
        return {**evidence, 'subtitle_status': 'invalid'}
    ranges = set()
    for cue in cues:
        start, stop = cue.start.ordinal / 1000, cue.end.ordinal / 1000
        if bounds is not None:
            start, stop = max(start, bounds[0]), min(stop, bounds[1])
        if cue.text.strip() and 0 <= start < stop <= (bounds[1] if bounds else duration):
            ranges.add((start, stop))
    if not ranges:
        return {**evidence, 'subtitle_status': 'invalid'}
    covered = 0.0
    end = 0.0
    for start, stop in sorted(ranges):
        covered += max(0, stop - max(start, end))
        end = max(end, stop)
    return {'subtitle_status': 'available', 'valid_cues': len(ranges), 'covered_seconds': round(covered, 3)}
