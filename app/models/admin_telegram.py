"""Internal subscription, separate from master and customer destinations."""
from sqlalchemy import (BigInteger, Boolean, CheckConstraint, Column, DateTime, ForeignKey, Index,
                        Integer, LargeBinary, Table, Text, UniqueConstraint, Uuid, text)
from sqlalchemy.dialects.postgresql import JSONB

from app.core.database import Base

bindings = Table("admin_telegram", Base.metadata,
    Column("admin_id", ForeignKey("admin_users.id", ondelete="CASCADE"), primary_key=True),
    Column("chat", BigInteger, CheckConstraint("chat > 0", name="private")),
    Column("generation", Uuid, nullable=False),
    Column("new_orders", Boolean, nullable=False, server_default="false"),
    Column("issued_version", Integer, nullable=False),
    Column("nonce", LargeBinary, unique=True),
    Column("browser", LargeBinary),
    Column("candidate", BigInteger, CheckConstraint("candidate > 0", name="candidate")),
    Column("challenge", LargeBinary),
    Column("failures", Integer, nullable=False, server_default="0"),
    Column("expires_at", DateTime(timezone=True)),
    CheckConstraint("NOT new_orders OR chat IS NOT NULL", name="subscribed"),
    CheckConstraint("chat IS NULL OR (nonce IS NULL AND candidate IS NULL)", name="confirmed"))

jobs = Table("admin_telegram_orders", Base.metadata,
    Column("id", BigInteger, primary_key=True),
    Column("event_id", ForeignKey("admin_attention.id", ondelete="CASCADE"), nullable=False),
    Column("chat", BigInteger, CheckConstraint("chat > 0", name="private"), nullable=False),
    Column("recipients", JSONB, nullable=False),
    Column("body", Text, nullable=False),
    Column("state", Text, nullable=False, server_default="pending"),
    Column("attempts", Integer, nullable=False, server_default="0"),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=text("now()")),
    Column("due", DateTime(timezone=True), nullable=False, server_default=text("now()")),
    UniqueConstraint("event_id", "chat"),
    Index("ix_admin_telegram_due", "due", postgresql_where=text("state IN ('pending','sending')")))
