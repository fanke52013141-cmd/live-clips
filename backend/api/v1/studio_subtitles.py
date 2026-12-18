"""Review, confirm, restore and download the project-local subtitle track."""
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Response
from pydantic import BaseModel, ConfigDict, Field, StrictStr
from sqlalchemy.orm import Session

from backend.core.database import get_db
from backend.services.studio import subtitle_revision

router = APIRouter()
CueText = Annotated[StrictStr, Field(min_length=1, max_length=subtitle_revision.MAX_TEXT)]


class Revision(BaseModel):
    model_config = ConfigDict(extra='forbid')
    revision: str = Field(pattern=r'^[a-f0-9]{64}\.[a-f0-9]{64}$')


class Confirm(Revision):
    changes: dict[int, CueText] = Field(min_length=1, max_length=20_000)


@router.get('/{project_id}/subtitle-revision')
def read(project_id: str, response: Response, db: Session = Depends(get_db)):
    from .studio import call, project_or_404

    project_or_404(project_id, db)
    response.headers['Cache-Control'] = 'no-store'
    return call(subtitle_revision.editor, project_id)


@router.put('/{project_id}/subtitle-revision')
def confirm(project_id: str, body: Confirm, db: Session = Depends(get_db)):
    from .studio import call, project_or_404

    project_or_404(project_id, db)
    return call(subtitle_revision.confirm, project_id, body.revision, body.changes)


@router.post('/{project_id}/subtitle-revision/restore')
def restore(project_id: str, body: Revision, db: Session = Depends(get_db)):
    from .studio import call, project_or_404

    project_or_404(project_id, db)
    return call(subtitle_revision.confirm, project_id, body.revision, {}, restore=True)


@router.get('/{project_id}/subtitle-revision/srt')
def export_srt(project_id: str, draft_id: str | None = Query(default=None, max_length=100),
               revision: str | None = Query(default=None, pattern=r'^[a-f0-9]{64}\.[a-f0-9]{64}$'),
               db: Session = Depends(get_db)):
    from .studio import call, project_or_404

    project_or_404(project_id, db)
    body = call(subtitle_revision.srt, project_id, draft_id, revision=revision)
    name = 'clip-subtitles.srt' if draft_id else 'project-subtitles.srt'
    return Response(body, media_type='application/x-subrip; charset=utf-8', headers={
        'Content-Disposition': f'attachment; filename="{name}"',
        'Cache-Control': 'no-store',
    })
