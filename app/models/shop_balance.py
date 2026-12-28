from datetime import date, datetime
from uuid import UUID

from sqlalchemy import BigInteger, ForeignKey, CheckConstraint, Date, DateTime, String, Uuid, func
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class ShopBalanceEntry(Base):
    __tablename__ = "shop_balance_entries"
    __table_args__ = (
        CheckConstraint("kind IN ('income', 'expense')", name="valid_kind"),
        CheckConstraint("amount_minor BETWEEN 1 AND 999999999999", name="valid_amount"),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    capital: Mapped[bool] = mapped_column(default=False, server_default="false")
    receipt_id: Mapped[int | None] = mapped_column(ForeignKey("inventory_receipts.id", ondelete="RESTRICT"), unique=True)
    kind: Mapped[str] = mapped_column(String(7))
    description: Mapped[str] = mapped_column(String(1000))
    amount_minor: Mapped[int] = mapped_column(BigInteger)
    author_id: Mapped[int]
    author_email: Mapped[str] = mapped_column(String(255))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), index=True,
    )
    updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    updated_by_email: Mapped[str | None] = mapped_column(String(255))
    entry_date: Mapped[date | None] = mapped_column(Date)
