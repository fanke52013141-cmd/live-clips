"""Turn a local source range into a normal editable Studio draft, without running AI."""

import hashlib
import json
import math
import shutil
import subprocess
import tempfile
import uuid
from pathlib import Path
from typing import BinaryIO

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from backend.core.failure_codes import UserFacingError
from backend.models.project import Project, ProjectStatus
from backend.services.studio import jobs, preflight, store
from backend.services.studio.models import Draft, Scene
from backend.utils.ffmpeg_utils import get_ffmpeg_path, get_ffprobe_path

VIDEO_EXTENSIONS = {".mp4", ".mov", ".mkv", ".webm", ".avi"}
# A renamed playlist must never cause ffprobe/ffmpeg to fetch anything.
_INPUT_FLAGS = ["-protocol_whitelist", "file", "-format_whitelist", "mov,mp4,m4a,3gp,3g2,mj2,matroska,webm,avi"]
_BAD_MEDIA = "无法读取视频画面，请选择带有可播放画面的视频文件"
_REUSED_KEY = "这次操作已用于另一个片段，请重新选择"


class ManualRange(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    start: float = Field(ge=0, strict=True)
    end: float = Field(gt=0, strict=True)
    title: str = Field(default="", max_length=200)
    idempotency_key: str | None = Field(default=None, pattern=r"^[a-zA-Z0-9_-]{1,100}$")

    def check(self):
        if self.end - self.start < 0.1 - 1e-9:
            raise UserFacingError("镜头起止无效，每段至少 0.1 秒")
        if self.end - self.start > 1800:
            raise UserFacingError("单条成片不能超过 30 分钟")

    def signature(self, source_digest=""):
        data = [self.start, self.end, self.title.strip(), source_digest]
        return hashlib.sha256(json.dumps(data).encode()).hexdigest()


def _probe_video(path: Path, selection: ManualRange):
    """Classify the video stream, not the potentially longer audio/container.

    Reuse the shared ingestion rules for non-transcription sources. Neither ASR
    readiness nor the presence of speech, subtitles or an audio stream matters.
    """
    try:
        result = subprocess.run(
            [get_ffprobe_path(), "-v", "error", *_INPUT_FLAGS, "-show_entries",
             "stream=codec_type,width,height,duration:stream_disposition=attached_pic:format=duration",
             "-of", "json", str(path)],
            capture_output=True, timeout=30, check=True,
        )
        media = json.loads(result.stdout)
        streams = media["streams"]
        video = next(s for s in streams if s.get("codec_type") == "video")
        if (video.get("disposition", {}).get("attached_pic")
                or int(video.get("width", 0)) < 2 or int(video.get("height", 0)) < 2):
            raise ValueError()
        container = float(media["format"]["duration"])
        duration = min(container, float(video.get("duration", container)))
        if not math.isfinite(duration) or duration <= 0:
            raise ValueError()
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError, StopIteration):
        raise UserFacingError(_BAD_MEDIA) from None
    probe = preflight.probe_from_info(path, {
        "duration": duration, "width": video["width"], "height": video["height"],
        "audio": any(s.get("codec_type") == "audio" for s in streams),
    })
    failure = preflight.classify_source(probe, srt_available=False, subtitle_route=False)
    if failure:
        raise preflight.SourceRejected(failure)
    if selection.end > duration + 0.001:
        raise UserFacingError("镜头终点超出原视频时长")
    # A corrupt/truncated source can have a perfectly readable header. Confirm
    # there is a decodable frame at the actual in-point before storing a project.
    try:
        frame = subprocess.run(
            [get_ffmpeg_path(), "-nostdin", "-v", "error", *_INPUT_FLAGS, "-ss", str(selection.start),
             "-i", str(path), "-map", "0:v:0", "-frames:v", "1", "-vf", "scale=2:2",
             "-pix_fmt", "gray", "-f", "rawvideo", "-"],
            capture_output=True, timeout=30, check=True,
        )
        if not frame.stdout:
            raise ValueError()
    except (OSError, subprocess.SubprocessError, ValueError):
        raise UserFacingError(_BAD_MEDIA) from None
    return probe


