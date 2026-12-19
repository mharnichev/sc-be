"""Publish active master photos for Caddy. Files are immutable upload names."""
from __future__ import annotations

import asyncio
import fcntl
from functools import lru_cache
from hashlib import sha256
import json
import logging
import os
from pathlib import Path
import re
import shutil
import uuid

from sqlalchemy import or_, select, union_all

from app.core.config import settings
from app.core.database import AsyncSessionLocal
from app.models.booking import Master
from app.models.upload import Upload
from app.services.image_codec import _render_variants, atomic_write, photo_width

logger = logging.getLogger(__name__)
PHOTO = re.compile(r"^/media/barbers/([a-z0-9_-]+-[0-9a-f]{32}\.(?:webp|jpg|png))$")
AVATAR = re.compile(r"^/media/barbers/avatars/([a-z0-9_-]+-[0-9a-f]{32}\.(?:webp|jpg|png))$")
ORIGINAL = re.compile(r"^/media/barbers/(?:avatars/)?[a-zA-Z0-9_-]+\.(?:webp|jpe?g|png)$")
PHOTO_WIDTHS = (160, 480, 800, 1200)
VERSION = 2


@lru_cache(maxsize=256)
def _photo_width(path: Path, size: int, modified_ns: int) -> int:
    return photo_width(path)


def source_for(url: str, file_path: str, uploads: Path) -> Path | None:
    if not ORIGINAL.fullmatch(url):
        return None
    expected = uploads.resolve() / url.removeprefix("/media/")
    source = Path(file_path)
    try:
        if source.is_symlink() or source.resolve(strict=True) != expected.absolute():
            return None
        if not source.resolve(strict=True).is_relative_to(uploads.resolve() / "barbers"):
            return None
        return source if source.is_file() else None
    except (OSError, RuntimeError):
        return None


