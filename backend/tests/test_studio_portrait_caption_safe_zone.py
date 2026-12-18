"""Real SRT glyph placement for ordinary Studio portrait exports."""
import shutil
import subprocess

import pytest

from backend.services.publish_export import ExportRequest, _build_filter, resolve_cjk_font


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg unavailable")
def test_studio_portrait_srt_avoids_short_video_ui_zone(tmp_path):
    width, height = 360, 640
    # Deliberately use the same source/track/style in both paths and measure rendered glyphs.
    # This is Live Clips' conservative preview zone, not a certified platform-overlay template.
    srt = tmp_path / "source.srt"
    srt.write_text("1\n00:00:00,100 --> 00:00:00,900\nSAFETY CHECK FOR CAPTION POSITIONS\n", encoding="utf-8")

    def yellow_bbox(studio_safe_subtitles):
        req = ExportRequest("test", "c", layout="fit")
        graph, label = _build_filter(
            req, {"layout": "fit", "w": width, "h": height, "studio_safe_subtitles": studio_safe_subtitles},
            srt, None, resolve_cjk_font(), "accent",
        )
        raw = subprocess.check_output([
            "ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i",
            f"color=c=black:s={width}x{height}:r=10:d=1", "-filter_complex", graph,
            "-map", f"[{label}]", "-ss", "0.5", "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "rgb24", "-",
        ])
        pts = [n for n in range(width * height) if raw[n * 3] > 170 and raw[n * 3 + 1] > 145 and raw[n * 3 + 2] < 120]
        assert len(pts) > 80  # failed/no-font renders must not pass a vacuous bound
        return min(n % width for n in pts), max(n % width for n in pts), max(n // width for n in pts)

    _, _, legacy_bottom = yellow_bbox(False)
    safe_left, safe_right, safe_bottom = yellow_bbox(True)
    assert legacy_bottom > height * .85
    assert safe_bottom <= height * .82
    assert width * .04 <= safe_left < safe_right <= width * .86