def _store_cut(pid, selection, probe, *, initial=False):
    signature = selection.signature()
    key = selection.idempotency_key or signature
    did = uuid.uuid5(uuid.NAMESPACE_URL, f"studio/manual/{pid}/{key}").hex

    def add(state):
        # Commit the receipt and the draft in a single locked atomic JSON write.
        # Never restore an old snapshot if an editor saved changes after the POST.
        if initial:
            state["manual_clip"] = True
        receipts = state.setdefault("manual_edits", {})
        if did in receipts:
            if receipts[did] != signature:
                raise store.ConflictError(_REUSED_KEY)
            if not any(row["id"] == did for row in state["drafts"]):
                raise store.ConflictError("草稿已移除，请重新选择")
            return
        title = selection.title.strip() or f"{selection.start:g}s – {selection.end:g}s"
        draft = Draft(
            id=did, title=title, origin="manual_clip", subtitles=False,
            original_audio=bool(probe.audio), updated_at=store.now(),
            scenes=[Scene(id=uuid.uuid4().hex, label=title[:120], start=selection.start, end=selection.end)],
        )
        state["drafts"].append(draft.model_dump())
        receipts[did] = signature

    store.change(pid, add)
    return {"project_id": pid, "draft_id": did}


def _project_source(pid: str):
    root = store.directory(pid)
    if not root.is_dir():
        raise FileNotFoundError("项目中没有可用的原视频")
    # Never accept video_path from the API caller or trust an old DB path
    # that may belong to another project. The editor/exporter use jobs.source.
    path = jobs.source(pid)
    expected = root.parent.resolve() / pid / "raw"
    if (not path.is_file() or path.resolve().parent != expected
            or path.suffix.lower() not in VIDEO_EXTENSIONS):
        raise FileNotFoundError("项目中没有可用的原视频")
    return path


def append_cut(db: Session, pid: str, selection: ManualRange):
    from backend.services.studio.project_completion import sync_project_completion

    selection.check()
    if db.get(Project, pid) is None:
        raise FileNotFoundError("项目不存在")
    path = _project_source(pid)
    original = path.stat()
    probe = _probe_video(path, selection)
    with store.lock:
        # Do not hold the global store lock while probing/decoding.
        current = _project_source(pid).stat()
        if (original.st_ino != current.st_ino or original.st_size != current.st_size
                or original.st_mtime_ns != current.st_mtime_ns):
            raise store.ConflictError("原视频已更换，请重新选择")
        receipt = _store_cut(pid, selection, probe)
        sync_project_completion(pid, db)
        return receipt


def import_cut(db: Session, upload: BinaryIO, filename: str, selection: ManualRange):
    selection.check()
    name = Path(filename.replace("\\", "/")).name
    ext = Path(name).suffix.lower()
    if ext not in VIDEO_EXTENSIONS:
        raise UserFacingError("不支持的视频格式")
    folder = store.get_projects_directory().parent / "import-staging"
    folder.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="manual-", dir=folder) as temporary:
        staged = Path(temporary) / ("input" + ext)
        digest = hashlib.sha256()
        with staged.open("wb") as out:
            while chunk := upload.read(1024 * 1024):
                out.write(chunk)
                digest.update(chunk)
        if not staged.stat().st_size:
            raise UserFacingError("视频文件为空，请重新选择")
        probe = _probe_video(staged, selection)
        signature = selection.signature(digest.hexdigest())
        key = selection.idempotency_key or signature
        pid = str(uuid.uuid5(uuid.NAMESPACE_URL, f"studio/manual/import/{key}"))
        with store.lock:
            existing = db.get(Project, pid)
            if existing is not None:
                meta = existing.project_metadata or {}
                if not (existing.processing_config or {}).get("manual_clip") or meta.get("manual_signature") != signature:
                    raise store.ConflictError(_REUSED_KEY)
                _project_source(pid)
                did = meta.get("initial_draft")
                if not any(row["id"] == did for row in store.read(pid)["drafts"]):
                    raise store.ConflictError("草稿已移除，请重新选择")
                return {"project_id": pid, "draft_id": did}
            root = store.directory(pid)
            try:
                root.mkdir()  # exclusive: never replace an existing/unindexed project
            except FileExistsError:
                raise store.ConflictError("已有同名项目目录，请重新选择") from None
            try:
                source = root / "raw" / staged.name
                source.parent.mkdir()
                staged.replace(source)
                receipt = _store_cut(pid, selection, probe, initial=True)
                db.add(Project(
                    id=pid, name=selection.title.strip() or Path(name).stem[:200],
                    video_path=str(source), video_duration=round(probe.duration),
                    status=ProjectStatus.PENDING,
                    processing_config={"manual_clip": True, "studio_draft_count": 1, "brand_outro_enabled": False},
                    project_metadata={"manual_signature": signature, "initial_draft": receipt["draft_id"]},
                ))
                db.commit()
                return receipt
            except BaseException:
                db.rollback()
                # Only this operation's newly reserved, never-committed directory.
                shutil.rmtree(root, ignore_errors=True)
                raise
