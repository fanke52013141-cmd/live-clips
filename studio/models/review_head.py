"""有效人工审核指针；不修改旧候选或丢弃历史行。"""

from sqlalchemy import ForeignKey, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from studio.models.base import Base


class StudioReviewHead(Base):
    __tablename__ = "studio_review_head"

    source_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("studio_candidate.id"), primary_key=True,
    )
    candidate_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("studio_candidate.id"), nullable=False,
    )
    # 文案改动只影响发布包；像素/时间轴/采纳状态变动也使视频失效。
    revision: Mapped[int] = mapped_column(Integer, nullable=False)
    media_revision: Mapped[int] = mapped_column(Integer, nullable=False)
