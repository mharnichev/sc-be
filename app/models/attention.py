from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, Index, String, Text, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class Attention(Base):
    __tablename__ = 'admin_attention'
    __table_args__ = (UniqueConstraint('kind', 'entity_id'), Index('ix_attention_state', 'state', 'id'))
    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String(40))
    entity_id: Mapped[int]
    priority: Mapped[str] = mapped_column(String(10))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    state: Mapped[str] = mapped_column(String(10), default='new')
    assigned_to: Mapped[int | None]
    escalated: Mapped[bool] = mapped_column(default=False)


class AttentionRead(Base):
    __tablename__ = 'admin_attention_read'
    read_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    admin_id: Mapped[int] = mapped_column(primary_key=True)
    event_id: Mapped[int] = mapped_column(ForeignKey('admin_attention.id', ondelete='CASCADE'), primary_key=True)


class Feedback(Base):
    __tablename__ = 'shop_feedback'
    id: Mapped[int] = mapped_column(primary_key=True)
    replay: Mapped[str] = mapped_column(String(64), unique=True)
    digest: Mapped[str] = mapped_column(String(64))
    name: Mapped[str] = mapped_column(String(80))
    email: Mapped[str | None] = mapped_column(String(254))
    phone: Mapped[str | None] = mapped_column(String(32))
    topic: Mapped[str] = mapped_column(String(16))
    order_id: Mapped[int | None]
    text: Mapped[str] = mapped_column(Text)
    reply: Mapped[str | None] = mapped_column(Text)


class FeedbackMail(Base):
    __tablename__ = 'shop_feedback_mail'
    __table_args__ = (UniqueConstraint('feedback_id', 'purpose'), Index('ix_feedback_due', 'status', 'due'))
    id: Mapped[int] = mapped_column(primary_key=True)
    feedback_id: Mapped[int] = mapped_column(ForeignKey('shop_feedback.id'))
    purpose: Mapped[str] = mapped_column(String(10))
    status: Mapped[str] = mapped_column(String(10), default='queued')
    due: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    attempts: Mapped[int] = mapped_column(default=0)
