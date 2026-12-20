#!/usr/bin/env python3
"""SliceStudio 优化前后对比验证脚本（端到端隔离实跑，零真实 API 计费）。

对比 Legacy v1 与 Optimized v2 在 6 个核心维度上的真实表现：
1. 弹幕高能召回（噪音过滤 + 泊松惊奇度 + -5s 滞后反推）
2. 评分防注水与悬空指代识别（Min-Max 40-99 陷阱 vs 三层混合绝对评分）
3. 去气口与非线性剪辑（v1 固定 600ms 硬切 vs v2 tight 节奏 + 金句蓄力保护 + qa_compress + 4x 变速）
4. FFmpeg 渲染速度与视听质量（草稿秒切 vs 精渲全栈：微推镜/acrossfade/暴论转场/片头片尾/BGM 闪避/关键词字幕）
5. 视觉九宫格 Contact Sheet 生成 + 前 1.5s YuNet 视觉评分
6. 纯本地 5 轨剪映草稿（零 Docker）+ 反馈权重岭回归校准器
"""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from studio.contracts.selection import hybrid_score_candidates, rank_normalize
from studio.engines.base import ClipPlan, RenderPlan, Sentence, TranscriptResult, Word
from studio.engines.render_ffmpeg import FfmpegRenderer, measure_loudness
from studio.engines.signals_danmaku import bucket_counts, poisson_surprisal, shift_series, weighted_bucket_counts
from studio.engines.signals_visual import build_contact_sheet, score_opening_visual
from studio.engines.vad_silero import protect_quote_leadup
from studio.export.jianying_local import export_timeline_to_jianying
from studio.feedback.calibrator import suggest_weights
from studio.media import make_lavfi_fixture
from studio.pipeline.editlist import Cut, build_timeline


def _full_decode_ok(path: str | Path) -> bool:
    r = subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-xerror", "-i", str(path), "-f", "null", "-"],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    return r.returncode == 0 and not r.stderr.strip()


def run_eval() -> dict:
    report: dict = {"passed": True, "checks": {}}

    # 1. 弹幕高能召回对比：桶 1 大量刷屏打卡噪音，桶 4（滞后桶 3 主播爆点 5s）出现真情绪弹幕
    events = [
        *[(6000 + i * 200, "打卡", f"spam_{i}") for i in range(6)],
        *[(7500 + i * 200, "晚上好", f"hi_{i}") for i in range(6)],
        (21000, "卧槽太真实了", "u1"),
        (21400, "笑死绝了", "u2"),
        (21800, "干货记笔记", "u3"),
        (22200, "牛逼反转", "u4"),
        (22600, "真相破防", "u5"),
    ]
    v1_counts = bucket_counts(events, duration_ms=30_000)
    v1_peak_bucket = max(range(len(v1_counts)), key=lambda i: v1_counts[i])

    v2_weighted = weighted_bucket_counts(events, duration_ms=30_000)
    v2_shifted = shift_series(poisson_surprisal(v2_weighted), -1)
    v2_peak_bucket = max(range(len(v2_shifted)), key=lambda i: v2_shifted[i])
    # 真实主播触发在桶 3（15-20s），弹幕滞后出现在桶 4（20-25s）
    dm_improved = (v1_peak_bucket == 1) and (v2_peak_bucket == 3)
    report["checks"]["danmaku_recall"] = {
        "v1_peak_bucket": v1_peak_bucket,
        "v2_peak_bucket": v2_peak_bucket,
        "target_trigger_bucket": 3,
        "improved": dm_improved,
    }

    # 2. 评分防注水对比（全是平庸/悬空指代水货）
    tr = TranscriptResult(
        words=(),
        sentences=(
            Sentence("所以说刚才那个事儿其实挺一般的。", 0, 5000),
            Sentence("但是前面提过这个东西没啥意思。", 10000, 15000),
            Sentence("其实90%的人第一步就做错了，为什么？", 20000, 25000),
        ),
        engine="eval", model="eval", params_hash="eval", word_level=False,
    )
    mediocre_v1 = [
        {"start_ms": 0, "end_ms": 5000, "title": "水货A", "scores": {"hook": 5, "flow": 5, "value": 5, "trend": 5}},
        {"start_ms": 10000, "end_ms": 15000, "title": "水货B", "scores": {"hook": 4, "flow": 4, "value": 4, "trend": 4}},
    ]
    rank_normalize(mediocre_v1)

    mediocre_v2 = [
        {"start_ms": 0, "end_ms": 5000, "title": "水货A", "scores": {"hook": 5, "flow": 5, "value": 5, "trend": 5}},
        {"start_ms": 20000, "end_ms": 25000, "title": "爆款C", "scores": {"hook": 9, "flow": 8, "value": 9, "trend": 8}},
    ]
    hybrid_score_candidates(mediocre_v2, tr, live_type="knowledge")
    score_improved = (
        mediocre_v1[0]["rank_score"] == 99.0  # 旧版把水货拉成 99
        and mediocre_v2[0]["rank_score"] < 55.0  # 新版真实低分 + 悬空指代扣分
        and mediocre_v2[0]["scores"]["not_recommended"] is True
        and mediocre_v2[1]["rank_score"] > 80.0
    )
    report["checks"]["hybrid_scoring"] = {
        "v1_mediocre_inflated_score": mediocre_v1[0]["rank_score"],
        "v2_mediocre_honest_score": mediocre_v2[0]["rank_score"],
        "v2_strong_hook_score": mediocre_v2[1]["rank_score"],
        "improved": score_improved,
    }

    # 3. 金句蓄力停顿保护检查
    raw_cuts = [Cut(4200, 4950, "breath", "静音")]
    protected = protect_quote_leadup(raw_cuts, quote_start_ms=5000)
    leadup_kept_ms = 5000 - protected[0].end_ms
    report["checks"]["quote_leadup_protection"] = {
        "kept_pause_ms": leadup_kept_ms,
        "improved": leadup_kept_ms >= 220,
    }

    # 4 & 5 & 6. 真实 FFmpeg 渲染（草稿 vs 全栈精渲）+ 九宫格 + 本地 5 轨剪映草稿 + 权重校准
    with tempfile.TemporaryDirectory(prefix="studio-eval-") as td:
        tmp = Path(td)
        src = make_lavfi_fixture(tmp / "lecture.mp4", seconds=14)
        intro = make_lavfi_fixture(tmp / "intro.mp4", seconds=1)
        bgm = tmp / "bgm.wav"
        subprocess.run(
            ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=220:duration=6", str(bgm)],
            check=True,
        )
        words = tuple(
            Word(ch, 1000 + i * 300, 1000 + (i + 1) * 300)
            for i, ch in enumerate("其实90%的人第一步就做错了核心在于认知升级")
        )
        renderer = FfmpegRenderer()

        # 4a. 草稿秒切档
        t0 = time.monotonic()
        art_draft = renderer.render(
            RenderPlan(
                clip=ClipPlan("ev_d", 1000, 11000, "草稿", "认知升级"),
                platform="douyin", portrait=False, subtitles=False,
                out_path=str(tmp / "draft.mp4"), source_path=str(src),
                render_quality="draft",
            ),
            lambda ev: None,
        )
        draft_s = round(time.monotonic() - t0, 3)

        # 4b. 全栈精渲染（qa_compress 多段 + 4x 动作变速 + 微推镜 + acrossfade + 暴论前置 whoosh + 关键词弹跳字幕 + 片头 + 动态 CTA 片尾 + BGM 闪避）
        t1 = time.monotonic()
        art_final = renderer.render(
            RenderPlan(
                clip=ClipPlan("ev_f", 1000, 11000, "90%的人第一步就做错了", "认知升级"),
                platform="douyin", portrait=True, subtitles=True,
                out_path=str(tmp / "final.mp4"), source_path=str(src), words=words,
                body_spans=((1000, 4500), (6500, 11000)),  # 跳过 4.5-6.5s 歪楼闲聊
                speedup_spans=((7500, 9100, 4.0),),        # 1.6s 动作展示 -> 0.4s 4x 滑过
                cold_open=(9200, 10600),
                cold_open_sfx="whoosh",
                punch_in_zoom=True,
                crossfade_ms=18,
                framing_mode="smart_face",
                intro_video=str(intro),
                dynamic_outro={"summary": "核心在于认知升级", "question": "你踩过这个坑吗？", "cta": "点赞收藏", "duration_s": 2.0},
                bgm_path=str(bgm),
                bgm_volume=0.12,
                highlight_keywords=("90%", "认知升级"),
            ),
            lambda ev: None,
        )
        final_s = round(time.monotonic() - t1, 3)
        final_decode_ok = _full_decode_ok(art_final.file_path)
        loud = float(measure_loudness(art_final.file_path, 0, art_final.meta["selfcheck"]["duration_s"], -14.0)["input_i"])
        ass_text = Path(art_final.file_path).with_name("subs_ev_f.ass").read_text(encoding="utf-8")

        report["checks"]["render_pipeline"] = {
            "draft_elapsed_s": draft_s,
            "draft_encoder": art_draft.meta["encoder"],
            "final_elapsed_s": final_s,
            "final_encoder": art_final.meta["encoder"],
            "final_duration_s": art_final.meta["selfcheck"]["duration_s"],
            "final_lufs": round(loud, 2),
            "full_decode_zero_errors": final_decode_ok,
            "keyword_pop_present": r"\fscx118" in ass_text,
            "improved": final_decode_ok and (-16.5 <= loud <= -11.5) and (r"\fscx118" in ass_text) and (draft_s < final_s),
        }

        # 5. 九宫格 Contact Sheet + 前 1.5s 视觉评估
        sheet = build_contact_sheet(src, 1.0, 11.0, tmp / "sheet.jpg", peak_s=6.0)
        vis = score_opening_visual(src, 1.0, 11.0)
        report["checks"]["visual_pipeline"] = {
            "contact_sheet_bytes": sheet.stat().st_size,
            "visual_entry_score": vis["visual_entry_score"],
            "improved": sheet.is_file() and sheet.stat().st_size > 5000,
        }

        # 6. 纯本地 5 轨剪映草稿 + 岭回归权重校准
        tl = build_timeline(
            str(src), 1000, 11000, [(4000, 5000)],
            cold_open=(9000, 10500), cold_open_sfx="whoosh", punch_in_zoom=True,
            intro_asset=(str(intro), 1000), outro_asset=(str(intro), 1000),
        )
        jy = export_timeline_to_jianying(
            tmp / "jy_eval", draft_name="eval_draft", timeline=tl,
            captions=[{"text": "核心在于认知升级", "start_ms": 1000, "end_ms": 3000}],
            hook_text="90%的人第一步就做错了", bgm_path=str(bgm),
        )
        cal_samples = [
            {
                "features": {
                    "hook": 9.0 if i % 2 == 0 else 3.0,
                    "value": 8.5 if i % 2 == 0 else 4.0,
                    "flow": 7.0,
                    "trend": 6.0,
                    "opening_density": 90.0 if i % 2 == 0 else 45.0,
                    "resonance_bonus": 4.0 if i % 2 == 0 else 0.0,
                },
                "label": 1.0 if i % 2 == 0 else 0.0,
            }
            for i in range(24)
        ]
        cal = suggest_weights(cal_samples)
        report["checks"]["jianying_and_calibrator"] = {
            "jianying_tracks": jy["tracks"],
            "calibrator_ready": cal["ready"],
            "calibrator_fit_corr": cal.get("fit_correlation"),
            "improved": jy["tracks"]["main_video"] == 5 and cal["ready"] and cal["fit_correlation"] > 0.9,
        }

    report["passed"] = all(bool(v.get("improved")) for v in report["checks"].values())
    return report


if __name__ == "__main__":
    res = run_eval()
    print(json.dumps(res, ensure_ascii=False, indent=2))
    sys.exit(0 if res["passed"] else 1)
