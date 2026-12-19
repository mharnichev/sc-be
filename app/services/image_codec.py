from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
from io import BytesIO
import os
from pathlib import Path
from typing import Iterator
import uuid

from PIL import Image, ImageOps

from app.core.config import settings

_FORMATS = {".jpg": "JPEG", ".jpeg": "JPEG", ".png": "PNG", ".webp": "WEBP"}
_MAX_SOURCE_BYTES = min(settings.max_upload_size_bytes, 20 * 1024 * 1024)
_MAX_DIMENSION = 8192
_MAX_PIXELS = 25_000_000
_MAX_ASPECT_RATIO = 4
_MAX_CACHE_ENTRY_BYTES = 4 * 1024 * 1024


def atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}")
    try:
        temporary.write_bytes(data)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def photo_width(path: Path) -> int:
    if not 0 < path.stat().st_size <= _MAX_SOURCE_BYTES:
        raise ValueError("Unsupported image size")
    try:
        with Image.open(path, formats=tuple(_FORMATS.values())) as image:
            _validate_header(image, path)
            return image.height if image.getexif().get(274) in {5, 6, 7, 8} else image.width
    except (Image.DecompressionBombError, SyntaxError, TypeError) as exc:
        raise ValueError("Invalid image") from exc


def _validate_header(image: Image.Image, path: Path) -> None:
    if image.format != _FORMATS[path.suffix.lower()] or getattr(image, "is_animated", False):
        raise ValueError("Unsupported image format")
    if (max(image.size) > _MAX_DIMENSION or image.width * image.height > _MAX_PIXELS
            or min(image.size) <= 0 or max(image.size) / min(image.size) > _MAX_ASPECT_RATIO):
        raise ValueError("Unsupported image dimensions")
    if image.mode not in {"RGB", "RGBA", "P", "L", "LA"}:
        raise ValueError("Unsupported image mode")
    if image.info.get("icc_profile") and image.mode not in {"RGB", "RGBA", "P"}:
        raise ValueError("Unsupported image profile")


def _render_variants(
    path: Path, widths: tuple[int, ...], *, publication: bool = False,
) -> Iterator[tuple[int, "CachedVariant"]]:
    source_size = path.stat().st_size
    if source_size <= 0 or source_size > _MAX_SOURCE_BYTES:
        raise ValueError("Unsupported image size")
    try:
        with Image.open(path, formats=tuple(_FORMATS.values())) as source:
            _validate_header(source, path)
            icc_profile = source.info.get("icc_profile")
            preserve_pixels = source.format == "PNG"
            image = ImageOps.exif_transpose(source)
            image.load()
        if "A" in image.getbands() or "transparency" in image.info:
            image = image.convert("RGBA")
        else:
            image = image.convert("RGB")
        try:
            for width in widths:
                resized = image
                if image.width > width:
                    height = max(1, round(image.height * width / image.width))
                    resized = image.resize((width, height), Image.Resampling.LANCZOS, reducing_gap=3.0)
                try:
                    output = BytesIO()
                    # Preserve originals and use lossless WebP for PNG sources.
                    resized.save(
                        output, format="WEBP", lossless=not publication or preserve_pixels, quality=92,
                        method=4 if publication else 2, exact=True, icc_profile=icc_profile or b"",
                    )
                    body = output.getvalue()
                    if not body or len(body) > _MAX_CACHE_ENTRY_BYTES:
                        raise ValueError("Unsupported image size")
                    yield width, CachedVariant(body, f'"{sha256(body).hexdigest()}"')
                finally:
                    if resized is not image:
                        resized.close()
        finally:
            image.close()
    except (Image.DecompressionBombError, OSError, SyntaxError, ValueError, TypeError) as exc:
        raise ValueError("Invalid image") from exc


def _render_variant(path: Path, width: int, *, publication: bool = False) -> "CachedVariant":
    return next(_render_variants(path, (width,), publication=publication))[1]


@dataclass(frozen=True)
class CachedVariant:
    body: bytes
    etag: str
