from __future__ import annotations

from datetime import datetime

from sqlalchemy import Boolean, CheckConstraint, DateTime, Index, Integer, String, Text, UniqueConstraint, func, text
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base, TimestampMixin


class BlogEditorialPost(TimestampMixin, Base):
    __tablename__ = "blog_editorial_posts"
    __table_args__ = (
        UniqueConstraint("slug", name="uq_blog_editorial_posts_slug"),
        CheckConstraint("status IN ('draft', 'published')", name="ck_blog_editorial_posts_status"),
        Index("ix_blog_editorial_posts_status_published", "status", "published_at"),
        Index("ix_blog_editorial_posts_sitemap_updated", "sitemap_updated_at", postgresql_where=text("sitemap_updated_at IS NOT NULL")),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    slug: Mapped[str] = mapped_column(String(160), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="draft", server_default="draft")
    is_noindex: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")

    title_uk: Mapped[str] = mapped_column(String(255), nullable=False)
    title_en: Mapped[str | None] = mapped_column(String(255), nullable=True)
    summary_uk: Mapped[str | None] = mapped_column(Text, nullable=True)
    summary_en: Mapped[str | None] = mapped_column(Text, nullable=True)
    body_uk: Mapped[str | None] = mapped_column(Text, nullable=True)
    body_en: Mapped[str | None] = mapped_column(Text, nullable=True)
    seo_title_uk: Mapped[str | None] = mapped_column(String(255), nullable=True)
    seo_title_en: Mapped[str | None] = mapped_column(String(255), nullable=True)
    seo_description_uk: Mapped[str | None] = mapped_column(String(500), nullable=True)
    seo_description_en: Mapped[str | None] = mapped_column(String(500), nullable=True)
    cover_url: Mapped[str | None] = mapped_column(String(2048), nullable=True)
    cover_alt_uk: Mapped[str | None] = mapped_column(String(500), nullable=True)
    cover_alt_en: Mapped[str | None] = mapped_column(String(500), nullable=True)

    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    sitemap_updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    modified_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )
