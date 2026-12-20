"""Brand Kit: custom intro/outro asset conform + dynamic CTA outro card generator + mood BGM resolver.

Supports:
1. Custom user intro/outro MP4 assets (aligned to target canvas/fps/audio).
2. Dynamic CTA outro video generated per-clip via FFmpeg + ASS card
   (core takeaway summary + discussion question + CTA line + soft chime),
   avoiding repetitive template fingerprints.
3. Mood-based BGM resolution (`calm | serious | bold | warm | playful`).
"""
from __future__ import annotations

import subprocess
from dataclasses import dataclass
from pathlib import Path

_AUDIO_EXTS = (".mp3", ".wav", ".m4a", ".aac", ".flac", ".ogg")


@dataclass(frozen=True)
class BrandKitConfig:
    intro_video: str | None = None
    outro_video: str | None = None
    dynamic_outro_enabled: bool = False
    dynamic_outro_duration_s: float = 2.5
    outro_cta_text: str = "点赞收藏，评论区聊聊你的看法"
    bgm_path: str | None = None
    bgm_dir: str | None = None
    bgm_volume: float = 0.14


def _ass_escape(text: str) -> str:
    return (text or "").replace("\\", "").replace("{", "(").replace("}", ")").replace("\n", " ")


def _ass_filter_path(path: Path) -> str:
    return str(path).replace("\\", "/").replace(":", "\\\\:")


def _ass_time(ms: int) -> str:
    cs = max(0, ms) // 10
    h, rem = divmod(cs, 360000)
    m, rem = divmod(rem, 6000)
    s, c = divmod(rem, 100)
    return f"{h}:{m:02d}:{s:02d}.{c:02d}"


def resolve_mood_bgm(
    mood: str | None,
    *,
    bgm_path: str | None = None,
    bgm_dir: str | Path | None = None,
) -> str | None:
    """Resolve explicit BGM file or pick a track matching mood from bgm_dir."""
    if bgm_path and Path(bgm_path).is_file():
        return str(bgm_path)
    if not bgm_dir:
        return None
    root = Path(bgm_dir)
    if not root.is_dir():
        return None
    candidates: list[Path] = []
    if mood:
        mood_dir = root / mood.strip().lower()
        if mood_dir.is_dir():
            candidates = sorted(p for p in mood_dir.iterdir() if p.is_file() and p.suffix.lower() in _AUDIO_EXTS)
    if not candidates:
        candidates = sorted(p for p in root.iterdir() if p.is_file() and p.suffix.lower() in _AUDIO_EXTS)
    return str(candidates[0]) if candidates else None


def generate_dynamic_outro(
    out_path: str | Path,
    *,
    width: int,
    height: int,
    fps: float = 25.0,
    duration_s: float = 2.5,
    summary: str = "",
    question: str = "",
    cta: str = "点赞收藏，评论区聊聊你的看法",
) -> Path:
    """Generate a tailored CTA outro MP4 with soft chime and crisp ASS typography."""
    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    dur_s = max(1.2, min(6.0, float(duration_s)))
    dur_ms = int(dur_s * 1000)
    portrait = height > width
    title_size = 68 if portrait else 60
    sub_size = 46 if portrait else 42
    cta_size = 40 if portrait else 36

    ass_lines = [
        "[Script Info]",
        "ScriptType: v4.00+",
        f"PlayResX: {width}",
        f"PlayResY: {height}",
        "WrapStyle: 0",
        "",
        "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding",
        f"Style: Summary,Microsoft YaHei,{title_size},&H00FFFFFF,&H0000FFFF,&H00000000,&H80000000,-1,0,0,0,100,100,0,0,1,2,0,5,80,80,0,1",
        f"Style: Question,Microsoft YaHei,{sub_size},&H0066E5FF,&H0000FFFF,&H00000000,&H80000000,-1,0,0,0,100,100,0,0,1,2,0,5,80,80,0,1",
        f"Style: CTA,Microsoft YaHei,{cta_size},&H00CCCCCC,&H0000FFFF,&H00000000,&H80000000,0,0,0,0,100,100,0,0,1,1,0,2,80,80,{int(height * 0.14)},1",
        "",
        "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
    ]
    end_t = _ass_time(dur_ms)
    if summary:
        ass_lines.append(
            f"Dialogue: 0,0:00:00.00,{end_t},Summary,,0,0,0,,{{\\fad(250,250)\\pos({width // 2},{int(height * 0.40)})}}{_ass_escape(summary[:32])}"
        )
    if question:
        ass_lines.append(
            f"Dialogue: 0,0:00:00.15,{end_t},Question,,0,0,0,,{{\\fad(250,250)\\pos({width // 2},{int(height * 0.56)})}}{_ass_escape(question[:36])}"
        )
    if cta:
        ass_lines.append(
            f"Dialogue: 0,0:00:00.25,{end_t},CTA,,0,0,0,,{{\\fad(250,250)}}{_ass_escape(cta[:36])}"
        )

    ass_file = out.with_suffix(".ass")
    ass_file.write_text("\n".join(ass_lines) + "\n", encoding="utf-8")

    # Dark editorial background + soft harmonic chime audio
    r = subprocess.run(
        [
            "ffmpeg", "-nostdin", "-y", "-v", "error",
            "-f", "lavfi", "-i", f"color=c=0x10131A:s={width}x{height}:r={fps:.3f}:d={dur_s:.3f}",
            "-f", "lavfi", "-i", f"sine=frequency=523.25:sample_rate=44100:duration={dur_s:.3f}",
            "-vf", f"ass={_ass_filter_path(ass_file)}",
            "-af", f"volume=0.10,afade=t=in:st=0:d=0.08,afade=t=out:st={max(0.1, dur_s - 0.6):.3f}:d=0.6,aformat=channel_layouts=stereo",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "192k", "-ar", "44100", "-ac", "2",
            "-movflags", "+faststart",
            str(out),
        ],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    if r.returncode != 0 or not out.is_file():
        raise RuntimeError(f"动态片尾生成失败: {r.stderr[-400:]}")
    return out
