"""Local, human-selected video cuts. No download, analysis or provider jobs."""

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from backend.core.database import get_db
from backend.services.studio.manual_clip import ManualRange, append_cut, import_cut

router = APIRouter()


def _run(action, *args):
    from backend.api.v1.studio import call

    try:
        return call(action, *args)
    except (OSError, SQLAlchemyError):
        # Don't leak server paths or database details into the desktop UI.
        raise HTTPException(503, "无法保存项目状态，请检查磁盘空间和目录权限后重试；原素材与已有成片已保留") from None


@router.post("/manual/import")
def import_local_clip(
    video: UploadFile = File(...),
    start: str = Form(..., max_length=32),
    end: str = Form(..., max_length=32),
    title: str = Form("", max_length=200),
    idempotency_key: str | None = Form(None, pattern=r"^[a-zA-Z0-9_-]{1,100}$"),
    db: Session = Depends(get_db),
):
    """Stage and probe in FastAPI's worker pool. Never schedule an automatic import."""
    try:
        selection = ManualRange(start=float(start), end=float(end), title=title, idempotency_key=idempotency_key)
    except ValueError:
        raise HTTPException(422, "镜头起止无效，每段至少 0.1 秒") from None
    return _run(import_cut, db, video.file, video.filename or "", selection)


@router.post("/{project_id}/manual/drafts")
def create_manual_clip(project_id: str, body: ManualRange, db: Session = Depends(get_db)):
    """Append one independent draft; never adopt, replace or render a candidate."""
    return _run(append_cut, db, project_id, body)
