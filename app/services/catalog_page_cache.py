"""Small per-worker cache for anonymous reads of the first catalogue page."""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from collections.abc import AsyncIterator, Iterable
from datetime import UTC, datetime, timedelta

from fastapi import Request
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.schemas.common import PaginatedResponse
from app.schemas.product import (
    CatalogListingResponse, ProductCardCatalogResponse, ProductCatalogResponse, ShopProductCardResponse,
)
from app.services.catalog_assembly import new_product_until
from app.services.published_product_media import media_revision

CatalogPage = (
    ProductCatalogResponse | ProductCardCatalogResponse | CatalogListingResponse | PaginatedResponse[ShopProductCardResponse]
)
_MAX_PAGES = 16
_MAX_PAGE_BYTES = 256 * 1024
_MAX_AGE = timedelta(seconds=60)
_PUBLIC_PARAMS = {
    "limit", "offset", "page_size", "view", "ordering", "sort", "category", "brand", "type",
    "attribute", "in_stock", "is_top", "has_discount", "priceMin", "priceMax",
}

# Read all slots in the same REPEATABLE READ snapshot as the page. A single
# maximum would miss an older transaction that commits after a newer one.
# Time-based promotions can change the result without a commit.
_REVISION = text("""
    SELECT current_database(), current_schema(), pg_postmaster_start_time(),
           ARRAY(SELECT revision FROM catalog_cache_revision ORDER BY slot),
           pg_current_xact_id_if_assigned() IS NOT NULL,
           (SELECT min(edge) FROM shop_promotions
            CROSS JOIN LATERAL (VALUES (starts_at), (ends_at)) AS edges(edge)
            WHERE is_active AND trigger = 'automatic' AND edge > :now)
""")


class CatalogPageSlot:
    def __init__(self) -> None:
        self.lock = asyncio.Lock()
        self.page: CatalogPage | None = None
        self.revision: tuple = ()
        self.started_at: datetime
        self.expires_at: datetime

    async def read(self, session: AsyncSession) -> CatalogPage | None:
        now = datetime.now(UTC)
        row = (await session.execute(_REVISION, {"now": now})).one()
        revision, has_writes, next_promotion = (*row[:4], media_revision()), row[4], row[5]
        if (
            not has_writes and self.page is not None and self.revision == revision
            and self.started_at <= now and datetime.now(UTC) < self.expires_at
        ):
            return self.page
        self.page = None
        self.revision = revision
        self.started_at = now
        self.expires_at = now if has_writes else now + _MAX_AGE
        if next_promotion is not None:
            self.expires_at = min(self.expires_at, next_promotion)
        return None

    def store(self, page: CatalogPage, created_dates: Iterable[datetime]) -> None:
        for created in created_dates:
            for edge in (created, new_product_until(created)):
                if self.started_at < edge < self.expires_at:
                    self.expires_at = edge
        if datetime.now(UTC) < self.expires_at and len(page.model_dump_json().encode()) <= _MAX_PAGE_BYTES:
            self.page = page


_pages: OrderedDict[tuple[str, bytes], CatalogPageSlot] = OrderedDict()


async def catalog_page_slot(request: Request) -> AsyncIterator[CatalogPageSlot | None]:
    query = request.query_params
    path, raw = request.scope["path"], request.scope["query_string"]
    if (
        "authorization" in request.headers or "cookie" in request.headers
        or len(raw) > 512 or query.get("offset", "0") != "0"
        or (not path.endswith("/catalog") and query.get("view") != "card")
        or not _PUBLIC_PARAMS.issuperset(query)
    ):
        yield None
        return

    key = (path, raw)
    slot = _pages.get(key)
    if slot is None:
        if len(_pages) >= _MAX_PAGES:
            _pages.popitem(last=False)
        slot = _pages[key] = CatalogPageSlot()
    else:
        _pages.move_to_end(key)
    # Wait before checking out a connection. A waiter always checks its own
    # snapshot, even if a concurrent request has just filled this slot.
    async with slot.lock:
        yield slot
