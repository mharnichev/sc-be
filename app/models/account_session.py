from __future__ import annotations

from datetime import datetime

from sqlalchemy import Boolean, CheckConstraint, DateTime, ForeignKey, String, Text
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
        CheckConstraint(
            "(kind IN ('admin_browser', 'customer_browser') AND "
            "((family_id IS NULL AND refresh_ciphertext IS NULL) OR "
            "(family_id IS NOT NULL AND refresh_ciphertext IS NOT NULL))) OR "
            "(kind = 'admin_refresh' AND family_id IS NULL AND refresh_ciphertext IS NULL)",
            name="refresh_family",
        ),
    )

    token_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    kind: Mapped[str] = mapped_column(String(24), nullable=False)
    admin_id: Mapped[int | None] = mapped_column(ForeignKey("admin_users.id", ondelete="CASCADE"), index=True)
    customer_id: Mapped[int | None] = mapped_column(ForeignKey("customers.id", ondelete="CASCADE"), index=True)
    principal_version: Mapped[int] = mapped_column(nullable=False)
    mfa_verified: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false", nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True, nullable=False)
    absolute_expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    family_id: Mapped[str | None] = mapped_column(String(32), unique=True, index=True)
    previous_token_hash: Mapped[str | None] = mapped_column(String(64), unique=True, index=True)
    refresh_request_id: Mapped[str | None] = mapped_column(String(64))
    rotated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    refresh_ciphertext: Mapped[str | None] = mapped_column(Text)
