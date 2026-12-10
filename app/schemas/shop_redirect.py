from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field


class ShopRedirectCreate(BaseModel):
    source_path: str = Field(min_length=1, max_length=500)
    target_path: str = Field(min_length=1, max_length=500)


class ShopRedirectUpdate(BaseModel):
    source_path: str | None = Field(default=None, min_length=1, max_length=500)
    target_path: str | None = Field(default=None, min_length=1, max_length=500)
    is_active: bool | None = None


class ShopRedirectResponse(BaseModel):
    id: int
    source_path: str
    target_path: str | None
    origin: Literal["manual", "automatic"]
    is_active: bool
    created_at: datetime


class ShopRedirectListResponse(BaseModel):
    items: list[ShopRedirectResponse]
    total: int


class ShopRedirectResolution(BaseModel):
    location: str
