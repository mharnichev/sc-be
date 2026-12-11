from __future__ import annotations

from sqlalchemy import Boolean, String, Text, text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base, TimestampMixin


class Brand(TimestampMixin, Base):
    __tablename__ = "brands"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(255))
    slug: Mapped[str] = mapped_column(String(255), unique=True, index=True)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    description_uk: Mapped[str | None] = mapped_column(Text, nullable=True)
    description_en: Mapped[str | None] = mapped_column(Text, nullable=True)
    history_uk: Mapped[str | None] = mapped_column(Text, nullable=True)
    history_en: Mapped[str | None] = mapped_column(Text, nullable=True)
    seo_title_uk: Mapped[str | None] = mapped_column(String(255), nullable=True)
    seo_title_en: Mapped[str | None] = mapped_column(String(255), nullable=True)
    seo_description_uk: Mapped[str | None] = mapped_column(String(500), nullable=True)
    seo_description_en: Mapped[str | None] = mapped_column(String(500), nullable=True)
    is_indexable: Mapped[bool] = mapped_column(Boolean, default=True, server_default=text("true"), nullable=False)
    website: Mapped[str | None] = mapped_column(String(500), nullable=True)
    logo_url: Mapped[str | None] = mapped_column(String(500), nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)

    products = relationship("Product", back_populates="brand")
