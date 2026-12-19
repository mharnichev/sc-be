from __future__ import annotations

import asyncio
from collections import OrderedDict
from enum import IntEnum
from functools import lru_cache
from pathlib import Path
import re

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import run_in_threadpool
from PIL import Image

from app.core.config import settings
from app.core.database import get_db_session
from app.models.booking import Master
from app.models.upload import Upload
from app.services.image_codec import (
    CachedVariant, _MAX_SOURCE_BYTES, _render_variant, photo_width,
)

public_router = APIRouter(prefix="/barber-photos")


class VariantWidth(IntEnum):
    W160 = 160
    W480 = 480
    W800 = 800


_FILENAME = re.compile(r"^[a-z0-9_-]+-[0-9a-f]{32}\.(?:webp|jpg|png)$")
_MAX_CACHE_ENTRIES = 64
_MAX_CACHE_BYTES = 16 * 1024 * 1024


def _source_path(file_path: str, filename: str) -> Path:
    barber_root = Path(settings.upload_dir).resolve(strict=True) / "barbers"
    source = Path(file_path)
    if source.name != filename or source.is_symlink():
        raise FileNotFoundError
    source = source.resolve(strict=True)
    if source.parent != barber_root or not source.is_file():
        raise FileNotFoundError
    return source




VariantKey = tuple[int, int, int, int]


class VariantCache:
    """One event loop per worker. Only the image codec runs on worker threads."""

    def __init__(self) -> None:
        self._entries: OrderedDict[VariantKey, CachedVariant] = OrderedDict()
        self._inflight: dict[VariantKey, asyncio.Task[CachedVariant]] = {}
        self._size = 0
        self._render_limit = asyncio.Semaphore(2)

    async def get(self, key: VariantKey, path: Path, width: int) -> CachedVariant:
        if cached := self._entries.get(key):
            self._entries.move_to_end(key)
            return cached
        task = self._inflight.get(key)
        if task is None:
            task = asyncio.create_task(self._render_and_store(key, path, width))
            self._inflight[key] = task
            # A disconnected client must not cancel the shared render.
            task.add_done_callback(lambda done: None if done.cancelled() else done.exception())
        return await asyncio.shield(task)

    async def _render_and_store(self, key: VariantKey, path: Path, width: int) -> CachedVariant:
        try:
            async with self._render_limit:
                variant = await run_in_threadpool(_render_variant, path, width)
            self._entries[key] = variant
            self._size += len(variant.body)
            while self._size > _MAX_CACHE_BYTES or len(self._entries) > _MAX_CACHE_ENTRIES:
                _, oldest = self._entries.popitem(last=False)
                self._size -= len(oldest.body)
            return variant
        finally:
            self._inflight.pop(key, None)


_variants = VariantCache()


@lru_cache(maxsize=256)
def _photo_width(photo_url: str, file_path: str) -> int:
    filename = photo_url.removeprefix(f"{settings.upload_url_prefix.rstrip('/')}/barbers/")
    if not _FILENAME.fullmatch(filename):
        raise ValueError("Unsupported photo URL")
    path = _source_path(file_path, filename)
    return photo_width(path)


def public_master_photo_widths(entries: list[tuple[str | None, str | None, str | None]]) -> dict[str, int]:
    widths: dict[str, int] = {}
    for photo_url, file_url, file_path in entries:
        if not photo_url or photo_url != file_url or not file_path:
            continue
        try:
            width = _photo_width(photo_url, file_path)
        except (Image.DecompressionBombError, OSError, RuntimeError, SyntaxError, TypeError, ValueError):
            continue
        if width > 800:
            widths[photo_url] = width
    return widths


def _not_modified(header: str | None, etag: str) -> bool:
    return bool(header) and any(
        item.strip() == "*" or item.strip().removeprefix("W/") == etag
        for item in header.split(",")
    )


@public_router.get("/{filename}", response_class=Response)
@public_router.head("/{filename}", response_class=Response, include_in_schema=False)
async def get_public_barber_photo_variant(
    filename: str,
    request: Request,
    width: VariantWidth = Query(..., description="Variant width"),
    session: AsyncSession = Depends(get_db_session),
) -> Response:
    if not _FILENAME.fullmatch(filename):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Photo not found")
    expected_url = f"{settings.upload_url_prefix.rstrip('/')}/barbers/{filename}"
    upload = (
        await session.execute(
            select(Upload.id, Upload.file_path)
            .join(Master, Master.photo_upload_id == Upload.id)
            .where(
                Master.is_active.is_(True),
                Master.photo_url == Upload.file_url,
                Upload.file_url == expected_url,
            )
            .limit(1)
        )
    ).one_or_none()
    # Release the DB connection before waiting for a CPU-intensive render.
    await session.close()
    if upload is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Photo not found")

    try:
        path = await run_in_threadpool(_source_path, upload.file_path, filename)
        stat = await run_in_threadpool(path.stat)
    except (OSError, RuntimeError, ValueError):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Photo not found") from None
    if stat.st_size <= 0 or stat.st_size > _MAX_SOURCE_BYTES:
        raise HTTPException(status_code=status.HTTP_413_CONTENT_TOO_LARGE, detail="Photo is too large")

    try:
        variant = await _variants.get((upload.id, stat.st_size, stat.st_mtime_ns, width), path, width)
    except ValueError:
        raise HTTPException(status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE, detail="Photo is not a supported image") from None

    headers = {
        "Cache-Control": "public, max-age=300, stale-while-revalidate=60, no-transform",
        "ETag": variant.etag,
        "X-Content-Type-Options": "nosniff",
        "Content-Disposition": f'inline; filename="{Path(filename).stem}-{width}.webp"',
    }
    if _not_modified(request.headers.get("if-none-match"), variant.etag):
        return Response(status_code=status.HTTP_304_NOT_MODIFIED, headers=headers)

    headers["Content-Length"] = str(len(variant.body))
    return Response(
        content=b"" if request.method == "HEAD" else variant.body,
        media_type="image/webp",
        headers=headers,
    )
