"""Transactional notifications. Durable identifiers survive capability cleanup."""
from datetime import datetime
from sqlalchemy import DateTime, Index, String, Text
from sqlalchemy.orm import Mapped, mapped_column
from app.core.database import Base, TimestampMixin


class ShopTemplate(TimestampMixin, Base):
    __tablename__ = "shop_sms_templates"
    kind: Mapped[str] = mapped_column(String(32), primary_key=True)
    locale: Mapped[str] = mapped_column(String(2), primary_key=True)
    version: Mapped[int]
    body: Mapped[str] = mapped_column(Text)


class ShopDelivery(TimestampMixin, Base):
    __tablename__ = "shop_deliveries"
    __table_args__ = (Index("ix_shop_delivery_ready", "state", "due", "created_at"),)
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    order_id: Mapped[int | None] = mapped_column(index=True)
    kind: Mapped[str] = mapped_column(String(32))
    channel: Mapped[str] = mapped_column(String(8))
    locale: Mapped[str] = mapped_column(String(2))
    version: Mapped[int]
    encrypted: Mapped[str | None] = mapped_column(Text)
    due: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    state: Mapped[str] = mapped_column(String(16))
    attempts: Mapped[int]
    job_id: Mapped[str | None] = mapped_column(String(36))
