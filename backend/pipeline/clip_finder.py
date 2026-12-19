"""One-pass clip finding for fast output: the whole transcript in, finished clips out.

The legacy pipeline (outline → timeline → scoring → titles) was built for small context windows:
the transcript was cut into 5000-character chunks and each chunk went through four calls, with
JSON repair and mechanical length fixes in between (a 20 s range stretched to the 90 s minimum).
Today's models read a two-hour transcript at once, so one call returns complete clips — rows
from the question's start to the end of its answer, with title, reason and score.

Rows go to the model as `id|time|text` lines (no SRT timestamps: ~40 % fewer tokens). Long
videos are split into ~60-minute windows with overlap, analysed in parallel; overlapping picks
across windows are deduplicated. Local models (Ollama, LM Studio, a local/LAN compatible server)
usually run with a much smaller context, so they get ~20-minute / 12K-character windows instead
(RC156 Win QA #14b); cloud windows are unchanged. Every clip is validated, snapped by `refine_timeline` and
selected by `select_clips` exactly like the legacy path, and returned in the legacy
`titled_clips` shape so studio and the clip database are unchanged. Raises `ClipFinderError`
when nothing valid comes back, so the caller can fall back to the legacy steps.
"""
from __future__ import annotations

import dataclasses
import json
import logging
import os
import re
from pathlib import Path
from typing import Any

from .quality import DurationProfile, profile_from_srt, refine_timeline, save_profile, save_report, select_clips, three_gate_dedupe, to_seconds, to_srt_time
from .recall import recalled_spans

logger = logging.getLogger(__name__)

WINDOW_SEC = 60 * 60
OVERLAP_SEC = 4 * 60
WINDOW_CHARS = 70_000     # keep one request well inside a 128K-token context
DUPLICATE_OVERLAP = 0.5   # picks sharing more than half of the shorter one are the same moment
CJK = re.compile(r'[\u4e00-\u9fff]')


def short_video_profile(profile: DurationProfile) -> DurationProfile:
    """Clip lengths for short-video platforms.

    The legacy long-video tier (90 s minimum, 2–6 min target) was a podcast-clip rule; padding a
    60 s answer to 90 s drags in the next question. Short sources keep their own tighter tier.
    """
    if profile.tier == 'short':
        return profile
    return dataclasses.replace(profile, min_clip_sec=60, target_clip_sec=(90, 180), max_clip_sec=300)


class ClipFinderError(RuntimeError):
    pass


class ClipBudgetExceeded(ClipFinderError):
    """A user budget is a hard stop, not a signal to try a more expensive pipeline."""

    DURATION = "热点附近没有能在选段预算内完整读入的字幕行。请拆分过长的字幕行后重试。"
    TOKENS = "字幕超过单任务输入预算。请缩短分析范围，或调整输入预算后重试。"

    def __init__(self, message_key: str, detail: str = ""):
        super().__init__(detail or message_key)
        self.message_key = message_key


@dataclasses.dataclass(frozen=True)
class WindowSize:
    seconds: float
    overlap: float
    chars: int
    kind: str


CLOUD_WINDOW = WindowSize(WINDOW_SEC, OVERLAP_SEC, WINDOW_CHARS, 'cloud')
# Local servers often default to a 4–8K context (Ollama num_ctx, LM Studio context length) and
# silently drop the start of a longer prompt. ~12K characters is ~8K tokens of transcript, which
# with the instructions and the answer fits a 16K context; the UI asks local users for >= 16384.
# The overlap keeps the cloud ratio (4 min per 60 min).
LOCAL_WINDOW_SEC = 20 * 60
LOCAL_WINDOW = WindowSize(LOCAL_WINDOW_SEC, OVERLAP_SEC * LOCAL_WINDOW_SEC / WINDOW_SEC, 12_000, 'local')


