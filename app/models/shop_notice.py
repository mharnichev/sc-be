from datetime import datetime
from sqlalchemy import DateTime, ForeignKey, LargeBinary, String
from sqlalchemy.orm import Mapped, mapped_column
from app.core.database import Base


class ShopLink(Base):
    __tablename__ = "shop_status_links"
    order_id: Mapped[int] = mapped_column(ForeignKey("orders.id"), primary_key=True)
    digest: Mapped[bytes] = mapped_column(LargeBinary, unique=True)
    sealed: Mapped[bytes] = mapped_column(LargeBinary)
    locale: Mapped[str] = mapped_column(String(2))
    payment_confirmed: Mapped[bool] = mapped_column(default=False)
    receipt_available: Mapped[bool] = mapped_column(default=False)
    refund_confirmed: Mapped[bool] = mapped_column(default=False)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)
