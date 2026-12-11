from __future__ import annotations

import re
from decimal import Decimal

from slugify import slugify


BUILTIN_FACET_SLUGS = frozenset({"brand", "type"})
PUBLIC_RESERVED_FACET_SLUGS = BUILTIN_FACET_SLUGS | frozenset({
    "attribute",
    "category",
    "has-discount",
    "hasdiscount",
    "in-stock",
    "instock",
    "is-top",
    "istop",
    "limit",
    "offset",
    "ordering",
    "page",
    "page-size",
    "price",
    "price-max",
    "price-min",
    "pricemax",
    "pricemin",
    "sort",
    "view",
})

SIZE_FILTER_GROUP_SLUGS = frozenset(
    slugify(name)
    for name in ("Розмір", "Размер", "Об’єм", "Объем", "Обсяг", "size", "volume")
)
_MEASUREMENT = re.compile(r"(\d+(?:[.,]\d+)?)\s*(мл|ml|л|l|г|g|кг|kg)\.?", re.IGNORECASE)
_SAFE_SLUG = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*\Z")


def catalog_slug(value: str) -> str:
    slug = slugify(value, lowercase=True).strip("-")
    if not slug or len(slug) > 255 or _SAFE_SLUG.fullmatch(slug) is None:
        raise ValueError("A safe catalog slug could not be generated")
    return slug


def canonical_attribute_value(attribute_slug: str, display_name: str) -> tuple[str, str]:
    display_name = display_name.strip()
    if len(display_name) > 255:
        raise ValueError("Catalog value names cannot exceed 255 characters")
    if attribute_slug in SIZE_FILTER_GROUP_SLUGS:
        match = _MEASUREMENT.fullmatch(display_name.strip())
        if match is not None:
            amount = Decimal(match[1].replace(",", "."))
            unit = match[2].lower()
            if unit in {"л", "l", "кг", "kg"}:
                amount *= 1000
            base_unit = "мл" if unit in {"мл", "ml", "л", "l"} else "г"
            display_name = f"{format(amount.normalize(), 'f')} {base_unit}"
    return catalog_slug(display_name), display_name
