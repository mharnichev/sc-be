from __future__ import annotations

from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, String
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class AccountSession(Base):
    __tablename__ = "account_sessions"
    __table_args__ = (
        CheckConstraint(
            "(kind IN ('admin_browser', 'admin_refresh') AND admin_id IS NOT NULL "
            "AND customer_id IS NULL AND principal_version IS NOT NULL) OR "
            "(kind = 'customer_browser' AND admin_id IS NULL AND customer_id IS NOT NULL "
            "AND principal_version IS NOT NULL)",
            name="principal",
        ),
        CheckConstraint("absolute_expires_at >= expires_at", name="absolute_after_idle"),
    )

    token_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    kind: Mapped[str] = mapped_column(String(24), nullable=False)
    admin_id: Mapped[int | None] = mapped_column(ForeignKey("admin_users.id", ondelete="CASCADE"), index=True)
    customer_id: Mapped[int | None] = mapped_column(ForeignKey("customers.id", ondelete="CASCADE"), index=True)
    principal_version: Mapped[int] = mapped_column(nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True, nullable=False)
    absolute_expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
