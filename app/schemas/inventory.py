"""Private backoffice contracts for inventory operations.

These schemas deliberately live outside the public product contracts: stock,
purchase cost, allocation, and procurement data must never be exposed by the
shop API.
"""
from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Literal

from pydantic import AliasChoices, AliasPath, BaseModel, ConfigDict, Field, field_validator, model_validator

from app.schemas.common import ORMModel, TimestampedResponse


class InventoryProductResponse(ORMModel):
    purchase_unit_cost: Decimal | None = Field(default=None, validation_alias="current_purchase_unit_cost")
    barbershop_price: Decimal | None = None
    effective_shop_price: Decimal | None = None
    id: int
    name: str
    sku: str | None = None
    barcode: str | None = None
    on_hand: int = Field(validation_alias=AliasChoices("on_hand", "stock_quantity"))
    reserved: int = Field(validation_alias=AliasChoices("reserved", "reserved_quantity"))
    available: int = Field(validation_alias=AliasChoices("available", "available_quantity"))
    allow_backorder: bool
    brand_id: int | None = None
    brand_name: str | None = Field(default=None, validation_alias=AliasPath("brand", "name"))
    category_id: int | None = None
    model_name: str | None = None
    package_size: str | None = None
    volume_ml: int | None = None
    image_url: str | None = None
    display_image_url: str | None = None
    display_image_urls: list[str] = Field(default_factory=list)
    created_by_user_id: int | None = None
    barcode_bound_by_user_id: int | None = None


class SupplierPurchasePrice(BaseModel):
    model_config = ConfigDict(extra="forbid")
    barcode: str = Field(pattern=r"^[0-9]{1,64}$")
    purchase_unit_cost: Decimal = Field(gt=0, le=Decimal("49999999.99"), decimal_places=2, allow_inf_nan=False)


class SupplierPurchasePriceBatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    prices: list[SupplierPurchasePrice] = Field(min_length=1, max_length=2000)
    preview: bool = True

    @model_validator(mode="after")
    def unique_barcodes(self) -> SupplierPurchasePriceBatch:
        if len({item.barcode for item in self.prices}) != len(self.prices):
            raise ValueError("Duplicate barcodes")
        return self


class SupplierPurchasePriceResult(SupplierPurchasePrice):
    product_name: str | None = None
    available: int = 0
    previous_purchase_unit_cost: Decimal | None = None
    recommended_retail_price: Decimal | None = None
    barbershop_price: Decimal | None = None
    status: Literal["eligible", "updated", "unchanged", "not_found", "no_posted_receipt"]


class BarcodeBindRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    barcode: str = Field(min_length=1, max_length=64)

    @field_validator("barcode")
    @classmethod
    def non_blank_barcode(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Barcode must be a non-blank string")
        return value


class InventoryProductCreateRequest(BarcodeBindRequest):
    name: str = Field(min_length=2, max_length=255)
    sku: str | None = Field(default=None, min_length=1, max_length=100)
    brand_id: int | None = Field(default=None, gt=0)
    category_id: int | None = Field(default=None, gt=0)
    model_name: str | None = Field(default=None, max_length=255)
    package_size: str | None = Field(default=None, max_length=64)
    volume_ml: int | None = Field(default=None, gt=0)
    image_url: str | None = Field(default=None, max_length=500)
    price: Decimal = Field(default=Decimal("0"), ge=0, max_digits=10, decimal_places=2)

    @field_validator("name")
    @classmethod
    def non_blank_name(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Name must be non-blank")
        return value


class ProductInventorySettingsUpdate(BaseModel):
    barcode: str | None = Field(default=None, max_length=64)
    allow_backorder: bool


class ProcurementQueueItemResponse(ORMModel):
    product_id: int
    product_name: str
    sku: str | None = None
    barcode: str | None = None
    total_quantity_required: int
    requirements: list[dict[str, int | str]] = Field(default_factory=list)


class MarkOrderedRequest(BaseModel):
    order_item_ids: list[int] = Field(min_length=1)


class ReceiptCreateRequest(BaseModel):
    reason: str = Field(min_length=1, max_length=255)
    comment: str | None = Field(default=None, max_length=2000)


class ReceiptAllocationRequest(ORMModel):
    order_item_id: int = Field(gt=0)
    quantity: int = Field(gt=0)


class ReceiptItemCreateRequest(BaseModel):
    product_id: int | None = Field(default=None, gt=0)
    barcode: str | None = Field(default=None, min_length=1, max_length=64)
    quantity: int = Field(gt=0)
    purchase_unit_cost: Decimal = Field(ge=0)
    batch_number: str | None = Field(default=None, max_length=100)
    expiration_date: date | None = None
    allocations: list[ReceiptAllocationRequest] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_identifier(self) -> "ReceiptItemCreateRequest":
        if (self.product_id is None) == (self.barcode is None):
            raise ValueError("Provide exactly one of product_id or barcode")
        return self


class ReceiptItemResponse(ORMModel):
    effective_quantity: int | None = None
    effective_purchase_unit_cost: Decimal | None = None
    effective_purchase_value: Decimal | None = None
    last_correction_id: int | None = None
    id: int
    product_id: int
    barcode: str | None = None
    quantity: int
    purchase_unit_cost: Decimal = Field(validation_alias=AliasChoices("purchase_unit_cost", "purchase_cost"))
    batch_number: str | None = Field(default=None, validation_alias=AliasChoices("batch_number", "lot_number"))
    expiration_date: date | None = Field(default=None, validation_alias=AliasChoices("expiration_date", "expires_at"))
    allocations: list[ReceiptAllocationRequest] = Field(default_factory=list)


class ReceiptPostRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    record_payment: bool = Field(strict=True)
    expected_revision: int = Field(strict=True, gt=0)


class ReceiptPaymentRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    payment_date: date
    expected_revision: int = Field(strict=True, gt=0)


class ReceiptResponse(TimestampedResponse):
    payment_date: date | None = None
    record_payment: bool = False
    revision: int = 1
    original_purchase_value: Decimal = Decimal("0.00")
    effective_purchase_value: Decimal = Decimal("0.00")
    id: int
    posted_by_user_id: int | None = None
    reason: str
    comment: str | None = None
    status: str
    posted_at: datetime | None = None
    items: list[ReceiptItemResponse] = Field(default_factory=list)


class ManualOperationRequest(BaseModel):
    product_id: int | None = Field(default=None, gt=0)
    barcode: str | None = Field(default=None, min_length=1, max_length=64)
    quantity: int = Field(gt=0)
    reason: str = Field(min_length=1, max_length=255)
    order_id: int | None = Field(default=None, gt=0)
    order_item_id: int | None = Field(default=None, gt=0)

    @model_validator(mode="after")
    def validate_identifier(self) -> "ManualOperationRequest":
        if (self.product_id is None) == (self.barcode is None):
            raise ValueError("Provide exactly one of product_id or barcode")
        return self


class InventoryMovementResponse(ORMModel):
    id: int
    product_id: int
    movement_type: str
    quantity: int
    on_hand_delta: int
    reserved_delta: int
    reason: str | None = None
    order_id: int | None = None
    order_item_id: int | None = None
    admin_user_id: int | None = Field(default=None, validation_alias=AliasChoices("admin_user_id", "performed_by_user_id"))
    receipt_id: int | None = None
    count_id: int | None = Field(default=None, validation_alias=AliasChoices("count_id", "inventory_count_id"))
    created_at: datetime


class CountCreateRequest(BaseModel):
    reason: str = Field(min_length=1, max_length=255)


class CountItemUpsertRequest(BaseModel):
    product_id: int | None = Field(default=None, gt=0)
    barcode: str | None = Field(default=None, min_length=1, max_length=64)
    counted_quantity: int = Field(ge=0)

    @model_validator(mode="after")
    def validate_identifier(self) -> "CountItemUpsertRequest":
        if (self.product_id is None) == (self.barcode is None):
            raise ValueError("Provide exactly one of product_id or barcode")
        return self


class CountItemResponse(ORMModel):
    id: int
    product_id: int
    barcode: str | None = None
    expected_quantity: int | None = None
    counted_quantity: int
    difference: int | None = None


class CountResponse(TimestampedResponse):
    id: int
    reason: str
    status: str
    posted_at: datetime | None = None
    items: list[CountItemResponse] = Field(default_factory=list)


class InventoryPermissionUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    can_post_inventory: bool


class InventoryPermissionResponse(BaseModel):
    user_id: int
    can_post_inventory: bool


class ReceiptChangeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_revision: int = Field(strict=True, ge=1, le=2147483647)
    reason: str = Field(min_length=1, max_length=255)

    @field_validator("reason")
    @classmethod
    def nonblank_reason(cls, value):
        if not value.strip():
            raise ValueError("Reason is required")
        return value.strip()


class ReceiptAllocationReplacement(BaseModel):
    model_config = ConfigDict(extra="forbid")
    order_item_id: int = Field(strict=True, ge=1, le=2147483647)
    quantity: int = Field(strict=True, ge=1, le=1000000)


class ReceiptItemUpdateRequest(ReceiptChangeRequest):
    quantity: int = Field(strict=True, ge=1, le=1000000)
    purchase_unit_cost: Decimal = Field(ge=0, max_digits=10, decimal_places=2, allow_inf_nan=False)
    allocations: list[ReceiptAllocationReplacement] = Field(max_length=100)

    @model_validator(mode="after")
    def allocation_bounds(self):
        if len({a.order_item_id for a in self.allocations}) != len(self.allocations):
            raise ValueError("Duplicate allocation")
        if sum(a.quantity for a in self.allocations) > self.quantity:
            raise ValueError("Allocations exceed quantity")
        return self


class ReceiptItemCorrectionRequest(ReceiptChangeRequest):
    quantity: int = Field(strict=True, ge=0, le=1000000)
    purchase_unit_cost: Decimal = Field(ge=0, max_digits=10, decimal_places=2, allow_inf_nan=False)


class ReceiptChangeResponse(ORMModel):
    id: int
    receipt_id: int
    target_item_id: int
    actor_id: int
    operation: Literal["draft_update", "draft_delete", "posted_correction"]
    reason: str
    applied_revision: int
    before: dict
    after: dict
    on_hand_delta: int
    purchase_value_delta: Decimal
    movement_id: int | None
    created_at: datetime
