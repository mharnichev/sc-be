from __future__ import annotations

import asyncio
import logging
import re
import uuid
from pathlib import Path

from fastapi import HTTPException, UploadFile, status
from PIL import Image, UnidentifiedImageError
from sqlalchemy.exc import DataError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.upload import Upload
from app.services.published_product_media import PUBLIC_IMAGE, publish_variants, remove_variants

logger = logging.getLogger(__name__)

IMAGE_FORMATS = {
    "JPEG": ("image/jpeg", ".jpg"),
    "PNG": ("image/png", ".png"),
    "WEBP": ("image/webp", ".webp"),
    "GIF": ("image/gif", ".gif"),
}
DEFAULT_ALLOWED_FORMATS = frozenset(IMAGE_FORMATS)


def _safe_file_stem(file_name: str) -> str:
    stem = Path(file_name).stem.strip().lower()
    stem = re.sub(r"[^a-z0-9_-]+", "-", stem).strip("-")
    return stem or "upload"


async def save_image_upload(
    file: UploadFile,
    *,
    folder: str,
    allowed_formats: set[str] | frozenset[str] | None = None,
) -> dict:
    """Persist a validated image and return storage metadata.

    The file is streamed to a temporary path first.  Pillow then validates the
    actual bytes and determines the canonical MIME type and extension; the
    client supplied MIME type is only accepted when it agrees with that
    detected format.  Callers can narrow the formats for a particular use
    case (for example, product galleries do not accept GIF).
    """
    configured_formats = DEFAULT_ALLOWED_FORMATS if allowed_formats is None else allowed_formats
    allowed = {item.upper() for item in configured_formats}
    if not allowed:
        raise ValueError("At least one image format must be allowed")
    unsupported = allowed.difference(IMAGE_FORMATS)
    if unsupported:
        raise ValueError(f"Unsupported image formats: {', '.join(sorted(unsupported))}")

    client_content_type = (file.content_type or "").lower()
    allowed_mime_types = {IMAGE_FORMATS[item][0] for item in allowed}
    allowed_format_names = ", ".join(sorted(allowed))
    if client_content_type and client_content_type not in allowed_mime_types:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Only {allowed_format_names} images are supported",
        )

    safe_name = _safe_file_stem(file.filename or "upload")
    relative_folder = Path(folder)
    if relative_folder.is_absolute() or ".." in relative_folder.parts:
        raise ValueError("Upload folder must be a relative path")

    upload_root = Path(settings.upload_dir)
    destination_dir = upload_root / relative_folder
    destination_dir.mkdir(parents=True, exist_ok=True)
    unique_name = f"{safe_name}-{uuid.uuid4().hex}"
    temporary_path = destination_dir / f".{unique_name}.uploading"
    destination = None

    size = 0
    try:
        with temporary_path.open("wb") as output:
            while chunk := await file.read(1024 * 1024):
                size += len(chunk)
                if size > settings.max_upload_size_bytes:
                    raise HTTPException(
                        status_code=status.HTTP_413_CONTENT_TOO_LARGE,
                        detail="Uploaded file is too large",
                    )
                output.write(chunk)

        try:
            with Image.open(temporary_path, formats=sorted(allowed)) as image:
                detected_format = (image.format or "").upper()
                image.verify()
        except (EOFError, OSError, SyntaxError, UnidentifiedImageError, ValueError) as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Uploaded file is not a valid image",
            ) from exc

        if detected_format not in allowed:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Only {allowed_format_names} images are supported",
            )

        canonical_content_type, extension = IMAGE_FORMATS[detected_format]
        if client_content_type and client_content_type != canonical_content_type:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Uploaded MIME type does not match the image content",
            )

        stored_name = f"{unique_name}{extension}"
        relative_path = relative_folder / stored_name
        destination = upload_root / relative_path
        temporary_path.replace(destination)
        url_prefix = settings.upload_url_prefix.rstrip("/")
        file_url = f"{url_prefix}/{relative_path.as_posix()}"
        if (folder == "images" or folder.startswith("products/")) and PUBLIC_IMAGE.fullmatch(file_url):
            try:
                await asyncio.to_thread(publish_variants, file_url, str(destination), upload_root.resolve())
            except (OSError, ValueError):
                # The original is still valid. The publication job retries it.
                logger.exception("Could not publish image variants")
        return {
            "file_name": file.filename or stored_name,
            "file_path": str(destination),
            "file_url": file_url,
            "content_type": canonical_content_type,
            "size": size,
        }
    except Exception:
        temporary_path.unlink(missing_ok=True)
        if destination is not None:
            destination.unlink(missing_ok=True)
        raise


async def persist_image_upload(session: AsyncSession, file: UploadFile, *, folder: str) -> Upload:
    """Persist metadata, removing the new file only after a definite rollback."""
    upload_data = await save_image_upload(file, folder=folder)
    commit_started = False
    try:
        upload = Upload(**upload_data)
        session.add(upload)
        await session.flush()
        commit_started = True
        await session.commit()
    except Exception as exc:
        try:
            await session.rollback()
        except Exception:
            logger.exception("Upload rollback failed; retaining the new file")
        else:
            commit_rejected = isinstance(exc, (IntegrityError, DataError)) and not exc.connection_invalidated
            if not commit_started or commit_rejected:
                try:
                    delete_upload_file(upload_data["file_path"])
                except Exception:
                    logger.exception("Failed to remove the new file after upload rollback")
        raise
    await session.refresh(upload)
    return upload


def delete_upload_file(file_path: str | None) -> None:
    if not file_path:
        return
    path = Path(file_path)
    try:
        upload_root = Path(settings.upload_dir).resolve()
        resolved_path = path.resolve()
    except (OSError, RuntimeError):
        return
    if not resolved_path.is_relative_to(upload_root):
        return
    path.unlink(missing_ok=True)
    remove_variants(path, upload_root)
