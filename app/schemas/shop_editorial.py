from __future__ import annotations

import re
from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from app.schemas.brand import BrandResponse
from app.schemas.common import TimestampedResponse


ShopEditorialKind = Literal["facet", "campaign"]
ShopEditorialStatus = Literal["draft", "published"]
ShopEditorialLifecycle = Literal["draft", "scheduled", "published", "expired", "evergreen"]
ShopEditorialSort = Literal["newest", "price_asc", "price_desc"]


class ShopEditorialFilters(BaseModel):
    brand_slug: str | None = Field(default=None, min_length=2, max_length=120)
    category_slug: str | None = Field(default=None, min_length=2, max_length=120)
    attribute_value_ids: list[Annotated[int, Field(gt=0, le=2_147_483_647)]] = Field(default_factory=list, max_length=40)
    price_min: Decimal | None = Field(default=None, ge=0, le=1_000_000_000, decimal_places=2)
    price_max: Decimal | None = Field(default=None, ge=0, le=1_000_000_000, decimal_places=2)
    is_top: bool | None = None
    in_stock: bool | None = None
    sort: ShopEditorialSort = "newest"

    @field_validator("brand_slug", "category_slug")
    @classmethod
    def normalize_filter_slug(cls, value: str | None) -> str | None:
        if value is None:
            return None
        normalized = value.strip().lower()
        if not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", normalized):
            raise ValueError("Filter slugs must use lowercase Latin letters, numbers and single hyphens")
        return normalized

    @model_validator(mode="after")
    def validate_prices(self) -> ShopEditorialFilters:
        if self.price_min is not None and self.price_max is not None and self.price_min > self.price_max:
            raise ValueError("Minimum price cannot exceed maximum price")
        return self

    @field_validator("attribute_value_ids")
    @classmethod
    def unique_attribute_values(cls, values: list[int]) -> list[int]:
        return sorted(set(values))

    def has_selected_facets(self) -> bool:
        return any((
            self.brand_slug,
            self.category_slug,
            self.attribute_value_ids,
            self.price_min is not None,
            self.price_max is not None,
            self.is_top is not None,
            self.in_stock is not None,
        ))


