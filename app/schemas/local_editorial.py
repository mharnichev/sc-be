from __future__ import annotations

import re
from datetime import datetime
from typing import Annotated, Literal
from urllib.parse import urlparse

from pydantic import BaseModel, Field, field_validator, model_validator

from app.schemas.common import ORMModel, TimestampedResponse


WeekdayNumber = Annotated[int, Field(ge=1, le=7)]


class LocationOpeningHours(BaseModel):
    day_of_week: list[WeekdayNumber] = Field(min_length=1, max_length=7)
    opens: str = Field(pattern=r"^([01]\d|2[0-3]):[0-5]\d$")
    closes: str = Field(pattern=r"^([01]\d|2[0-3]):[0-5]\d$")

    @field_validator("day_of_week")
    @classmethod
    def validate_unique_days(cls, value: list[int]) -> list[int]:
        if len(set(value)) != len(value):
            raise ValueError("A day can appear only once in an opening-hours row")
        return value


class LocalEditorialLocationFields(BaseModel):
    name_uk: str = Field(min_length=2, max_length=255)
    name_en: str = Field(min_length=2, max_length=255)
    city_uk: str = Field(min_length=2, max_length=120)
    city_en: str = Field(min_length=2, max_length=120)
    address_uk: str = Field(min_length=3, max_length=500)
    address_en: str = Field(min_length=3, max_length=500)
    phone: str = Field(min_length=5, max_length=40)
    opening_hours: list[LocationOpeningHours] = Field(min_length=1, max_length=14)
    map_url: str = Field(min_length=8, max_length=2048)
    photo_url: str | None = Field(default=None, max_length=2048)
    photo_alt_uk: str | None = Field(default=None, max_length=255)
    photo_alt_en: str | None = Field(default=None, max_length=255)
    seo_title_uk: str | None = Field(default=None, max_length=255)
    seo_title_en: str | None = Field(default=None, max_length=255)
    seo_description_uk: str | None = Field(default=None, max_length=500)
    seo_description_en: str | None = Field(default=None, max_length=500)
    social_title_uk: str | None = Field(default=None, max_length=255)
    social_title_en: str | None = Field(default=None, max_length=255)
    social_description_uk: str | None = Field(default=None, max_length=500)
    social_description_en: str | None = Field(default=None, max_length=500)
    social_image_url: str | None = Field(default=None, max_length=2048)

    @field_validator("map_url")
    @classmethod
    def validate_map_url(cls, value: str) -> str:
        parsed = urlparse(value.strip())
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ValueError("Map link must be an absolute HTTP or HTTPS URL")
        return value.strip()

    @field_validator("photo_url", "social_image_url")
    @classmethod
    def validate_image_url(cls, value: str | None) -> str | None:
        if value is None or not value.strip():
            return None
        normalized = value.strip()
        if normalized.startswith("/") and not normalized.startswith("//"):
            return normalized
        parsed = urlparse(normalized)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ValueError("Image must use a site path or an absolute HTTP or HTTPS URL")
        return normalized


class LocalEditorialLocationCreate(LocalEditorialLocationFields):
    slug: str = Field(min_length=2, max_length=120)
    is_published: bool = False
    is_indexable: bool = True

    @field_validator("slug")
    @classmethod
    def validate_slug(cls, value: str) -> str:
        normalized = value.strip().lower()
        if not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", normalized):
            raise ValueError("Slug must contain lowercase Latin letters, numbers and single hyphens")
        return normalized

    @model_validator(mode="after")
    def require_photo_when_published(self) -> LocalEditorialLocationCreate:
        if self.is_published and not self.photo_url:
            raise ValueError("Published location pages require a photo")
        return self


