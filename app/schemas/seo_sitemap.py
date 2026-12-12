from datetime import datetime
from typing import Literal

from pydantic import BaseModel


SitemapEntityType = Literal["product", "category"]


class SitemapBucket(BaseModel):
    entity_type: SitemapEntityType
    bucket: int
    count: int
    version: str
    lastmod: datetime | None = None


class SitemapManifest(BaseModel):
    version: str
    items: list[SitemapBucket]


class SitemapEntry(BaseModel):
    url_path: str
    lastmod: datetime | None = None
    image_urls: list[str] | None = None


class SitemapSnapshot(BaseModel):
    version: str
    items: list[SitemapEntry]
    lastmod: datetime | None = None


class RecentProductPage(BaseModel):
    url_path: str
    lastmod: datetime