def window_size() -> WindowSize:
    """LOCAL_WINDOW while a local model is the analysis model, CLOUD_WINDOW otherwise (or when unsure)."""
    try:
        from backend.core.llm_manager import get_llm_manager
        from backend.core.local_presets import is_local_model
        manager = get_llm_manager()
        manager.get_current_provider_info()  # picks up a model switched in settings since the last call
        return LOCAL_WINDOW if is_local_model(manager.settings) else CLOUD_WINDOW
    except Exception as error:  # noqa: BLE001 - unknown provider: keep the established cloud windows
        logger.debug('Clip finder window size falls back to cloud: %s', error)
        return CLOUD_WINDOW


PROMPT = (
    '你是短视频主编，要从一段访谈/播客/演讲的完整字幕里，挑出所有值得单独发布成短视频的片段。\n'
    'rows 每行是「行号|开始时间|文本」，已按时间排序（字幕常被切成半句）。\n'
    '挑选标准：信息价值（独到见解、硬核信息）、情感共鸣（观点鲜明、引发强烈情绪）、传播潜力（金句、可讨论）、结构完整。\n'
    '切点规则（最重要）：每个片段是一个完整的问答或完整的观点——从问题或观点的第一句开始，到回答真正讲完才结束；'
    '不能停在半句话，不能在对方刚开始回答时结束，不能以主持人抛出的下一个问题结尾，不要带进开场寒暄和下一段的过渡语。\n'
    '时长：每段 {min_sec}–{max_sec} 秒，最好 {target_lo}–{target_hi} 秒（按行首时间计算，结束时间取 end 下一行的开始时间）；'
    '一个回答讲完就结束，不要为了凑时长带进下一个问题；太长就在自然段落处拆开。\n'
    '{long_rule}'
    '数量：这段字幕里挑 {count_lo}–{count_hi} 个，宁缺毋滥，片段之间不要重叠。\n'
    '每个片段给出：start / end（起止行号，含 end 行）、title（无论原文是什么语言都用中文写爆款标题，≤20 字，忠于原文、不夸张不编造）、'
    'reason（中文推荐理由，15–30 字，点出最核心的亮点）、'
    'score（0.0–1.0，综合爆款潜力。评分要苛刻：多数片段应低于 0.7，只有真正强的才给 0.85 以上；0.7 以上才算值得发）。\n'
    '只返回 JSON：{{"clips":[{{"start":0,"end":0,"title":"...","reason":"...","score":0.0}}]}}'
)


def _clock(sec: float) -> str:
    sec = int(sec)
    return f'{sec // 3600}:{sec % 3600 // 60:02d}:{sec % 60:02d}' if sec >= 3600 else f'{sec // 60}:{sec % 60:02d}'


def windows(rows: list[dict[str, Any]], size: WindowSize = CLOUD_WINDOW) -> list[tuple[int, int]]:
    """[first, last] row index ranges: ~size.seconds each, size.overlap shared, under size.chars."""
    if not rows:
        return []
    out, first = [], 0
    while first < len(rows):
        start, chars, last = rows[first]['start'], 0, first
        while last + 1 < len(rows) and rows[last + 1]['end'] - start <= size.seconds and chars + len(rows[last + 1]['text']) <= size.chars:
            last += 1
            chars += len(rows[last]['text'])
        out.append((first, last))
        if last + 1 >= len(rows):
            break
        back = last
        while back > first and rows[last]['end'] - rows[back]['start'] < size.overlap:
            back -= 1
        first = max(back, first + 1)
    return out


def _parse(raw: Any, first: int, last: int, rows, profile: DurationProfile) -> list[dict[str, Any]]:
    items = (raw or {}).get('clips') if isinstance(raw, dict) else raw
    if not isinstance(items, list):
        raise ValueError('response has no clips list')
    clips = []
    for item in items:
        if not isinstance(item, dict):
            continue
        start, end = item.get('start'), item.get('end')
        title = re.sub(r'[*_`#]+', '', str(item.get('title') or '')).strip()
        if not (isinstance(start, int) and isinstance(end, int)) or not first <= start <= end <= last or not title:
            continue
        length = rows[end]['end'] - rows[start]['start']
        if length < profile.min_clip_sec * 0.5 or length > profile.max_clip_sec * 1.5:
            continue  # refine_timeline adjusts lengths near the limits; far off means the model misread
        try:
            score = max(0.0, min(1.0, float(item.get('score'))))
        except (TypeError, ValueError):
            score = 0.5
        clips.append({'start_row': start, 'end_row': end, 'title': title[:60],
                      'reason': str(item.get('reason') or '').strip()[:120], 'score': score})
    if items and not clips:
        raise ValueError('no valid clips in response')
    if clips and sum(bool(CJK.search(c['title'])) for c in clips) < len(clips) / 2:
        raise ValueError('title 与 reason 必须用中文写')
    return clips