class LocalEditorialLocationUpdate(BaseModel):
    name_uk: str | None = Field(default=None, min_length=2, max_length=255)
    name_en: str | None = Field(default=None, min_length=2, max_length=255)
    city_uk: str | None = Field(default=None, min_length=2, max_length=120)
    city_en: str | None = Field(default=None, min_length=2, max_length=120)
    address_uk: str | None = Field(default=None, min_length=3, max_length=500)
    address_en: str | None = Field(default=None, min_length=3, max_length=500)
    phone: str | None = Field(default=None, min_length=5, max_length=40)
    opening_hours: list[LocationOpeningHours] | None = Field(default=None, min_length=1, max_length=14)
    map_url: str | None = Field(default=None, min_length=8, max_length=2048)
    photo_url: str | None = Field(default=None, max_length=2048)
    photo_alt_uk: str | None = Field(default=None, max_length=255)
    photo_alt_en: str | None = Field(default=None, max_length=255)
    seo_title_uk: str | None = Field(default=None, max_length=255)
    seo_title_en: str | None = Field(default=None, max_length=255)
    seo_description_uk: str | None = Field(default=None, max_length=500)
    seo_description_en: str | None = Field(default=None, max_length=500)
    social_title_uk: str | None = Field(default=None, max_length=255)
    social_title_en: str | None = Field(default=None, max_length=255)
    social_description_uk: str | None = Field(default=None, max_length=500)
    social_description_en: str | None = Field(default=None, max_length=500)
    social_image_url: str | None = Field(default=None, max_length=2048)
    is_published: bool | None = None
    is_indexable: bool | None = None

    @field_validator("map_url")
    @classmethod
    def validate_map_url(cls, value: str | None) -> str | None:
        if value is None:
            return None
        parsed = urlparse(value.strip())
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ValueError("Map link must be an absolute HTTP or HTTPS URL")
        return value.strip()

    @field_validator("photo_url", "social_image_url")
    @classmethod
    def validate_image_url(cls, value: str | None) -> str | None:
        if value is None or not value.strip():
            return None
        normalized = value.strip()
        if normalized.startswith("/") and not normalized.startswith("//"):
            return normalized
        parsed = urlparse(normalized)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ValueError("Image must use a site path or an absolute HTTP or HTTPS URL")
        return normalized


class LocalEditorialLocationResponse(TimestampedResponse):
    id: int
    slug: str
    public_path: str
    name_uk: str
    name_en: str
    city_uk: str
    city_en: str
    address_uk: str
    address_en: str
    phone: str
    opening_hours: list[LocationOpeningHours]
    map_url: str
    photo_url: str | None
    photo_alt_uk: str | None
    photo_alt_en: str | None
    seo_title_uk: str | None
    seo_title_en: str | None
    seo_description_uk: str | None
    seo_description_en: str | None
    social_title_uk: str | None
    social_title_en: str | None
    social_description_uk: str | None
    social_description_en: str | None
    social_image_url: str | None
    is_published: bool
    is_indexable: bool
    content_updated_at: datetime


class LocalEditorialLocationSitemapEntry(BaseModel):
    url_path: str
    lastmod: str
    image_urls: list[str] | None = None


class LocalEditorialSeoOverrideUpdate(BaseModel):
    seo_title_uk: str | None = Field(default=None, max_length=255)
    seo_title_en: str | None = Field(default=None, max_length=255)
    seo_description_uk: str | None = Field(default=None, max_length=500)
    seo_description_en: str | None = Field(default=None, max_length=500)
    social_title_uk: str | None = Field(default=None, max_length=255)
    social_title_en: str | None = Field(default=None, max_length=255)
    social_description_uk: str | None = Field(default=None, max_length=500)
    social_description_en: str | None = Field(default=None, max_length=500)
    social_image_url: str | None = Field(default=None, max_length=2048)
    is_indexable: bool | None = None

    @field_validator("social_image_url")
    @classmethod
    def validate_social_image_url(cls, value: str | None) -> str | None:
        if value is None or not value.strip():
            return None
        normalized = value.strip()
        if normalized.startswith("/") and not normalized.startswith("//"):
            return normalized
        parsed = urlparse(normalized)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ValueError("Social image must use a site path or an absolute HTTP or HTTPS URL")
        return normalized


class LocalEditorialSeoOverrideResponse(ORMModel):
    target_type: Literal["master", "base_service"]
    target_id: int
    seo_title_uk: str | None = None
    seo_title_en: str | None = None
    seo_description_uk: str | None = None
    seo_description_en: str | None = None
    social_title_uk: str | None = None
    social_title_en: str | None = None
    social_description_uk: str | None = None
    social_description_en: str | None = None
    social_image_url: str | None = None
    is_indexable: bool
    content_updated_at: datetime


class LocalEditorialSeoSitemapEntry(BaseModel):
    target_type: Literal["master", "base_service"]
    target_id: int
    lastmod: datetime
