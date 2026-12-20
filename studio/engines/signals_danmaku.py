"""弹幕信号抽取（04 号方案 P1-4，吸收 ChopperBot/ClipStream 思路，重实现不抄码）。

支持格式：
- 录播姬 XML（B站）：<d p="秒,模式,字号,颜色,时间戳,池,uid,rowid">文本</d>，p[0] 为相对开播秒数。
- 抖音 JSONL：每行 {"time_ms": int, "content": str, "user": str?}
  （兼容 timestamp/text/uid 别名；时间单位毫秒）。

计权与反刷屏（代码强制）：
- 5s 分桶计数；同桶同文本最多计 3 条（刷屏封顶）；同桶同用户最多计 5 条。
- 无弹幕文件/解析失败 → 空 series，编排器记「自动降维」，不报错不伪造。
"""
from __future__ import annotations

import json
import math
import xml.etree.ElementTree as ET
from pathlib import Path

from studio.engines.base import (
    EngineContext,
    MaterialRef,
    ProgressFn,
    SignalTrack,
)

BUCKET_MS = 5_000
SAME_TEXT_CAP = 3
SAME_USER_CAP = 5
DEFAULT_LAG_SHIFT_BUCKETS = -1  # 弹幕滞后补偿：整体前移 1 桶（-5s）对齐主播触发点

# 噪音/打卡词降权；强情绪/梗/干货反馈词加权
NOISE_WORDS = ("来了", "打卡", "晚上好", "上午好", "下午好", "扣1", "抽奖", "主播好", "晚安", "签到")
EMOTION_WORDS = (
    "卧槽", "哈哈", "笑死", "绷不住", "离谱", "反转", "牛逼", "绝了",
    "扎心", "太真实", "破防", "干货", "记笔记", "说得好", "真相", "暴论", "封神",
)


def _danmaku_weight(text: str) -> float:
    t = text.strip()
    if any(w in t for w in EMOTION_WORDS):
        return 2.2
    if any(w in t for w in NOISE_WORDS) and len(t) <= 8:
        return 0.15
    return 1.0


