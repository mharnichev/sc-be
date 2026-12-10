from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field


RedirectSection = Literal["shop", "blog", "barbershop"]
RedirectSectionFilter = RedirectSection | None


class SiteRedirectCreate(BaseModel):
    source_path: str = Field(min_length=1, max_length=500)
    target_path: str = Field(min_length=1, max_length=500)


class SiteRedirectUpdate(BaseModel):
    source_path: str | None = Field(default=None, min_length=1, max_length=500)
    target_path: str | None = Field(default=None, min_length=1, max_length=500)
    is_active: bool | None = None


class SiteRedirectResponse(BaseModel):
    id: int
    section: RedirectSection
    source_path: str
    target_path: str | None
    origin: Literal["manual", "automatic"]
    is_active: bool
    created_at: datetime


class SiteRedirectListResponse(BaseModel):
    items: list[SiteRedirectResponse]
    total: int


class SiteRedirectResolution(BaseModel):
    location: str
