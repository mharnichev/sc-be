from __future__ import annotations

from pydantic import BaseModel, Field, field_validator

from app.schemas.common import TimestampedResponse
from app.schemas.product import ShopProductResponse
from app.services.catalog_visibility import HiddenReason


class CartItemCreate(BaseModel):
    product_id: int = Field(gt=0)
    quantity: int = Field(default=1, ge=1, le=999, strict=True)


class CartMergeRequest(BaseModel):
    items: list[CartItemCreate] = Field(min_length=1, max_length=100)

    @field_validator("items")
    @classmethod
    def unique_products(cls, items: list[CartItemCreate]) -> list[CartItemCreate]:
        product_ids = [item.product_id for item in items]
        if len(product_ids) != len(set(product_ids)):
            raise ValueError("Duplicate products are not allowed")
        return items


class CartItemResponse(TimestampedResponse):
    id: int
    product_id: int
    quantity: int
    is_effectively_visible: bool
    hidden_reason: HiddenReason | None
    is_available_for_purchase: bool
    product: ShopProductResponse


class WishlistItemCreate(BaseModel):
    product_id: int = Field(gt=0)


class WishlistItemResponse(TimestampedResponse):
    id: int
    product_id: int
    is_effectively_visible: bool
    hidden_reason: HiddenReason | None
    is_available_for_purchase: bool
    product: ShopProductResponse