def _publish_original(source: Path, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_name(f".{destination.name}.{uuid.uuid4().hex}")
    try:
        # The publication directory and uploads share a filesystem in production.
        try:
            os.link(source, temporary)
        except OSError:
            shutil.copy2(source, temporary)
        os.replace(temporary, destination)
    finally:
        temporary.unlink(missing_ok=True)


def _published(url: str, source: Path, uploads: Path, widths: tuple[int, ...]) -> bool:
    root = uploads / ".published-media"
    state = root / "state" / (url.removeprefix("/media/barbers/").replace("/", "_") + ".json")
    try:
        stat = source.stat()
        return (
            json.loads(state.read_text()) == [VERSION, stat.st_size, stat.st_mtime_ns]
            and (root / "original" / url.lstrip("/")).is_file()
            and all((root / "variants" / source.name / f"{width}.webp").is_file() for width in widths)
        )
    except (OSError, ValueError):
        return False


def published_master_metadata(
    photos: list[tuple[str | None, str | None, str | None]],
    avatars: list[tuple[str | None, str | None, str | None]],
) -> tuple[dict[str, int], dict[str, str]]:
    uploads = Path(settings.upload_dir).resolve()
    photo_widths = {}
    avatar_thumbnails = {}
    for entries, pattern, is_photo in ((photos, PHOTO, True), (avatars, AVATAR, False)):
        for url, file_url, file_path in entries:
            if url and file_url is None and file_path is None:
                # Legacy records can have a public URL without an upload row.
                file_url, file_path = url, str(uploads / url.removeprefix("/media/"))
            if not url or url != file_url or not file_path or not pattern.fullmatch(url):
                continue
            source = source_for(url, file_path, uploads)
            if source is None:
                continue
            try:
                if is_photo:
                    stat = source.stat()
                    width = _photo_width(source, stat.st_size, stat.st_mtime_ns)
                    if width > 800 and _published(url, source, uploads, PHOTO_WIDTHS):
                        photo_widths[url] = width
                elif _published(url, source, uploads, (160,)):
                    avatar_thumbnails[url] = f"/media/display/v{VERSION}/{url.removeprefix('/media/')}/160.webp"
            except (OSError, ValueError):
                continue
    return photo_widths, avatar_thumbnails


def publish_files(entries: list[tuple[str, str]], uploads: Path, *, strict: bool = False) -> None:
    root = uploads / ".published-media"
    sources = [(url, source) for url, path in entries if (source := source_for(url, path, uploads))]
    if strict and len(sources) != len(entries):
        raise RuntimeError("Active master media missing or inconsistent")
    keep: set[Path] = set()
    publications = []
    for url, source in sources:
        original = root / "original" / url.lstrip("/")
        state = root / "state" / (url.removeprefix("/media/barbers/").replace("/", "_") + ".json")
        variants = []
        try:
            if PHOTO.fullmatch(url):
                width = photo_width(source)
                widths = PHOTO_WIDTHS if width > 800 else (160,)
            elif AVATAR.fullmatch(url):
                widths = (160,)
            else:
                widths = ()
            variants = [(width, root / "variants" / source.name / f"{width}.webp") for width in widths]
        except (OSError, ValueError):
            logger.exception("Could not inspect barber photo")
        keep.update((original, state, *(path for _, path in variants)))
        publications.append((source, original, state, variants))

    # Revoke removed photos even if rendering a new photo fails.
    for directory in ("original", "variants", "state"):
        base = root / directory
        if base.exists():
            for path in base.rglob("*"):
                if path.is_file() and path not in keep:
                    path.unlink()

    for source, original, state, variants in publications:
        try:
            stat = source.stat()
            fingerprint = json.dumps([VERSION, stat.st_size, stat.st_mtime_ns]).encode()
            if (original.is_file() and state.is_file() and state.read_bytes() == fingerprint
                    and all(path.is_file() for _, path in variants)):
                continue
            # Originals remain available even if a display variant cannot be generated.
            _publish_original(source, original)
            if variants:
                paths = dict(variants)
                for width, variant in _render_variants(source, tuple(paths), publication=True):
                    atomic_write(paths[width], variant.body)
            atomic_write(state, fingerprint)
        except (OSError, ValueError):
            if strict:
                raise
            logger.exception("Could not publish barber photo")

    # Invalidate both home snapshots across workers once the new files are ready.
    revision = root / "barbers.revision"
    generation = sha256(json.dumps([VERSION, sorted(url for url, _ in sources)]).encode()).hexdigest().encode()
    if not revision.is_file() or revision.read_bytes() != generation:
        atomic_write(revision, generation)


async def sync_published_barber_media(*, strict: bool = False) -> None:
    uploads = Path(settings.upload_dir).resolve()
    root = uploads / ".published-media"
    root.mkdir(parents=True, exist_ok=True)
    # Serialize writers across API slots and the scheduler. Query after acquiring
    # the lock so an older publication cannot overwrite a newer one.
    with (root / ".lock").open("a") as lock:
        for attempt in range(1200):
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                await asyncio.sleep(0.1)
        else:
            raise TimeoutError("Barber media publication is busy")
        try:
            async with AsyncSessionLocal() as session:
                photos = select(Master.photo_url.label("url"), Upload.file_path).outerjoin(
                    Upload, Master.photo_upload_id == Upload.id
                ).where(
                    Master.is_active.is_(True), Master.photo_url.is_not(None),
                    or_(Master.photo_upload_id.is_(None), Master.photo_url == Upload.file_url),
                )
                avatars = select(Master.avatar_url.label("url"), Upload.file_path).outerjoin(
                    Upload, Master.avatar_upload_id == Upload.id
                ).where(
                    Master.is_active.is_(True), Master.avatar_url.is_not(None),
                    or_(Master.avatar_upload_id.is_(None), Master.avatar_url == Upload.file_url),
                )
                rows = (await session.execute(union_all(photos, avatars))).all()
            # Finish filesystem work before releasing the lock on cancellation.
            entries = [
                (r.url, r.file_path or str(uploads / r.url.removeprefix("/media/")))
                for r in rows if ORIGINAL.fullmatch(r.url)
            ]
            work = asyncio.create_task(asyncio.to_thread(publish_files, entries, uploads, strict=strict))
            try:
                await asyncio.shield(work)
            except asyncio.CancelledError:
                await work
                raise
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


async def refresh_published_barber_media() -> None:
    try:
        await sync_published_barber_media()
    except Exception:
        # The scheduler retries after a committed update or a process crash.
        logger.exception("Barber media publication failed")


async def publication_loop(stopping: asyncio.Event) -> None:
    while not stopping.is_set():
        await refresh_published_barber_media()
        try:
            await asyncio.wait_for(stopping.wait(), timeout=60)
        except TimeoutError:
            pass


if __name__ == "__main__":
    asyncio.run(sync_published_barber_media(strict=True))