def _dedupe(clips: list[dict[str, Any]], rows) -> list[dict[str, Any]]:
    kept: list[dict[str, Any]] = []
    for clip in sorted(clips, key=lambda c: c['score'], reverse=True):
        s, e = rows[clip['start_row']]['start'], rows[clip['end_row']]['end']
        duplicate = False
        for other in kept:
            os_, oe = rows[other['start_row']]['start'], rows[other['end_row']]['end']
            shared = min(e, oe) - max(s, os_)
            if shared > DUPLICATE_OVERLAP * min(e - s, oe - os_):
                duplicate = True
                break
        if not duplicate:
            kept.append(clip)
    return sorted(kept, key=lambda c: c['start_row'])


def _window_count(profile: DurationProfile, share: float) -> tuple[int, int]:
    lo, hi = profile.topics_hint
    return max(1, round(lo * share)), max(2, round(hi * share))


def _platform_rule(platform_min_sec: float | None, platform_min_label: str) -> str:
    """One sentence naming a long-form platform's hard minimum. Empty when no long platform was requested."""
    if not platform_min_sec:
        return ''
    label = platform_min_label or '长视频平台'
    return (
        f'平台时长：{label}要求至少一条片段不少于 {int(platform_min_sec)} 秒，且整段落在素材时长之内；'
        '其余片段仍按上面的短视频时长挑选，不要把所有片段都拉到这个长度。\n'
    )


def _input_token_budget() -> int | None:
    """单任务输入 token 预算（OP-4 预算护栏）。

    设置页 `max_llm_input_tokens` 优先，其次环境变量 AUTOCLIP_MAX_LLM_INPUT_TOKENS，
    都没设=不限。预算按提交前的字幕字符数估算（llm_usage 的 1.5 字符/token 口径），
    超预算在调用 LLM 之前直接失败，不让一个超长视频烧穿额度。
    """
    try:
        from backend.core.llm_manager import get_llm_manager
        value = get_llm_manager().get_processing_setting('max_llm_input_tokens')
        if value is not None:
            return max(0, int(value))
    except Exception as error:  # noqa: BLE001 - 设置不可读时退到环境变量
        logger.debug('读取 max_llm_input_tokens 设置失败: %s', error)
    env = os.getenv('AUTOCLIP_MAX_LLM_INPUT_TOKENS')
    try:
        return max(0, int(env)) if env else None
    except ValueError:
        return None


