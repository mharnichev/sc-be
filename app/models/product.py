from __future__ import annotations

from datetime import datetime
from decimal import Decimal

from sqlalchemy import JSON, Boolean, CheckConstraint, DateTime, ForeignKey, Index, Integer, Numeric, String, Text, UniqueConstraint, func, text
from sqlalchemy.orm import Mapped, mapped_column, relationship, validates

from app.core.database import Base, TimestampMixin
from app.utils.product_html import remove_leading_description_heading
from app.utils.shop_price_recommendation import recommend_shop_price


class Product(TimestampMixin, Base):
    __tablename__ = "products"

    @validates("description", "description_en")
    def normalize_description(self, _key: str, value: str | None) -> str | None:
        return remove_leading_description_heading(value)
    __table_args__ = (
        CheckConstraint("volume_ml IS NULL OR volume_ml > 0", name="products_volume_ml_positive"),
        CheckConstraint(
            "variant_group_key IS NULL OR volume_ml IS NOT NULL",
            name="products_variant_group_requires_volume",
        ),
        Index("ix_products_top_sort", "is_top", "top_score"),
        Index("ix_products_category_id", "category_id"),
        Index("ix_products_brand_id", "brand_id"),
        Index("ix_products_variant_group_volume", "variant_group_key", "volume_ml"),
        CheckConstraint("purchase_unit_cost IS NULL OR purchase_unit_cost >= 0", name="products_purchase_cost_nonnegative"),
        CheckConstraint("stock_quantity >= 0", name="products_stock_quantity_nonnegative"),
        CheckConstraint("reserved_quantity >= 0", name="products_reserved_quantity_nonnegative"),
        CheckConstraint("shop_price >= 0", name="products_shop_price_nonnegative"),
        CheckConstraint("barbershop_price_override > 0", name="products_barbershop_override_positive"),
        CheckConstraint("stock_quantity - reserved_quantity >= 0", name="products_available_quantity_nonnegative"),
        UniqueConstraint("barcode", name="uq_products_barcode"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(255))
    name_en: Mapped[str | None] = mapped_column(String(255), nullable=True)
    old_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    model_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    product_type: Mapped[str | None] = mapped_column(String(255), nullable=True)
    product_type_en: Mapped[str | None] = mapped_column(String(255), nullable=True)
    package_size: Mapped[str | None] = mapped_column(String(64), nullable=True)
    slug: Mapped[str] = mapped_column(String(255), unique=True, index=True)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    seo_title: Mapped[str | None] = mapped_column(String(255), nullable=True)
    seo_description: Mapped[str | None] = mapped_column(String(500), nullable=True)
    is_indexable: Mapped[bool] = mapped_column(Boolean, default=True, server_default=text("true"), nullable=False)
    content_updated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), default=func.now(), nullable=True,
    )
    public_state_updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    description_en: Mapped[str | None] = mapped_column(Text, nullable=True)
    ingredients: Mapped[str | None] = mapped_column(Text, nullable=True)
    ingredients_en: Mapped[str | None] = mapped_column(Text, nullable=True)
    usage: Mapped[str | None] = mapped_column(Text, nullable=True)
    usage_en: Mapped[str | None] = mapped_column(Text, nullable=True)
    short_description: Mapped[str | None] = mapped_column(Text, nullable=True)
    short_description_en: Mapped[str | None] = mapped_column(Text, nullable=True)
    price: Mapped[Decimal] = mapped_column(Numeric(10, 2))
    purchase_unit_cost: Mapped[Decimal | None] = mapped_column(Numeric(10, 2), nullable=True)
    supplier_purchase_unit_cost: Mapped[Decimal | None] = mapped_column(Numeric(10, 2), nullable=True)
    opening_purchase_unit_cost: Mapped[Decimal | None] = mapped_column(Numeric(10, 2))
    purchase_cost_receipt_id: Mapped[int | None] = mapped_column(ForeignKey("inventory_receipts.id", ondelete="RESTRICT"), nullable=True)
    recommended_retail_price: Mapped[Decimal | None] = mapped_column(Numeric(10, 2), nullable=True)
    barbershop_price_override: Mapped[Decimal | None] = mapped_column(Numeric(10, 2), nullable=True)
    shop_price: Mapped[Decimal | None] = mapped_column(Numeric(10, 2), nullable=True)
    sku: Mapped[str | None] = mapped_column(String(100), unique=True, nullable=True)
    stock_quantity: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    reserved_quantity: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    barcode: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_by_user_id: Mapped[int | None] = mapped_column(ForeignKey("admin_users.id", ondelete="SET NULL"), nullable=True)
    barcode_bound_by_user_id: Mapped[int | None] = mapped_column(ForeignKey("admin_users.id", ondelete="SET NULL"), nullable=True)
    creation_idempotency_key: Mapped[str | None] = mapped_column(String(128), unique=True, nullable=True)
    creation_payload: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    allow_backorder: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    image_url: Mapped[str | None] = mapped_column(String(500), nullable=True)
    external_url: Mapped[str | None] = mapped_column(String(500), nullable=True)
    # Supplier catalog status is independent of the local inventory ledger.
    availability_status: Mapped[str | None] = mapped_column(String(32), nullable=True)
    attributes_json: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    variant_group_key: Mapped[str | None] = mapped_column(String(64), nullable=True)
    volume_ml: Mapped[int | None] = mapped_column(Integer, nullable=True)
    is_top: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False, index=True)
    top_score: Mapped[Decimal] = mapped_column(Numeric(8, 6), default=0, nullable=False)
    top_rank: Mapped[int | None] = mapped_column(Integer, nullable=True)
    top_unique_views_30d: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    top_paid_orders_30d: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    top_purchased_units_30d: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    top_calculated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    brand_id: Mapped[int | None] = mapped_column(ForeignKey("brands.id", ondelete="SET NULL"), nullable=True)
    category_id: Mapped[int | None] = mapped_column(
        ForeignKey("categories.id", ondelete="SET NULL"),
        nullable=True,
    )

    brand = relationship("Brand", back_populates="products")
    category = relationship("Category", back_populates="products")
    order_items = relationship("OrderItem", back_populates="product")
    inventory_movements = relationship("InventoryMovement", back_populates="product")
    inventory_receipt_items = relationship("InventoryReceiptItem", back_populates="product")
    inventory_count_items = relationship("InventoryCountItem", back_populates="product")
    images = relationship(
        "ProductImage",
        back_populates="product",
        cascade="all, delete-orphan",
        order_by="ProductImage.sort_order",
    )
    image_variants = relationship("ProductImageVariant", back_populates="product", cascade="all, delete-orphan")
    cart_items = relationship("CustomerCartItem", back_populates="product", cascade="all, delete-orphan")
    wishlist_items = relationship("CustomerWishlistItem", back_populates="product", cascade="all, delete-orphan")
    reviews = relationship("ProductReview", back_populates="product", cascade="all, delete-orphan")
    views = relationship("ProductView", back_populates="product", cascade="all, delete-orphan")
    catalog_attribute_values = relationship(
        "ProductCatalogAttributeValue",
        back_populates="product",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )

    def __init__(self, *, is_indexable: bool = True, **values: object) -> None:
        super().__init__(is_indexable=is_indexable, **values)

    @property
    def effective_shop_price(self) -> Decimal:
        return self.shop_price if self.shop_price is not None else self.price

    @property
    def current_purchase_unit_cost(self) -> Decimal | None:
        if self.supplier_purchase_unit_cost is not None:
            return self.supplier_purchase_unit_cost
        return self.purchase_unit_cost

    @property
    def barbershop_price(self) -> Decimal:
        if self.barbershop_price_override is not None:
            return self.barbershop_price_override
        cost = self.current_purchase_unit_cost
        return self.barbershop_price_for_cost(cost if cost is not None else self.price)

    @staticmethod
    def barbershop_price_for_cost(cost: Decimal) -> Decimal:
        price = Decimal(cost) * 2
        return recommend_shop_price(price) or price

    def effective_pos_price(self, *, barbershop_pricing: bool) -> Decimal:
        if barbershop_pricing or self.barbershop_price_override is not None or self.supplier_purchase_unit_cost is not None:
            return self.barbershop_price
        return self.effective_shop_price

    @property
    def available_quantity(self) -> int:
        return (self.stock_quantity or 0) - (self.reserved_quantity or 0)
