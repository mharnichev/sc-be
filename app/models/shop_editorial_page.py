from __future__ import annotations

from datetime import date
from typing import Any

from sqlalchemy import Boolean, CheckConstraint, Date, Index, Integer, JSON, String, Text, UniqueConstraint, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base, TimestampMixin


class ShopEditorialPage(TimestampMixin, Base):
    __tablename__ = "shop_editorial_pages"
    __table_args__ = (
        UniqueConstraint("slug", name="uq_shop_editorial_pages_slug"),
        CheckConstraint("page_kind IN ('facet', 'campaign')", name="shop_editorial_kind"),
        CheckConstraint("publication_status IN ('draft', 'published')", name="shop_editorial_status"),
        CheckConstraint("slug ~ '^[a-z0-9]+(-[a-z0-9]+)*$'", name="shop_editorial_slug_safe"),
        CheckConstraint("ends_on IS NULL OR starts_on IS NULL OR ends_on >= starts_on", name="shop_editorial_date_order"),
        CheckConstraint("jsonb_typeof(filters_json) = 'object'", name="shop_editorial_filters_object"),
        Index("ix_shop_editorial_pages_status_updated", "publication_status", "updated_at"),
        Index("ix_shop_editorial_pages_schedule", "publish_on", "starts_on", "ends_on"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    page_kind: Mapped[str] = mapped_column(String(16), nullable=False)
    slug: Mapped[str] = mapped_column(String(120), nullable=False)
    title_uk: Mapped[str] = mapped_column(String(255), nullable=False)
    title_en: Mapped[str | None] = mapped_column(String(255), nullable=True)
    intro_uk: Mapped[str] = mapped_column(Text, nullable=False)
    intro_en: Mapped[str | None] = mapped_column(Text, nullable=True)
    content_uk: Mapped[str] = mapped_column(Text, nullable=False)
    content_en: Mapped[str | None] = mapped_column(Text, nullable=True)
    seo_title_uk: Mapped[str | None] = mapped_column(String(255), nullable=True)
    seo_title_en: Mapped[str | None] = mapped_column(String(255), nullable=True)
    seo_description_uk: Mapped[str | None] = mapped_column(String(500), nullable=True)
    seo_description_en: Mapped[str | None] = mapped_column(String(500), nullable=True)
    filters_json: Mapped[dict[str, Any]] = mapped_column(
        JSON().with_variant(JSONB(), "postgresql"),
        nullable=False,
        default=dict,
        server_default=text("'{}'"),
    )
    publication_status: Mapped[str] = mapped_column(String(16), nullable=False, default="draft", server_default=text("'draft'"))
    is_indexable: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default=text("true"))
    publish_on: Mapped[date | None] = mapped_column(Date, nullable=True)
    starts_on: Mapped[date | None] = mapped_column(Date, nullable=True)
    ends_on: Mapped[date | None] = mapped_column(Date, nullable=True)
    keep_after_end: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))
