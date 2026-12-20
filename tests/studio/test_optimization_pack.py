"""深度优化包全链路测试：OpenAI 兼容云模型 / 泊松弹幕滞后 / 三层混合评分与 Rerank /
文本级废话精剪 / TimelineSpec / FFmpeg 微推镜+acrossfade+片头片尾+BGM闪避+KenBurns / 本地多轨剪映草稿。"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from studio.api.app import create_app
from studio.contracts.selection import evaluate_hard_metrics, hybrid_score_candidates
from studio.engines.base import ClipPlan, EngineContext, RenderPlan, Sentence, TranscriptResult, Word
from studio.engines.brand_kit import generate_dynamic_outro, resolve_mood_bgm
from studio.engines.framing_adapter import portrait_crop_filter
from studio.engines.llm_openai import OpenAICompatibleLLM
from studio.engines.registry import EngineRegistry
from studio.engines.render_ffmpeg import FfmpegRenderer
from studio.engines.signals_audio import loudness_zscore, speaker_turn_rate, speech_rate_delta
from studio.engines.signals_danmaku import poisson_surprisal, shift_series, weighted_bucket_counts
from studio.export.jianying_local import export_timeline_to_jianying
from studio.media import ffmpeg_available, make_lavfi_fixture
from studio.models import Base, StudioCandidate, StudioMaterial, StudioProject
from studio.pipeline.editlist import build_timeline
from studio.pipeline.orchestrator import _chunk_sentences
from studio.pipeline.rerank import rerank_top_candidates
from studio.pipeline.review import review_candidates
from studio.pipeline.rough_cut import detect_redundant_clauses
from studio.prompts import default_prompt_for
from studio.settings import load_settings

PROFILES = Path(__file__).resolve().parents[2] / "profiles"
pytestmark_media = pytest.mark.skipif(not ffmpeg_available(), reason="ffmpeg 不可用")


# ---------- 1. OpenAI 兼容云模型 & Registry 自动路由 ----------

class _FakeOpenAIClient:
    def __init__(self, responses):
        self._responses = list(responses)
        self.calls = []
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    def _create(self, **kwargs):
        self.calls.append(kwargs)
        nxt = self._responses.pop(0)
        if isinstance(nxt, Exception):
            raise nxt
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=nxt))]
        )


def test_openai_compat_json_repair_and_registry_auto_pick(tmp_path, monkeypatch):
    monkeypatch.delenv("SLICE_STUDIO_MODE", raising=False)
    # 模拟带 code fence 和尾逗号的畸形 JSON，验证 json_repair 容错
    fake = _FakeOpenAIClient(['```json\n{"ok": true, "score": 9,}\n```'])
    llm = OpenAICompatibleLLM(client_factory=lambda k, u, t: fake)
    ctx = EngineContext(
        "cpu-cloud", tmp_path, tmp_path, False,
        env={
            "SLICE_STUDIO_LLM_API_KEY": "sk-test",
            "SLICE_STUDIO_LLM_MODEL": "qwen-plus",
            "SLICE_STUDIO_LLM_BASE_URL": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        },
    )
    assert llm.available(ctx) == (True, "")
    out = llm.chat_json("sys", "usr", {"type": "object", "required": ["ok"]})
    assert out == {"ok": True, "score": 9}
    assert len(fake.calls) == 1

    # Registry 在配置了云端 Key+Model 时自动优先走 openai_compat，不需修改 profiles/*.yaml
    settings = load_settings(PROFILES, "cpu-cloud", data_dir=tmp_path)
    reg = EngineRegistry(settings, ctx)
    res = reg.resolve("llm")
    assert res.name == "openai_compat"
    assert res.engine.model == "qwen-plus"


def test_openai_compat_non_retryable_401_fails_fast(tmp_path):
    err = RuntimeError("unauthorized")
    err.status_code = 401
    fake = _FakeOpenAIClient([err])
    llm = OpenAICompatibleLLM(client_factory=lambda k, u, t: fake)
    ctx = EngineContext(
        "cpu-cloud", tmp_path, tmp_path, False,
        env={"SLICE_STUDIO_LLM_API_KEY": "bad", "SLICE_STUDIO_LLM_MODEL": "gpt-4o-mini"},
    )
    assert llm.available(ctx)[0]
    with pytest.raises(RuntimeError, match="不可重试"):
        llm.chat_json("s", "u", {})
    assert len(fake.calls) == 1


# ---------- 2. 弹幕泊松惊奇度 + 滞后反推 & 声学韵律 ----------

def test_danmaku_semantic_weight_poisson_and_lag_shift():
    # 桶 0-3 低基线打卡噪音，桶 4 突发强情绪弹幕
    events = [
        (1000, "打卡", "u1"),
        (6000, "来了", "u2"),
        (11000, "晚上好", "u3"),
        (21000, "卧槽太真实了", "u4"),
        (21500, "笑死绝了", "u5"),
        (22000, "干货记笔记", "u6"),
        (22500, "牛逼反转", "u7"),
    ]
    wcounts = weighted_bucket_counts(events, duration_ms=30_000)
    assert wcounts[0] < 0.5 and wcounts[4] > 8.0
    surp = poisson_surprisal(wcounts)
    assert surp[4] > surp[0] and surp[4] > 5.0
    # 前移 1 桶 (-5s) 对齐主播触发点（桶 4 移至桶 3）
    shifted = shift_series(surp, -1)
    assert shifted[3] == surp[4] and shifted[4] == 0.0


def test_audio_prosody_signals():
    lz = loudness_zscore((0.05, 0.05, 0.05, 0.40, 0.05))
    assert lz[3] > 3.0 and lz[0] == 0.0
    words = [Word("字", i * 200, i * 200 + 180) for i in range(40)]
    srd = speech_rate_delta(words, duration_ms=20_000)
    assert len(srd) == 4
    sents = [
        Sentence("a", 0, 2000, speaker="S1"),
        Sentence("b", 2100, 4000, speaker="S2"),
        Sentence("c", 4100, 4900, speaker="S1"),
    ]
    turns = speaker_turn_rate(sents, duration_ms=10_000)
    assert turns[0] == 2.0


# ---------- 3. 三层混合评分 + Rerank + 知识垂类复审 + 滑窗分块 ----------

def test_hybrid_scoring_penalizes_dangling_and_rewards_density():
    tr = TranscriptResult(
        words=(),
        sentences=(
            Sentence("所以说刚才那个事情挺普通的。", 0, 5000),
            Sentence("其实90%的人第一步就做错了，为什么？", 10000, 15000),
        ),
        engine="t", model="t", params_hash="t", word_level=False,
    )
    weak = {
        "start_ms": 0, "end_ms": 5000, "title": "平淡", "quote": "挺普通",
        "scores": {"hook": 5, "flow": 5, "value": 5, "trend": 5},
    }
    strong = {
        "start_ms": 10000, "end_ms": 15000, "title": "暴论", "quote": "90%的人",
        "scores": {"hook": 9, "flow": 8, "value": 9, "trend": 8},
    }
    h_weak = evaluate_hard_metrics(weak, tr)
    h_strong = evaluate_hard_metrics(strong, tr)
    assert h_weak["dangling_ref"] is True and h_weak["dangling_penalty"] == 12.0
    assert h_strong["dangling_ref"] is False and h_strong["opening_density"] >= 95.0

    hybrid_score_candidates([weak, strong], tr, live_type="knowledge")
    assert strong["rank_score"] > 80.0 and strong["scores"]["not_recommended"] is False
    # 弱片不会被拉成 99，保持真实低分
    assert weak["rank_score"] < 55.0 and weak["scores"]["not_recommended"] is True
    assert "反常识暴论" in default_prompt_for("knowledge")


def test_pairwise_rerank_add_only_and_chunking():
    cands = [
        {"start_ms": 0, "end_ms": 30000, "title": "A", "quote": "q1", "reason": "r1", "rank_score": 78.0, "scores": {}},
        {"start_ms": 40000, "end_ms": 70000, "title": "B", "quote": "q2", "reason": "r2", "rank_score": 76.0, "scores": {}},
    ]

    class _MockReranker:
        name = "mock_rr"
        def available(self, ctx): return True, ""
        def chat_json(self, s, u, schema):
            return {"ranking": [{"index": 1, "reason": "B 冲突更强"}, {"index": 0, "reason": "A 稍弱"}]}

    out, receipt = rerank_top_candidates(cands, _MockReranker(), top_k=8)
    assert receipt["applied"] is True
    assert out[0]["title"] == "B" and out[0]["scores"]["rerank_bonus"] == 8.0
    assert out[0]["rank_score"] == 84.0

    sents = tuple(Sentence("很长的一段口播内容" * 5, i * 10000, (i + 1) * 10000) for i in range(10))
    chunks = _chunk_sentences(sents, max_chars=150, overlap_ms=20_000)
    assert len(chunks) >= 2
    assert chunks[1][0][0] < chunks[0][-1][0]  # 存在重叠句


def test_knowledge_review_allows_three_sentence_repair():
    sents = tuple(Sentence(f"第{i}句核心观点内容。", i * 3000, i * 3000 + 2500) for i in range(6))
    tr = TranscriptResult(words=(), sentences=sents, engine="t", model="t", params_hash="t", word_level=False)
    c = {"start_ms": 3000, "end_ms": 8500, "quote": "第1句核心观点", "title": "k", "scores": {"hook": 8, "flow": 8, "value": 8, "trend": 8}}

    class _L:
        name = "s"
        def __init__(self): self.n = 0
        def available(self, ctx): return True, ""
        def chat_json(self, sys_p, usr_p, schema):
            if "复审官" in sys_p:
                self.n += 1
                return {"standalone": self.n > 1, "score": 0.9 if self.n > 1 else 0.3, "reason": "ok"}
            # 向后扩 3 句（句 2 -> 句 5），knowledge 允许最多 ±3 句
            return {"start_ms": 3000, "end_ms": 17500, "reason": "补全论证"}

    kept, disc, _ = review_candidates([c], tr, _L(), live_type="knowledge", duration_range=(1000, 60000))
    assert len(kept) == 1 and disc == [] and kept[0]["end_ms"] == 17500


# ---------- 4. 文本级废话精剪 + TimelineSpec ----------

def test_rough_cut_protects_quote_and_ratio():
    tokens = ["其实", "今天", "谢谢", "大哥", "送的", "礼物", "核心", "真相", "在于", "认知"]
    words = [Word(t, i * 500, i * 500 + 450) for i, t in enumerate(tokens)]

    class _CutLLM:
        name = "c"
        def available(self, ctx): return True, ""
        def chat_json(self, s, u, schema):
            return {
                "cuts": [
                    {"start_idx": 2, "end_idx": 5, "reason": "感谢礼物歪楼"},  # 2000ms (40% > 35% -> 试试先切短的)
                    {"start_idx": 6, "end_idx": 8, "reason": "误切金句"},     # 命中 quote 必须拒绝
                ]
            }

    cuts, receipt = detect_redundant_clauses(
        words, 0, 10_000, quote="核心真相", llm=_CutLLM(), max_cut_ratio=0.35
    )
    assert len(cuts) == 1 and cuts[0].start_ms == 1000 and cuts[0].end_ms == 2950
    assert any("核心金句" in r["why"] for r in receipt["rejected"])


def test_build_timeline_punch_in_and_skip_near_start():
    tl = build_timeline(
        "src.mp4", 0, 20_000, [(4000, 5000), (10000, 11000)],
        cold_open=(15000, 17500), punch_in_zoom=True,
        intro_asset=("intro.mp4", 1500), outro_asset=("outro.mp4", 2500),
    )
    kinds = [b.kind for b in tl.blocks]
    assert kinds == ["intro_asset", "cold_open", "body", "body", "body", "outro_asset"]
    body_zooms = [b.zoom for b in tl.blocks if b.kind == "body"]
    assert body_zooms == [1.0, 1.14, 1.0]  # 跳剪交替微推镜

    # 暴论就在前 5s 内时自动跳过前置
    tl2 = build_timeline("src.mp4", 0, 20_000, [], cold_open=(1000, 3000), skip_near_start_cold_open=True)
    assert all(b.kind != "cold_open" for b in tl2.blocks)


# ---------- 5. 真实 FFmpeg 集成：微推镜 + acrossfade + 转场音效 + 片头片尾 + BGM 闪避 + KenBurns ----------

@pytestmark_media
def test_ffmpeg_render_full_optimization_stack(tmp_path):
    src = make_lavfi_fixture(tmp_path / "src.mp4", seconds=12)
    intro = make_lavfi_fixture(tmp_path / "intro.mp4", seconds=1)
    # 合成 5 秒 BGM 音频
    bgm = tmp_path / "bgm.wav"
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=220:duration=5", str(bgm)],
        check=True,
    )
    words = tuple(Word(ch, 2000 + i * 300, 2000 + (i + 1) * 300) for i, ch in enumerate("其实认知升级决定成长上限啊"))
    p = RenderPlan(
        clip=ClipPlan("c_opt", 2000, 8000, "认知升级才是核心", "认知升级"),
        platform="douyin",
        portrait=True,
        subtitles=True,
        out_path=str(tmp_path / "final_opt.mp4"),
        source_path=str(src),
        words=words,
        cuts=((4000, 4800),),
        cold_open=(6000, 7200),
        cold_open_sfx="whoosh",
        punch_in_zoom=True,
        crossfade_ms=18,
        framing_mode="smart_face",
        intro_video=str(intro),
        dynamic_outro={"summary": "认知升级决定上限", "question": "你认同吗？", "cta": "点个关注", "duration_s": 2.0},
        bgm_path=str(bgm),
        bgm_volume=0.12,
    )
    art = FfmpegRenderer().render(p, lambda ev: None)
    assert Path(art.file_path).is_file() and art.size_bytes > 5000
    assert art.meta["editlist"]["punch_in_zoom"] is True
    assert art.meta["editlist"]["cold_open_sfx"] == "whoosh"
    assert art.meta["editlist"]["crossfade_ms"] == 18
    assert art.meta["branding"]["intro_video"] == str(intro)
    assert art.meta["branding"]["dynamic_outro"] is True
    assert art.meta["branding"]["bgm_ducking"] is True
    # 总时长 ≈ 1s(intro) + 1.2s(cold_open) + 5.2s(body) + 2.0s(outro) ≈ 9.4s
    assert 8.8 <= art.meta["selfcheck"]["duration_s"] <= 10.0


@pytestmark_media
def test_ffmpeg_ken_burns_image_hook_and_brand_kit(tmp_path):
    src = make_lavfi_fixture(tmp_path / "src.mp4", seconds=8)
    img = tmp_path / "hook.png"
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "color=c=0x223344:s=640x360:d=1", "-frames:v", "1", str(img)],
        check=True,
    )
    p = RenderPlan(
        clip=ClipPlan("c_kb", 1000, 5000, "标题", "金句"),
        platform="douyin", portrait=False, subtitles=False,
        out_path=str(tmp_path / "kb.mp4"), source_path=str(src),
        broll_image=str(img), ken_burns_broll=True,
    )
    art = FfmpegRenderer().render(p, lambda ev: None)
    assert Path(art.file_path).is_file()
    assert abs(art.meta["selfcheck"]["duration_s"] - 6.0) <= 0.35

    # 动态片尾独立生成 & mood BGM 解析
    outro = generate_dynamic_outro(tmp_path / "cta.mp4", width=640, height=360, duration_s=1.5, summary="总结")
    assert outro.is_file() and outro.stat().st_size > 1000
    mood_dir = tmp_path / "bgm" / "bold"
    mood_dir.mkdir(parents=True)
    track_f = mood_dir / "epic.mp3"
    track_f.write_bytes(b"fake")
    assert resolve_mood_bgm("bold", bgm_dir=tmp_path / "bgm") == str(track_f)
    assert "crop=1080:1920" in portrait_crop_filter(1080, 1920, 0.35)


# ---------- 6. 纯本地多轨剪映草稿导出 + API ----------

def test_local_jianying_multitrack_draft_and_api(tmp_path):
    tl = build_timeline(
        str(tmp_path / "src.mp4"), 0, 15_000, [(5000, 6000)],
        cold_open=(11000, 13000), cold_open_sfx="whoosh", punch_in_zoom=True,
        intro_asset=(str(tmp_path / "intro.mp4"), 1000),
        outro_asset=(str(tmp_path / "outro.mp4"), 2000),
    )
    receipt = export_timeline_to_jianying(
        tmp_path / "jy_draft",
        draft_name="知识口播测试",
        timeline=tl,
        captions=[{"text": "第一句", "start_ms": 1000, "end_ms": 3000}],
        hook_text="90%的人第一步就错了",
        bgm_path=str(tmp_path / "bgm.mp3"),
    )
    content = json.loads(Path(receipt["content_path"]).read_text(encoding="utf-8"))
    meta = json.loads(Path(receipt["meta_path"]).read_text(encoding="utf-8"))
    assert meta["draft_name"] == "知识口播测试"
    tracks = {t["name"]: t["segments"] for t in content["tracks"]}
    assert len(tracks["main_video"]) == 5
    assert len(tracks["subtitles"]) == 1
    assert len(tracks["hook_titles"]) == 1
    assert len(tracks["transition_sfx"]) == 1
    assert len(tracks["mood_bgm"]) == 1
    # 校验跳剪微推镜缩放写入 clip.scale
    scales = [seg["clip"]["scale"]["x"] for seg in tracks["main_video"]]
    assert 1.14 in scales and 1.08 in scales

    # API 端到端测试 POST /studio/projects/{pid}/draft/local
    db = create_engine(f"sqlite:///{(tmp_path / 'jy.db').as_posix()}")
    Base.metadata.create_all(db)
    sf = sessionmaker(db)
    try:
        with sf.begin() as s:
            m = StudioMaterial(source_type="local_file", source_uri="a.mp4", file_path=str(tmp_path / "a.mp4"), fingerprint="f", duration_ms=20000)
            s.add(m)
            s.flush()
            proj = StudioProject(material_id=m.id, name="p", live_type="knowledge", profile="cpu-cloud")
            s.add(proj)
            s.flush()
            c1 = StudioCandidate(
                project_id=proj.id, layer="clips1", start_ms=0, end_ms=10000,
                title="口播切片", quote="核心", adopted=True, created_by="user:u1",
            )
            s.add(c1)
            pid = proj.id
        settings = load_settings(PROFILES, "cpu-cloud", data_dir=tmp_path)
        ctx = EngineContext("cpu-cloud", tmp_path, tmp_path, False)
        with TestClient(create_app(settings, ctx, sf)) as client:
            resp = client.post(f"/studio/projects/{pid}/draft/local", json={"portrait": True})
            assert resp.status_code == 200
            body = resp.json()
            assert body["zero_docker"] is True and len(body["drafts"]) == 1
            assert Path(body["drafts"][0]["content_path"]).is_file()
    finally:
        db.dispose()


# ---------- 7. Batch 2：GPU 编码探针 / 秒级草稿预览 / LLM 配置 API ----------

def test_encoder_probe_forced_software_and_codec_args(monkeypatch):
    from studio.engines.encoder_probe import SOFTWARE, choose_encoder, mark_broken, reset_probe, video_codec_args

    reset_probe()
    monkeypatch.setenv("SLICE_STUDIO_VIDEO_ENCODER", "x264")
    assert choose_encoder() == SOFTWARE
    assert "-c:v" in video_codec_args("h264_nvenc") and "h264_nvenc" in video_codec_args("h264_nvenc")
    mark_broken("h264_nvenc")
    reset_probe()


@pytestmark_media
def test_ffmpeg_draft_fast_preview_and_final_encoder_meta(tmp_path, monkeypatch):
    monkeypatch.setenv("SLICE_STUDIO_VIDEO_ENCODER", "x264")
    src = make_lavfi_fixture(tmp_path / "src.mp4", seconds=8)
    draft_plan = RenderPlan(
        clip=ClipPlan("c_draft", 1000, 5000, "草稿", "草稿"),
        platform="douyin", portrait=False, subtitles=False,
        out_path=str(tmp_path / "draft.mp4"), source_path=str(src),
        render_quality="draft",
    )
    art = FfmpegRenderer().render(draft_plan, lambda ev: None)
    assert Path(art.file_path).is_file()
    assert art.meta["render_quality"] == "draft"
    assert art.meta["encoder"] == "stream_copy"

    final_plan = RenderPlan(
        clip=ClipPlan("c_final", 1000, 5000, "精渲", "精渲"),
        platform="douyin", portrait=False, subtitles=False,
        out_path=str(tmp_path / "final.mp4"), source_path=str(src),
        render_quality="final",
    )
    art2 = FfmpegRenderer().render(final_plan, lambda ev: None)
    assert art2.meta["render_quality"] == "final"
    assert art2.meta["encoder"] == "libx264"
    assert art2.meta["encoder_fallback"] is False


def test_llm_settings_api_persistence_and_masking(tmp_path):
    db = create_engine(f"sqlite:///{(tmp_path / 'llm.db').as_posix()}")
    Base.metadata.create_all(db)
    sf = sessionmaker(db)
    try:
        settings = load_settings(PROFILES, "cpu-cloud", data_dir=tmp_path)
        ctx = EngineContext("cpu-cloud", tmp_path, tmp_path, False)
        with TestClient(create_app(settings, ctx, sf)) as client:
            r0 = client.get("/studio/settings/llm")
            assert r0.status_code == 200 and r0.json()["has_api_key"] is False

            r1 = client.post(
                "/studio/settings/llm",
                json={
                    "provider": "openai_compat",
                    "base_url": "https://api.deepseek.com/v1",
                    "model": "deepseek-chat",
                    "api_key": "sk-secret-12345678",
                },
            )
            assert r1.status_code == 200
            body1 = r1.json()
            assert body1["has_api_key"] is True
            assert "secret-1234" not in body1["api_key_masked"]
            assert body1["api_key_masked"].startswith("sk-s") and body1["api_key_masked"].endswith("5678")
            # 运行时 ctx.env 同步更新，不需重启服务
            assert ctx.env["SLICE_STUDIO_LLM_MODEL"] == "deepseek-chat"
            assert ctx.env["SLICE_STUDIO_LLM_API_KEY"] == "sk-secret-12345678"

            # 不传 api_key 仅改 model 时保留已有密钥
            r2 = client.post(
                "/studio/settings/llm",
                json={"provider": "openai_compat", "model": "qwen-plus"},
            )
            assert r2.status_code == 200 and r2.json()["has_api_key"] is True
            assert ctx.env["SLICE_STUDIO_LLM_MODEL"] == "qwen-plus"
            assert ctx.env["SLICE_STUDIO_LLM_API_KEY"] == "sk-secret-12345678"
    finally:
        db.dispose()


# ---------- 8. Batch 3：视觉九宫格 / Silero VAD 保护 / qa_compress + 4x 变速 + 关键词字幕 / 权重校准 ----------

@pytestmark_media
def test_visual_contact_sheet_and_signal_extract(tmp_path):
    from studio.engines.base import MaterialRef
    from studio.engines.signals_visual import VisualSignal, build_contact_sheet, review_contact_sheet_vlm, score_opening_visual

    src = make_lavfi_fixture(tmp_path / "vis.mp4", seconds=8)
    sheet = build_contact_sheet(src, 0.5, 7.5, tmp_path / "grid.jpg", peak_s=4.0)
    assert sheet.is_file() and sheet.stat().st_size > 5000
    vis = score_opening_visual(src, 0.5, 7.5)
    assert 0.0 <= vis["visual_entry_score"] <= 100.0
    vlm = review_contact_sheet_vlm(
        sheet,
        lambda p, prompt: {"has_expressive_face": True, "visual_hook_score": 8.5, "suggested_entry_shift_ms": 300},
    )
    assert vlm["has_expressive_face"] is True and vlm["visual_hook_score"] == 8.5
    track = VisualSignal().extract(MaterialRef("m1", str(src), "fp", 8000), lambda ev: None)
    assert "visual_motion" in track.series and len(track.series["visual_motion"]) == 2


@pytestmark_media
def test_qa_compress_4x_speedup_and_keyword_pop_render(tmp_path, monkeypatch):
    monkeypatch.setenv("SLICE_STUDIO_VIDEO_ENCODER", "x264")
    src = make_lavfi_fixture(tmp_path / "qa.mp4", seconds=12)
    words = tuple(Word(ch, 1000 + i * 300, 1000 + (i + 1) * 300) for i, ch in enumerate("核心在于认知升级第一步"))
    p = RenderPlan(
        clip=ClipPlan("c_qa", 1000, 10000, "问答压缩", "认知升级"),
        platform="douyin", portrait=False, subtitles=True,
        out_path=str(tmp_path / "qa_out.mp4"), source_path=str(src), words=words,
        body_spans=((1000, 4000), (6000, 10000)),   # 3s + 4s = 7s（挖掉中间 2s 闲聊）
        speedup_spans=((7000, 8600, 4.0),),         # 1.6s -> 0.4s（再省 1.2s => 总 5.8s）
        highlight_keywords=("认知升级",),
    )
    art = FfmpegRenderer().render(p, lambda ev: None)
    assert Path(art.file_path).is_file()
    assert abs(art.meta["selfcheck"]["duration_s"] - 5.8) <= 0.3
    ass = Path(art.file_path).with_name("subs_c_qa.ass").read_text(encoding="utf-8")
    assert r"\fscx118" in ass


def test_silero_quote_leadup_and_weight_calibrator():
    from studio.engines.vad_silero import protect_quote_leadup
    from studio.feedback.calibrator import suggest_weights
    from studio.pipeline.editlist import Cut

    cuts = [Cut(4000, 4950, "breath", "静音")]
    protected = protect_quote_leadup(cuts, quote_start_ms=5000)
    assert protected[0].end_ms <= 4780 and "蓄力保护" in protected[0].reason

    # 样本不足拒绝校准
    assert suggest_weights([{"features": {}, "label": 1.0}] * 5)["ready"] is False
    # 足够样本给出正相关权重建议
    samples = [
        {"features": {"hook": 9 if i % 2 == 0 else 2, "value": 8 if i % 2 == 0 else 3, "flow": 7, "trend": 6, "opening_density": 85 if i % 2 == 0 else 40, "resonance_bonus": 4 if i % 2 == 0 else 0}, "label": 1.0 if i % 2 == 0 else 0.0}
        for i in range(24)
    ]
    res = suggest_weights(samples)
    assert res["ready"] is True and res["fit_correlation"] > 0.9
    assert abs(sum(res["suggested_weights"].values()) - 1.0) < 0.01
