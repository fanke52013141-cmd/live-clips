"""Add the current review pointer without rewriting previous decisions."""

import sqlalchemy as sa
from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "studio_review_head",
        sa.Column("source_id", sa.String(36), sa.ForeignKey("studio_candidate.id"), primary_key=True),
        sa.Column("candidate_id", sa.String(36), sa.ForeignKey("studio_candidate.id"), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("media_revision", sa.Integer(), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("studio_review_head")