def weighted_bucket_counts(
    events: list[tuple[int, str, str]], duration_ms: int, bucket_ms: int = BUCKET_MS
) -> list[float]:
    """分桶语义加权计数 + 反刷屏封顶。"""
    n = max(1, (duration_ms + bucket_ms - 1) // bucket_ms)
    counts = [0.0] * n
    text_seen: dict[int, dict[str, int]] = {}
    user_seen: dict[int, dict[str, int]] = {}
    for t, text, uid in events:
        if t < 0 or t >= duration_ms or not text:
            continue
        b = t // bucket_ms
        ts = text_seen.setdefault(b, {})
        if ts.get(text, 0) >= SAME_TEXT_CAP:
            continue
        if uid:
            us = user_seen.setdefault(b, {})
            if us.get(uid, 0) >= SAME_USER_CAP:
                continue
            us[uid] = us.get(uid, 0) + 1
        ts[text] = ts.get(text, 0) + 1
        counts[b] += _danmaku_weight(text)
    return [round(v, 3) for v in counts]


def _poisson_upper_tail_surprisal(k: float, lam: float) -> float:
    """Right-tail surprisal -ln P(X >= k | Poisson(lam)), pure stdlib."""
    if k <= lam or k <= 0:
        return 0.0
    lam = max(lam, 0.25)
    # Chernoff / Stirling tight surprisal for k > lam: k * ln(k/lam) - (k - lam)
    val = k * math.log(k / lam) - (k - lam)
    return round(max(0.0, val), 4)


def poisson_surprisal(counts: list[float], baseline_window: int = 24) -> list[float]:
    """非齐次泊松惊奇度：相对前 baseline_window 桶（默认 2 分钟）局部基线的爆发显著性。"""
    n = len(counts)
    out: list[float] = []
    for i, k in enumerate(counts):
        lo = max(0, i - baseline_window)
        hist = sorted(counts[lo:i]) if i > lo else sorted(counts[: min(n, baseline_window)])
        # 剔除最高 10% 异常桶计算稳健局部基线 lambda
        trim = max(1, int(len(hist) * 0.9)) if hist else 1
        lam = (sum(hist[:trim]) / trim) if hist else 0.5
        out.append(_poisson_upper_tail_surprisal(k, lam))
    return out


def shift_series(values: list[float], shift_buckets: int = DEFAULT_LAG_SHIFT_BUCKETS) -> list[float]:
    """时间平移（负值前移，用于补偿直播弹幕 3-10s 的观众反应滞后）。"""
    n = len(values)
    if n == 0 or shift_buckets == 0:
        return list(values)
    out = [0.0] * n
    for i, v in enumerate(values):
        j = i + shift_buckets
        if 0 <= j < n:
            out[j] = v
    return out


def parse_danmaku(path: str | Path) -> list[tuple[int, str, str]]:
    """返回 [(time_ms, text, uid)]。格式按扩展名+内容嗅探；失败返回空列表。"""
    p = Path(path)
    try:
        raw = p.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    events: list[tuple[int, str, str]] = []
    if p.suffix.lower() == ".xml" or raw.lstrip().startswith("<"):
        try:
            root = ET.fromstring(raw)
        except ET.ParseError:
            return []
        for d in root.iter("d"):
            p_attr = d.get("p", "")
            parts = p_attr.split(",")
            if not parts:
                continue
            try:
                time_ms = int(float(parts[0]) * 1000)
            except ValueError:
                continue
            uid = parts[6] if len(parts) > 6 else ""
            events.append((time_ms, (d.text or "").strip(), uid))
    else:
        for line in raw.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            t = obj.get("time_ms", obj.get("timestamp"))
            text = obj.get("content", obj.get("text", ""))
            if t is None or not text:
                continue
            try:
                events.append((int(t), str(text).strip(), str(obj.get("user", obj.get("uid", "")))))
            except (TypeError, ValueError):
                continue
    return events


def bucket_counts(
    events: list[tuple[int, str, str]], duration_ms: int, bucket_ms: int = BUCKET_MS
) -> list[float]:
    """分桶计数 + 反刷屏封顶。"""
    n = max(1, (duration_ms + bucket_ms - 1) // bucket_ms)
    counts = [0.0] * n
    text_seen: dict[int, dict[str, int]] = {}
    user_seen: dict[int, dict[str, int]] = {}
    for t, text, uid in events:
        if t < 0 or t >= duration_ms or not text:
            continue
        b = t // bucket_ms
        ts = text_seen.setdefault(b, {})
        if ts.get(text, 0) >= SAME_TEXT_CAP:
            continue
        if uid:
            us = user_seen.setdefault(b, {})
            if us.get(uid, 0) >= SAME_USER_CAP:
                continue
            us[uid] = us.get(uid, 0) + 1
        ts[text] = ts.get(text, 0) + 1
        counts[b] += 1
    return counts


class DanmakuSignal:
    name = "danmaku"

    def available(self, ctx: EngineContext) -> tuple[bool, str]:
        return True, ""  # 纯 Python 解析器；素材级探测在 extract（无弹幕→降维）

    def extract(self, material: MaterialRef, progress: ProgressFn) -> SignalTrack:
        if not material.danmaku_path:
            return SignalTrack(bucket_ms=BUCKET_MS, series={})
        events = parse_danmaku(material.danmaku_path)
        if not events:
            return SignalTrack(bucket_ms=BUCKET_MS, series={})
        counts = bucket_counts(events, material.duration_ms)
        wcounts = weighted_bucket_counts(events, material.duration_ms)
        surprisal = shift_series(poisson_surprisal(wcounts), DEFAULT_LAG_SHIFT_BUCKETS)
        return SignalTrack(
            bucket_ms=BUCKET_MS,
            series={
                "danmaku": tuple(counts),
                "danmaku_surprisal": tuple(surprisal),
            },
        )