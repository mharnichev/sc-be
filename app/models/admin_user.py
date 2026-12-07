from __future__ import annotations

from sqlalchemy import Boolean, Index, String, func
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base, TimestampMixin


class AdminUser(TimestampMixin, Base):
    __tablename__ = "admin_users"

    id: Mapped[int] = mapped_column(primary_key=True)
    email: Mapped[str] = mapped_column(String(255), unique=True, index=True)
    hashed_password: Mapped[str] = mapped_column(String(255))
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    session_version: Mapped[int] = mapped_column(default=0, server_default="0", nullable=False)
    is_superuser: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    can_post_inventory: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)

    can_accept_qr_payments: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false", nullable=False)

    can_record_sales: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false", nullable=False)

    can_manage_shipments: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false", nullable=False)

    can_fiscalize_returns: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false", nullable=False)
    can_fiscalize_sales: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false", nullable=False)
    can_manage_fiscal_settings: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false", nullable=False)


Index("ix_admin_users_email_lower", func.lower(AdminUser.email))
