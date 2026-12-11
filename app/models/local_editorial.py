from __future__ import annotations

from datetime import datetime

from sqlalchemy import Boolean, CheckConstraint, DateTime, Integer, JSON, String, Text, UniqueConstraint, func, text
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base, TimestampMixin


class LocalEditorialLocation(TimestampMixin, Base):
    __tablename__ = "local_editorial_locations"

    id: Mapped[int] = mapped_column(primary_key=True)
    slug: Mapped[str] = mapped_column(String(120), unique=True, nullable=False)
    public_path: Mapped[str] = mapped_column(String(255), unique=True, nullable=False)
    name_uk: Mapped[str] = mapped_column(String(255), nullable=False)
    name_en: Mapped[str] = mapped_column(String(255), nullable=False)
    city_uk: Mapped[str] = mapped_column(String(120), nullable=False)
    city_en: Mapped[str] = mapped_column(String(120), nullable=False)
    address_uk: Mapped[str] = mapped_column(String(500), nullable=False)
    address_en: Mapped[str] = mapped_column(String(500), nullable=False)
    phone: Mapped[str] = mapped_column(String(40), nullable=False)
    opening_hours: Mapped[list[dict[str, object]]] = mapped_column(JSON, nullable=False)
    map_url: Mapped[str] = mapped_column(Text, nullable=False)
    photo_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    photo_alt_uk: Mapped[str | None] = mapped_column(String(255), nullable=True)
    photo_alt_en: Mapped[str | None] = mapped_column(String(255), nullable=True)
    seo_title_uk: Mapped[str | None] = mapped_column(String(255), nullable=True)
    seo_title_en: Mapped[str | None] = mapped_column(String(255), nullable=True)
    seo_description_uk: Mapped[str | None] = mapped_column(String(500), nullable=True)
    seo_description_en: Mapped[str | None] = mapped_column(String(500), nullable=True)
    social_title_uk: Mapped[str | None] = mapped_column(String(255), nullable=True)
    social_title_en: Mapped[str | None] = mapped_column(String(255), nullable=True)
    social_description_uk: Mapped[str | None] = mapped_column(String(500), nullable=True)
    social_description_en: Mapped[str | None] = mapped_column(String(500), nullable=True)
    social_image_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    is_published: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("false"), nullable=False)
    is_indexable: Mapped[bool] = mapped_column(Boolean, default=True, server_default=text("true"), nullable=False)
    content_updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=func.now(), onupdate=func.now(), nullable=False,
    )


class LocalEditorialSeoOverride(TimestampMixin, Base):
    __tablename__ = "local_editorial_seo_overrides"
    __table_args__ = (
        UniqueConstraint("target_type", "target_id", name="uq_local_editorial_seo_target"),
        CheckConstraint("target_type IN ('master', 'base_service')", name="local_editorial_seo_target_type"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    target_type: Mapped[str] = mapped_column(String(24), nullable=False)
    target_id: Mapped[int] = mapped_column(Integer, nullable=False)
    seo_title_uk: Mapped[str | None] = mapped_column(String(255), nullable=True)
    seo_title_en: Mapped[str | None] = mapped_column(String(255), nullable=True)
    seo_description_uk: Mapped[str | None] = mapped_column(String(500), nullable=True)
    seo_description_en: Mapped[str | None] = mapped_column(String(500), nullable=True)
    social_title_uk: Mapped[str | None] = mapped_column(String(255), nullable=True)
    social_title_en: Mapped[str | None] = mapped_column(String(255), nullable=True)
    social_description_uk: Mapped[str | None] = mapped_column(String(500), nullable=True)
    social_description_en: Mapped[str | None] = mapped_column(String(500), nullable=True)
    social_image_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    is_indexable: Mapped[bool] = mapped_column(Boolean, default=True, server_default=text("true"), nullable=False)
    content_updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=func.now(), onupdate=func.now(), nullable=False,
    )
