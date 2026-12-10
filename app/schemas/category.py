from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

from app.schemas.common import TimestampedResponse


class CategoryBase(BaseModel):
    name: str = Field(min_length=2, max_length=255)
    name_en: str | None = Field(default=None, min_length=2, max_length=255)
    slug: str = Field(min_length=2, max_length=255)
    description: str | None = None
    description_en: str | None = None
    seo_title: str | None = Field(default=None, max_length=255)
    seo_description: str | None = Field(default=None, max_length=500)
    is_indexable: bool = True
    is_active: bool = True
    parent_id: int | None = None


class CategoryCreate(CategoryBase):
    pass


class CategoryUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=2, max_length=255)
    name_en: str | None = Field(default=None, min_length=2, max_length=255)
    slug: str | None = Field(default=None, min_length=2, max_length=255)
    description: str | None = None
    description_en: str | None = None
    seo_title: str | None = Field(default=None, max_length=255)
    seo_description: str | None = Field(default=None, max_length=500)
    is_indexable: bool | None = None
    is_active: bool | None = None
    parent_id: int | None = None


class CategoryResponse(TimestampedResponse):
    id: int
    name: str
    name_en: str | None = None
    slug: str
    description: str | None
    description_en: str | None = None
    seo_title: str | None = None
    seo_description: str | None = None
    is_indexable: bool = True
    content_updated_at: datetime | None = None
    is_active: bool
    parent_id: int | None


class BackofficeCategoryResponse(CategoryResponse):
    is_effectively_visible: bool
    hidden_reason: Literal["category", "parent_category"] | None


class CategoryTreeNode(CategoryResponse):
    children: list["CategoryTreeNode"] = Field(default_factory=list)


class BackofficeCategoryTreeNode(BackofficeCategoryResponse):
    children: list["BackofficeCategoryTreeNode"] = Field(default_factory=list)
