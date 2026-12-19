"""Publish bounded, static responsive copies of public product and content images."""
from __future__ import annotations

import asyncio
from functools import lru_cache
import json
import logging
import os
from pathlib import Path
import re
import shutil
from typing import TypedDict

from sqlalchemy import select

from app.core.config import settings
from app.core.database import AsyncSessionLocal
from app.models.upload import Upload
from app.services.image_codec import _render_variants, atomic_write, photo_width

logger = logging.getLogger(__name__)
PUBLIC_IMAGE = re.compile(r"^/media/(?:products|images)/(?:[a-zA-Z0-9_-]+/)*[a-zA-Z0-9_-]+\.(?:webp|jpe?g|png)$")
WIDTHS = (160, 320, 640, 960, 1440)
VERSION = 1


class PublishedImageCandidates(TypedDict):
    widths: list[int]
    original_width: int | None
    version: int


def variant_directory(url: str, uploads: Path) -> Path:
    if not PUBLIC_IMAGE.fullmatch(url):
        raise ValueError("Unsupported public image URL")
    return uploads / ".published-media" / "product-variants" / url.lstrip("/")


def publish_variants(url: str, file_path: str, uploads: Path) -> bool:
    directory = variant_directory(url, uploads)
    expected = uploads.resolve() / url.removeprefix("/media/")
    source = Path(file_path)
    if source.is_symlink() or source.resolve(strict=True) != expected.resolve(strict=True):
        raise ValueError("Image path does not match its public URL")
    if source.resolve(strict=True) != expected.absolute():
        raise ValueError("Image is outside the upload directory")
    stat = source.stat()
    fingerprint = [VERSION, stat.st_size, stat.st_mtime_ns]
    manifest = directory / "manifest.json"
    try:
        previous = json.loads(manifest.read_text())
        if previous["fingerprint"] == fingerprint and all(
            (directory / f"{width}.webp").is_file() for width in previous["variants"]
        ):
            return False
    except (OSError, ValueError, KeyError, TypeError):
        pass

    manifest.unlink(missing_ok=True)
    try:
        width = photo_width(source)
        variants = [size for size in WIDTHS if size <= width]
        # Publish the manifest last. Catalog responses only advertise completed files.
        if variants:
            for size, variant in _render_variants(source, tuple(variants), publication=True):
                atomic_write(directory / f"{size}.webp", variant.body)
    except ValueError:
        logger.warning("Unsupported responsive image: %s", url)
        width, variants = 0, []
    atomic_write(manifest, json.dumps({
        "fingerprint": fingerprint, "width": width, "variants": variants,
    }).encode())
    os.utime(uploads / ".published-media/product-variants")
    return True


def media_revision() -> int:
    try:
        return (Path(settings.upload_dir) / ".published-media/product-variants").stat().st_mtime_ns
    except OSError:
        return 0


@lru_cache(maxsize=16384)
def _candidates(url: str, revision: int) -> tuple[tuple[int, ...], int | None] | None:
    directory = variant_directory(url, Path(settings.upload_dir))
    try:
        manifest = json.loads((directory / "manifest.json").read_text())
        widths = manifest["variants"]
        original_width = manifest["width"]
        if not widths or manifest["fingerprint"][0] != VERSION:
            return None
        original = original_width if widths[-1] < original_width <= 2400 else None
        return (tuple(widths), original) if len(widths) > 1 or original else None
    except (OSError, ValueError, KeyError, TypeError):
        return None


def image_candidates(urls: list[str]) -> dict[str, PublishedImageCandidates]:
    result = {}
    uploads = Path(settings.upload_dir)
    for url in urls:
        if PUBLIC_IMAGE.fullmatch(url):
            try:
                revision = (variant_directory(url, uploads) / "manifest.json").stat().st_mtime_ns
            except OSError:
                continue
            candidates = _candidates(url, revision)
            if candidates:
                widths, original = candidates
                result[url] = {"widths": list(widths), "original_width": original, "version": VERSION}
    return result


def remove_variants(file_path: Path, uploads: Path) -> None:
    try:
        relative = file_path.resolve().relative_to(uploads.resolve())
        url = f"/media/{relative.as_posix()}"
        if not PUBLIC_IMAGE.fullmatch(url):
            return
        directory = variant_directory(url, uploads)
        if directory.exists():
            shutil.rmtree(directory)
            os.utime(uploads / ".published-media/product-variants")
    except (OSError, ValueError):
        logger.exception("Could not remove published image variants")


async def product_publication_loop(stopping: asyncio.Event) -> None:
    cursor = 0
    retry = {}
    uploads = Path(settings.upload_dir).resolve()

    async def publish(row) -> bool:
        try:
            created = await asyncio.to_thread(publish_variants, row.file_url, row.file_path, uploads)
            if created:
                # Keep historical backfill from monopolizing the job owner.
                await asyncio.sleep(1)
            return True
        except (OSError, ValueError):
            logger.exception("Could not publish image variants for upload %s", row.id)
            return False

    # Imported galleries may reference files without a matching Upload row.
    # Walk public trees once per scheduler start, outside request handling.
    for folder in ("products", "images"):
        for parent, _, names in os.walk(uploads / folder):
            if stopping.is_set():
                return
            for name in names:
                if stopping.is_set():
                    return
                source = Path(parent) / name
                url = "/media/" + source.relative_to(uploads).as_posix()
                if PUBLIC_IMAGE.fullmatch(url):
                    try:
                        if await asyncio.to_thread(publish_variants, url, str(source), uploads):
                            await asyncio.sleep(1)
                    except (OSError, ValueError):
                        logger.exception("Could not publish imported image %s", url)
    while not stopping.is_set():
        try:
            async with AsyncSessionLocal() as session:
                rows = (await session.execute(
                    select(Upload.id, Upload.file_url, Upload.file_path)
                    .where(Upload.id > cursor)
                    .order_by(Upload.id).limit(256)
                )).all()
            if not rows:
                # New uploads publish synchronously. Retry failures without
                # scanning every historical upload again on each idle cycle.
                for upload_id, row in list(retry.items()):
                    if stopping.is_set():
                        break
                    if await publish(row):
                        del retry[upload_id]
                try:
                    await asyncio.wait_for(stopping.wait(), timeout=300)
                except TimeoutError:
                    pass
                continue
            for row in rows:
                if stopping.is_set():
                    break
                if PUBLIC_IMAGE.fullmatch(row.file_url or ""):
                    if not await publish(row):
                        retry[row.id] = row
                cursor = row.id
        except Exception:
            logger.exception("Product image publication failed")
            try:
                await asyncio.wait_for(stopping.wait(), timeout=30)
            except TimeoutError:
                pass
