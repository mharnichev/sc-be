from __future__ import annotations

from datetime import datetime
from typing import Literal
from urllib.parse import urlparse

from pydantic import BaseModel, Field, field_validator

from app.schemas.common import ORMModel


EditorialPostStatus = Literal["draft", "published"]
EditorialLocale = Literal["uk", "en"]


class BlogEditorialPostWrite(BaseModel):
    title_uk: str = Field(min_length=1, max_length=255)
    title_en: str | None = Field(default=None, max_length=255)
    summary_uk: str | None = Field(default=None, max_length=1000)
    summary_en: str | None = Field(default=None, max_length=1000)
    body_uk: str | None = Field(default=None, max_length=200000)
    body_en: str | None = Field(default=None, max_length=200000)
    seo_title_uk: str | None = Field(default=None, max_length=255)
    seo_title_en: str | None = Field(default=None, max_length=255)
    seo_description_uk: str | None = Field(default=None, max_length=500)
    seo_description_en: str | None = Field(default=None, max_length=500)
    cover_url: str | None = Field(default=None, max_length=2048)
    cover_alt_uk: str | None = Field(default=None, max_length=500)
    cover_alt_en: str | None = Field(default=None, max_length=500)
    is_noindex: bool = False

    @field_validator(
        "title_uk",
        "title_en",
        "summary_uk",
        "summary_en",
        "body_uk",
        "body_en",
        "seo_title_uk",
        "seo_title_en",
        "seo_description_uk",
        "seo_description_en",
        "cover_alt_uk",
        "cover_alt_en",
        mode="before",
    )
    @classmethod
    def trim_text_fields(cls, value: object) -> object:
        if not isinstance(value, str):
            return value
        normalized = value.strip()
        return normalized or None

    @field_validator("title_uk")
    @classmethod
    def require_ukrainian_title(cls, value: str | None) -> str:
        if not value:
            raise ValueError("A Ukrainian title is required")
        return value

    @field_validator("cover_url")
    @classmethod
    def validate_cover_url(cls, value: str | None) -> str | None:
        if value is None:
            return None
        normalized = value.strip()
        if not normalized:
            return None
        if normalized.startswith("/"):
            if normalized.startswith("//") or "\\" in normalized or any(ord(char) < 32 for char in normalized):
                raise ValueError("Use a same-site path or an HTTP(S) image URL")
            return normalized
        parsed = urlparse(normalized)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc or parsed.username or parsed.password:
            raise ValueError("Use a same-site path or an HTTP(S) image URL")
        return normalized


class BlogEditorialPostCreate(BlogEditorialPostWrite):
    slug: str | None = Field(default=None, max_length=160)


class BlogEditorialPostUpdate(BlogEditorialPostWrite):
    slug: str | None = Field(default=None, max_length=160)


class BlogEditorialTranslations(BaseModel):
    uk: str | None
    en: str | None


class BlogEditorialPostBackofficeResponse(ORMModel):
    id: int
    slug: str
    status: EditorialPostStatus
    is_noindex: bool
    title: BlogEditorialTranslations
    summary: BlogEditorialTranslations
    body: BlogEditorialTranslations
    seo_title: BlogEditorialTranslations
    seo_description: BlogEditorialTranslations
    cover_url: str | None
    cover_alt: BlogEditorialTranslations
    published_at: datetime | None
    modified_at: datetime
    created_at: datetime
    updated_at: datetime


class BlogEditorialPublicPostListItem(BaseModel):
    has_english_translation: bool
    id: int
    slug: str
    title: str
    summary: str | None
    cover_url: str | None
    cover_alt: str | None
    published_at: datetime
    modified_at: datetime
    is_noindex: bool


class BlogEditorialPublicPostResponse(BlogEditorialPublicPostListItem):
    body: str | None
    seo_title: str
    seo_description: str | None


class BlogEditorialPostPage(BaseModel):
    total: int
    page: int
    page_size: int
    items: list[BlogEditorialPublicPostListItem]


class BlogEditorialSitemapLastmodResponse(BaseModel):
    modified_at: datetime | None


class BlogEditorialSitemapEntry(BaseModel):
    slug: str
    modified_at: datetime


class BlogEditorialBackofficePostPage(BaseModel):
    total: int
    page: int
    page_size: int
    items: list[BlogEditorialPostBackofficeResponse]
