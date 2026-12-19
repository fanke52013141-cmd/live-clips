"""Bind each project to the exact shared transcript revision, without copying JSON."""

import sqlalchemy as sa
from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "studio_project_transcript",
        sa.Column("project_id", sa.String(36), sa.ForeignKey("studio_project.id"), primary_key=True),
        sa.Column("transcript_id", sa.String(36), sa.ForeignKey("studio_transcript.id"), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("studio_project_transcript")