class ShopEditorialPageCreate(BaseModel):
    page_kind: ShopEditorialKind
    slug: str | None = Field(default=None, min_length=2, max_length=120)
    title_uk: str = Field(min_length=2, max_length=255)
    title_en: str | None = Field(default=None, min_length=2, max_length=255)
    intro_uk: str = Field(min_length=10, max_length=1500)
    intro_en: str | None = Field(default=None, min_length=10, max_length=1500)
    content_uk: str = Field(min_length=20, max_length=20000)
    content_en: str | None = Field(default=None, min_length=20, max_length=20000)
    seo_title_uk: str | None = Field(default=None, max_length=255)
    seo_title_en: str | None = Field(default=None, max_length=255)
    seo_description_uk: str | None = Field(default=None, max_length=500)
    seo_description_en: str | None = Field(default=None, max_length=500)
    filters: ShopEditorialFilters = Field(default_factory=ShopEditorialFilters)
    publication_status: ShopEditorialStatus = "draft"
    is_indexable: bool = True
    publish_on: date | None = None
    starts_on: date | None = None
    ends_on: date | None = None
    keep_after_end: bool = False

    @field_validator("title_uk", "title_en", "intro_uk", "intro_en", "content_uk", "content_en")
    @classmethod
    def trim_required_copy(cls, value: str | None) -> str | None:
        if value is None:
            return None
        normalized = value.strip()
        return normalized or None

    @field_validator("seo_title_uk", "seo_title_en", "seo_description_uk", "seo_description_en")
    @classmethod
    def trim_optional_copy(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return value.strip() or None

    @field_validator("slug")
    @classmethod
    def normalize_slug(cls, value: str | None) -> str | None:
        if value is None or not value.strip():
            return None
        normalized = value.strip().lower()
        if not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", normalized):
            raise ValueError("Slug must contain lowercase Latin letters, numbers and single hyphens")
        return normalized

    @model_validator(mode="after")
    def validate_page_schedule(self) -> ShopEditorialPageCreate:
        if self.starts_on and self.ends_on and self.ends_on < self.starts_on:
            raise ValueError("End date cannot be before start date")
        if self.page_kind == "facet" and not self.filters.has_selected_facets():
            raise ValueError("Select at least one product facet for a facet page")
        return self


class ShopEditorialPageUpdate(BaseModel):
    page_kind: ShopEditorialKind | None = None
    slug: str | None = Field(default=None, min_length=2, max_length=120)
    title_uk: str | None = Field(default=None, min_length=2, max_length=255)
    title_en: str | None = Field(default=None, min_length=2, max_length=255)
    intro_uk: str | None = Field(default=None, min_length=10, max_length=1500)
    intro_en: str | None = Field(default=None, min_length=10, max_length=1500)
    content_uk: str | None = Field(default=None, min_length=20, max_length=20000)
    content_en: str | None = Field(default=None, min_length=20, max_length=20000)
    seo_title_uk: str | None = Field(default=None, max_length=255)
    seo_title_en: str | None = Field(default=None, max_length=255)
    seo_description_uk: str | None = Field(default=None, max_length=500)
    seo_description_en: str | None = Field(default=None, max_length=500)
    filters: ShopEditorialFilters | None = None
    publication_status: ShopEditorialStatus | None = None
    is_indexable: bool | None = None
    publish_on: date | None = None
    starts_on: date | None = None
    ends_on: date | None = None
    keep_after_end: bool | None = None

    @field_validator("slug")
    @classmethod
    def normalize_slug(cls, value: str | None) -> str | None:
        if value is None or not value.strip():
            return None
        normalized = value.strip().lower()
        if not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", normalized):
            raise ValueError("Slug must contain lowercase Latin letters, numbers and single hyphens")
        return normalized


class ShopEditorialPageResponse(TimestampedResponse):
    id: int
    page_kind: ShopEditorialKind
    slug: str
    url_path: str
    title_uk: str
    title_en: str | None
    intro_uk: str
    intro_en: str | None
    content_uk: str
    content_en: str | None
    seo_title_uk: str | None
    seo_title_en: str | None
    seo_description_uk: str | None
    seo_description_en: str | None
    filters: ShopEditorialFilters
    publication_status: ShopEditorialStatus
    lifecycle: ShopEditorialLifecycle
    is_indexable: bool
    is_effectively_indexable: bool
    content_updated_at: datetime
    publish_on: date | None
    starts_on: date | None
    ends_on: date | None
    keep_after_end: bool


class ShopEditorialSitemapItem(BaseModel):
    url_path: str
    lastmod: str


class ShopEditorialSitemapResponse(BaseModel):
    has_top_products: bool
    items: list[ShopEditorialSitemapItem]


class ShopEditorialBrandResponse(BrandResponse):
    description_uk: str | None
    description_en: str | None
    history_uk: str | None
    history_en: str | None
    seo_title_uk: str | None
    seo_title_en: str | None
    seo_description_uk: str | None
    seo_description_en: str | None
    is_indexable: bool
    is_effectively_indexable: bool
    content_updated_at: datetime


class ShopEditorialBrandUpdate(BaseModel):
    description: str | None = None
    description_uk: str | None = None
    description_en: str | None = None
    history_uk: str | None = None
    history_en: str | None = None
    seo_title_uk: str | None = Field(default=None, max_length=255)
    seo_title_en: str | None = Field(default=None, max_length=255)
    seo_description_uk: str | None = Field(default=None, max_length=500)
    seo_description_en: str | None = Field(default=None, max_length=500)
    is_indexable: bool | None = None


class ShopEditorialBrandLink(BaseModel):
    slug: str
    lastmod: str