def find_clips(srt_entries: list[dict[str, Any]], call, *, threshold: float, metadata_dir: Path | None = None,
               window: WindowSize | None = None, platform_min_sec: float | None = None,
               platform_min_label: str = '', danmaku_events: list | None = None) -> list[dict[str, Any]]:
    """Titled clips (legacy `step4_titles.json` shape) from one pass over the transcript.

    `window` defaults to `window_size()` (smaller windows for local models).
    `danmaku_events`（OP-4）提供弹幕等互动事件时先做信号召回，LLM 只精读候选区间的
    字幕行；信号稀疏自动回退全量路径，行为与不传时一致。
    """
    from .concurrency import map_chunks
    rows = [{'start': to_seconds(e['start_time']), 'end': to_seconds(e['end_time']), 'text': str(e.get('text') or '').strip()}
            for e in srt_entries if str(e.get('text') or '').strip()]
    if not rows:
        raise ClipFinderError('字幕为空')
    profile = short_video_profile(profile_from_srt(srt_entries))
    total = max(rows[-1]['end'] - rows[0]['start'], 1.0)
    window = window or window_size()
    spans = windows(rows, window)
    recalled = False
    if danmaku_events:
        try:
            from ..utils.danmaku_parser import events_per_second
            candidate = recalled_spans(rows, duration_sec=max(r['end'] for r in rows),
                                       danmaku_per_second=events_per_second(danmaku_events))
        except Exception as error:  # noqa: BLE001 - 召回失败绝不阻断全量路径
            logger.warning('召回层失败，回退全量路径: %s', error)
            candidate = None
        if candidate == []:
            raise ClipBudgetExceeded(ClipBudgetExceeded.DURATION)
        if candidate:
            spans = candidate
            recalled = True

    def one(span):
        first, last = span
        share = min(1.0, (rows[last]['end'] - rows[first]['start']) / total)
        count_lo, count_hi = _window_count(profile, share)
        prompt = PROMPT.format(min_sec=profile.min_clip_sec, max_sec=profile.max_clip_sec, target_lo=profile.target_clip_sec[0],
                               target_hi=profile.target_clip_sec[1], count_lo=count_lo, count_hi=count_hi,
                               long_rule=_platform_rule(platform_min_sec, platform_min_label))
        payload = {'rows': '\n'.join(f"{i}|{_clock(rows[i]['start'])}|{rows[i]['text']}" for i in range(first, last + 1))}
        for attempt in range(2):
            try:
                return _parse(call(prompt, payload), first, last, rows, profile)
            except Exception as error:  # noqa: BLE001 - one retry with the reason, then this window is lost
                logger.warning('Clip finder window %s-%s rejected (attempt %d): %s', first, last, attempt + 1, error)
                payload = {**payload, 'previous_error': f'上一次返回不合格：{error}。请严格按格式重新返回。'}
        return None

    # 预算护栏（OP-4）：只统计即将真正提交的行，召回生效时预估随候选区间同步缩小
    budget = _input_token_budget()
    if budget:
        submitted_chars = sum(len(rows[i]['text']) for first, last in spans for i in range(first, last + 1))
        from ..core import llm_usage
        estimate = llm_usage._estimate(submitted_chars)
        if estimate > budget:
            raise ClipBudgetExceeded(ClipBudgetExceeded.TOKENS,
                f'字幕输入约 {estimate} tokens，超过单任务预算 {budget}'
                '（设置页「max_llm_input_tokens」或环境变量 AUTOCLIP_MAX_LLM_INPUT_TOKENS）。'
                '可提高预算、接入弹幕启用召回层缩小输入，或改用本地模型。')

    results = map_chunks(one, spans)
    if all(r is None for r in results):
        raise ClipFinderError('模型没有返回可用的片段')
    picked = _dedupe([clip for result in results if result for clip in result], rows)
    items = []
    for n, clip in enumerate(picked, 1):
        start, end = rows[clip['start_row']]['start'], rows[clip['end_row']]['end']
        items.append({'id': str(n), 'start_time': to_srt_time(start), 'end_time': to_srt_time(end),
                      'outline': clip['title'], 'content': [clip['reason']] if clip['reason'] else [],
                      'chunk_index': 0, 'final_score': clip['score'], 'recommend_reason': clip['reason'],
                      'generated_title': clip['title'], 'score_source': 'llm'})
    refined, report = refine_timeline(items, srt_entries, profile)
    refined, rejections = three_gate_dedupe(refined, srt_entries)  # OP-5：时间重叠/文本相似/转写复用，拒绝带理由
    chosen, selection = select_clips(refined, threshold, profile)
    if metadata_dir is not None:
        metadata_dir = Path(metadata_dir)
        save_profile(profile, metadata_dir)
        save_report({'clip_finder': {'windows': len(spans), 'window': window.kind, 'failed_windows': sum(r is None for r in results),
                                     'recalled': recalled, 'picked': len(picked), 'refine': report, 'selection': selection,
                                     'dedupe_rejections': rejections}}, metadata_dir)
        for name, data in (('step3_all_scored.json', refined), ('step4_titles.json', chosen)):
            (metadata_dir / name).write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding='utf-8')
    if not chosen:
        raise ClipFinderError('没有片段通过评分筛选')
    logger.info('Clip finder: %d %s windows, %d picked, %d kept', len(spans), window.kind, len(picked), len(chosen))
    return chosen
