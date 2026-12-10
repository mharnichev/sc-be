from __future__ import annotations

from datetime import datetime

from sqlalchemy import Boolean, DateTime, Index, Integer, String, desc, func, text
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class SiteRedirect(Base):
    __tablename__ = "site_redirects"
    __table_args__ = (
        Index("uq_site_redirects_source_path", "source_path", unique=True),
        Index(
            "ix_site_redirects_target",
            "target_kind",
            "target_id",
            postgresql_where=text("target_id IS NOT NULL"),
        ),
        Index("ix_site_redirects_created", desc("created_at"), desc("id")),
        Index(
            "ix_site_redirects_section_created",
            "section",
            desc("created_at"),
            desc("id"),
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    section: Mapped[str] = mapped_column(String(16), nullable=False)
    source_path: Mapped[str] = mapped_column(String(500), nullable=False)
    origin: Mapped[str] = mapped_column(String(16), nullable=False)
    target_kind: Mapped[str] = mapped_column(String(16), nullable=False)
    target_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    static_target_path: Mapped[str | None] = mapped_column(String(500), nullable=True)
    last_target_path: Mapped[str | None] = mapped_column(String(500), nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("true"))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
