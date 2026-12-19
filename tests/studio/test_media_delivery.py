"""Review-time cuts, dialogue, editorial hook and mandatory AI marks stay independent."""
import json
import subprocess
from pathlib import Path

import pytest

from studio.engines.base import ClipPlan, RenderPlan, Word
from studio.engines.render_ffmpeg import FfmpegRenderer, build_ass, build_ass_segments, snap_to_words
from studio.media import ffmpeg_available
from studio.pipeline.editlist import Segment


def test_autosnap_never_turns_middle_of_silence_into_other_material():
    sparse = (Word("A", 0, 500), Word("B", 8500, 9000))
    assert snap_to_words(4000, 6000, sparse)[:2] == (4000, 6000)
    assert snap_to_words(201, 485, sparse)[:2] == (201, 485)  # all or nothing
    assert snap_to_words(200, 485, sparse)[:2] == (0, 500)


@pytest.mark.parametrize("segmented", [False, True])
def test_neither_highlight_nor_context_leaks_across_silent_pause(segmented):
    ws = [Word("FIRST", 0, 500), Word("LATER", 8500, 9000)]
    ass = (build_ass_segments([Segment(0, 9000, "body")], ws, portrait=False)
           if segmented else build_ass(ws, 0, 9000, portrait=False))
    rows = [row for row in ass.splitlines() if row.startswith("Dialogue:")]
    assert len(rows) == 2
    assert "0:00:00.00,0:00:00.50" in rows[0] and "LATER" not in rows[0]
    assert "0:00:08.50,0:00:09.00" in rows[1] and "FIRST" not in rows[1]


@pytest.fixture
def marked_media(tmp_path):
    if not ffmpeg_available():
        pytest.skip("ffmpeg/ffprobe unavailable")
    src = tmp_path / "markers.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                    "color=c=red:s=320x180:r=25:d=9,drawbox=color=blue:t=fill:enable='between(t,4,5.999)'",
                    "-f", "lavfi", "-i", "sine=frequency=440:duration=9", "-c:v", "libx264",
                    "-c:a", "aac", "-pix_fmt", "yuv420p", str(src)], check=True)
    return src


def test_approved_middle_interval_is_real_blue_footage_not_auto_expanded(marked_media, tmp_path):
    plan = RenderPlan(ClipPlan("middle", 4000, 6000, "t", "q"), "bilibili", False,
                      True, str(tmp_path / "cut.mp4"), source_path=str(marked_media),
                      words=(Word("first", 0, 500), Word("late", 8500, 9000)),
                      hook_overlay={"text": "HOOK", "duration_s": 0.5})
    art = FfmpegRenderer().render(plan, lambda _: None)
    assert (art.meta["start_ms"], art.meta["end_ms"]) == (4000, 6000)
    assert art.meta["snap"]["snapped"] is False and art.meta["subtitles"] is None
    assert any(d["type"] == "no_dialogue_captions" for d in art.meta["selfcheck"]["defects"])
    stream = subprocess.check_output(["ffprobe", "-v", "error", "-select_streams", "v:0",
                                      "-show_entries", "stream=duration,nb_frames", "-of", "json", art.file_path])
    info = json.loads(stream)["streams"][0]
    assert int(info["nb_frames"]) == 50 and abs(float(info["duration"]) - 2) <= 1/25
    rgb = subprocess.check_output(["ffmpeg", "-v", "error", "-ss", "1", "-i", art.file_path,
                                   "-vf", "scale=1:1", "-vframes", "1",
                                   "-pix_fmt", "rgb24", "-f", "rawvideo", "-"])
    assert rgb[2] > 220 and rgb[0] < 30


@pytest.mark.parametrize("use_segments,with_audio", [(False, False), (True, True)])
def test_disabled_dialogue_keeps_only_requested_layers(marked_media, tmp_path, use_segments, with_audio):
    audio = tmp_path / "tone.wav"
    if with_audio:
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                        "sine=frequency=220:duration=0.7", str(audio)], check=True)
    clip = ClipPlan("layers", 4000, 6000, "t", "q")
    plan = RenderPlan(clip, "bilibili", False, False, str(tmp_path / "layers.mp4"),
                      source_path=str(marked_media), words=(Word("VISMARK", 4000, 5000),),
                      hook_overlay={"text": "INTRO", "duration_s": .4},
                      cuts=((5100, 5300),) if use_segments else (),
                      hook_audio=str(audio) if with_audio else None)
    a = FfmpegRenderer().render(plan, lambda _: None)
    ass = Path(a.file_path).with_name("subs_layers.ass").read_text()
    assert "VISMARK" not in ass and "Dialogue: 0," not in ass
    assert "Dialogue: 1," in ass and "INTRO" in ass
    assert ("Dialogue: 2," in ass) == with_audio
    assert a.meta["hooks"]["aigc_labeled"] == with_audio
    assert not a.meta["body_caption_events"] and a.meta["subtitles"] is None
    assert not any(d["type"] == "no_dialogue_captions" for d in a.meta["selfcheck"]["defects"])


@pytest.mark.parametrize("portrait,canvas", [(True,(1080,1440)), (False,(320,180))])
def test_xhs_geometry_and_sentence_only_captions(marked_media, tmp_path, portrait, canvas):
    from studio.engines.base import Sentence
    clip = ClipPlan("xhs", 4000, 6000, "", "")
    p = RenderPlan(clip, "xhs", portrait, True, str(tmp_path / "xhs.mp4"),
                   source_path=str(marked_media),
                   sentence_captions=(Sentence("ORIGINAL SENTENCE", 4350, 5000),))
    art = FfmpegRenderer().render(p, lambda _: None)
    info = json.loads(subprocess.check_output(["ffprobe", "-v", "error", "-select_streams", "v:0",
                                               "-show_entries", "stream=width,height,sample_aspect_ratio",
                                               "-of", "json", art.file_path]))["streams"][0]
    assert (info["width"], info["height"]) == canvas
    assert info["sample_aspect_ratio"] == "1:1"
    assert (art.meta["video_width"], art.meta["video_height"]) == canvas
    assert art.meta["subtitles"] == "ass_sentence" and art.meta["body_caption_events"] == 1
    ass = Path(art.file_path).with_name("subs_xhs.ass").read_text()
    assert "0:00:00.35,0:00:01.00" in ass and "ORIGINAL SENTENCE" in ass
    assert r"{\c&H00FFFF&}" not in ass
    if portrait:
        assert "PlayResX: 1080" in ass and "PlayResY: 1440" in ass


def test_sentence_captions_cropped_and_remapped_to_edited_timeline():
    from studio.engines.base import Sentence
    seg = [Segment(4000,4600,"cold_open"), Segment(2000,5000,"body")]
    text = build_ass_segments(seg, (), portrait=False, time_offset_ms=500,
                              sentences=(Sentence("line",3500,4500),))
    rows = [row for row in text.splitlines() if row.startswith("Dialogue:")]
    assert len(rows) == 2
    assert "0:00:00.50,0:00:01.00" in rows[0]
    assert "0:00:02.60,0:00:03.60" in rows[1]
