from __future__ import annotations

import argparse
import asyncio
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

from openpyxl import load_workbook
from slugify import slugify
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import AsyncSessionLocal
from app.models.brand import Brand
from app.models.category import Category
from app.models.product import Product
from app.services.catalog_attributes import sync_imported_product_attributes
from app.utils.product_ingredients import extract_product_ingredients
from app.utils.product_name_parts import split_product_name
from app.utils.product_variants import ProductVolumeMetadata, build_product_volume_metadata
from app.utils.product_description_cleanup import remove_proraso_fjpomades_promo
from app.utils.catalog_taxonomy import (
    is_brand_category_path, normalize_category_parts, resolve_import_category_path,
)


@dataclass
class ImportStats:
    brands_created: int = 0
    categories_created: int = 0
    products_created: int = 0
    products_updated: int = 0
    variant_groups_linked: int = 0
    product_variants_linked: int = 0


def normalize_text(value: object | None) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def normalize_decimal(value: object | None) -> Decimal | None:
    text = normalize_text(value)
    if not text:
        return None
    text = text.replace(",", ".")
    return Decimal(text).quantize(Decimal("0.01"))


def split_multi_value_urls(value: object | None) -> list[str]:
    text = normalize_text(value)
    if not text:
        return []
    normalized = text.replace("\n", ";")
    return [item.strip() for item in normalized.split(";") if item.strip()]


def status_to_flags(status: str | None) -> tuple[str | None, bool, int]:
    """Supplier state, initial visibility, and zero initial local inventory."""
    mapping = {
        "В наявності": ("in_stock", True, 0),
        # Supplier stock does not control editorial visibility or our physical
        # balances; explicit receiving establishes local inventory.
        "Немає в наявності": ("out_of_stock", True, 0),
    }
    return mapping.get(status or "", ("unknown", True, 0))


def apply_product_import_payload(product: Product, payload: dict[str, object]) -> None:
    """Import supplier catalog data; physical balances belong to inventory."""
    for key, value in payload.items():
        if key in {"stock_quantity", "reserved_quantity", "is_active", "shop_price"}:
            continue
        if key == "attributes_json" and isinstance(product.attributes_json, dict):
            legacy_filters = product.attributes_json.get("filters")
            if isinstance(legacy_filters, dict):
                imported_attributes = dict(value) if isinstance(value, dict) else {}
                imported_attributes["filters"] = legacy_filters
                value = imported_attributes
        setattr(product, key, value)


def build_product_slug(name: str, sku: str | None) -> str:
    base = slugify(name, lowercase=True)
    if sku:
        return f"{base}-{slugify(sku, lowercase=True)}"
    return base


def build_category_slug(path_parts: list[str]) -> str:
    return slugify("-".join(path_parts), lowercase=True)


def parse_xlsx(file_path: Path) -> list[dict[str, object]]:
    workbook = load_workbook(file_path, read_only=True, data_only=True)
    sheet = workbook.active
    rows = list(sheet.iter_rows(values_only=True))
    headers = [str(cell).strip() if cell is not None else "" for cell in rows[0]]
    parsed_rows: list[dict[str, object]] = []
    for row in rows[1:]:
        item = {headers[idx]: row[idx] if idx < len(row) else None for idx in range(len(headers))}
        if not normalize_text(item.get("Артикул")):
            continue
        parsed_rows.append(item)
    return parsed_rows


async def get_or_create_brand(session: AsyncSession, name: str, stats: ImportStats) -> Brand:
    result = await session.execute(select(Brand).where(Brand.name == name))
    brand = result.scalar_one_or_none()
    if brand:
        return brand

    brand = Brand(name=name, slug=slugify(name, lowercase=True))
    session.add(brand)
    await session.flush()
    stats.brands_created += 1
    return brand


async def get_or_create_category_tree(
    session: AsyncSession,
    category_path: str,
    cache: dict[str, Category],
    stats: ImportStats,
) -> Category | None:
    if is_brand_category_path(category_path):
        raise ValueError("Brands must not be created as product categories")
    parts = normalize_category_parts(category_path)
    if not parts:
        return None

    parent: Category | None = None
    seen_parts: list[str] = []
    for part in parts:
        seen_parts.append(part)
        key = "/".join(seen_parts)
        if key in cache:
            parent = cache[key]
            continue

        slug = build_category_slug(seen_parts)
        result = await session.execute(select(Category).where(Category.slug == slug))
        category = result.scalar_one_or_none()
        if not category:
            category = Category(
                name=part,
                slug=slug,
                is_active=True,
                parent_id=parent.id if parent else None,
            )
            session.add(category)
            await session.flush()
            stats.categories_created += 1
        cache[key] = category
        parent = category
    return parent


def build_attributes(row: dict[str, object]) -> dict:
    gallery = normalize_text(row.get("Галерея"))
    photos = split_multi_value_urls(row.get("Фото"))
    extra_categories = normalize_text(row.get("Дополнительные разделы"))
    attrs = {
        "parent_sku": normalize_text(row.get("Родительский артикул")),
        "display_sku": normalize_text(row.get("Артикул для отображения на сайте")),
        "size": normalize_text(row.get("Размер (UA)")),
        "color": normalize_text(row.get("Цвет")),
        "mpn": normalize_text(row.get("Код производителя товара (MPN)")),
        "source_url": normalize_text(row.get("Ссылка")),
        "image_urls": photos,
        "gallery": [item.strip() for item in gallery.split(";") if item.strip()] if gallery else [],
        "extra_category_paths": [item.strip() for item in extra_categories.split(";") if item.strip()] if extra_categories else [],
        "source_added_at": normalize_text(row.get("Дата добавления")),
    }
    return {key: value for key, value in attrs.items() if value not in (None, "", [], {})}


async def import_products(file_path: Path) -> ImportStats:
    rows = parse_xlsx(file_path)
    stats = ImportStats()
    category_cache: dict[str, Category] = {}
    imported_products: list[Product] = []
    volume_metadata = build_product_volume_metadata(rows)
    stats.variant_groups_linked = len(
        {
            metadata.variant_group_key
            for metadata in volume_metadata.values()
            if metadata.variant_group_key is not None
        }
    )
    stats.product_variants_linked = sum(
        metadata.variant_group_key is not None for metadata in volume_metadata.values()
    )

    async with AsyncSessionLocal() as session:
        assert isinstance(session, AsyncSession)

        for row in rows:
            sku = normalize_text(row.get("Артикул"))
            if not sku:
                continue

            brand_name = normalize_text(row.get("Бренд"))
            if brand_name and slugify(brand_name, lowercase=True) == "marvis":
                continue
            category_path = resolve_import_category_path(
                normalize_text(row.get("Раздел")), sku=sku, brand_name=brand_name,
                extra_paths=[
                    part.strip() for part in
                    (normalize_text(row.get("Дополнительные разделы")) or "").split(";")
                    if part.strip()
                ],
            )
            brand = await get_or_create_brand(session, brand_name, stats) if brand_name else None
            category = (
                await get_or_create_category_tree(session, category_path, category_cache, stats)
                if category_path
                else None
            )

            old_name = normalize_text(row.get("Название модификации (UA)")) or normalize_text(row.get("Название (UA)"))
            if not old_name:
                continue
            name_parts = split_product_name(old_name, brand_name=brand_name)
            name = name_parts.old_name

            availability_status, is_active, _ = status_to_flags(normalize_text(row.get("Наличие")))
            description = remove_proraso_fjpomades_promo(
                normalize_text(row.get("Описание товара (UA)"))
            )
            short_description = remove_proraso_fjpomades_promo(
                normalize_text(row.get("Короткое описание (UA)"))
            )
            photo_urls = split_multi_value_urls(row.get("Фото"))
            image_url = photo_urls[0] if photo_urls else None
            external_url = normalize_text(row.get("Ссылка"))
            price = normalize_decimal(row.get("Цена"))
            recommended_retail_price = normalize_decimal(row.get("РРЦ"))
            attributes_json = build_attributes(row)
            variant_metadata = volume_metadata.get(sku, ProductVolumeMetadata())

            result = await session.execute(select(Product).where(Product.sku == sku))
            product = result.scalar_one_or_none()
            payload = {
                "name": name,
                "old_name": name_parts.old_name,
                "model_name": name_parts.model_name,
                "product_type": name_parts.product_type,
                "package_size": name_parts.package_size,
                "slug": build_product_slug(old_name, sku),
                "description": description,
                "short_description": short_description,
                "price": price or Decimal("0.00"),
                "recommended_retail_price": recommended_retail_price,
                "sku": sku,
                "image_url": image_url,
                "external_url": external_url,
                "availability_status": availability_status,
                "attributes_json": attributes_json or None,
                "variant_group_key": variant_metadata.variant_group_key,
                "volume_ml": variant_metadata.volume_ml,
                "brand_id": brand.id if brand else None,
                "category_id": category.id if category else None,
            }

            if product:
                if product.ingredients is None:
                    payload["ingredients"] = extract_product_ingredients(description, product_name=name)
                # Keep editorial corrections to split fields; the XLSX import
                # should only fill data that has not been curated yet.
                for field in ("old_name", "model_name", "product_type", "package_size"):
                    if getattr(product, field) is not None:
                        payload.pop(field)
                apply_product_import_payload(product, payload)
                imported_products.append(product)
                stats.products_updated += 1
            else:
                payload["ingredients"] = extract_product_ingredients(description, product_name=name)
                payload["shop_price"] = recommended_retail_price if recommended_retail_price is not None else payload["price"]
                product = Product(**payload, is_active=is_active)
                session.add(product)
                imported_products.append(product)
                stats.products_created += 1

        await session.flush()
        await sync_imported_product_attributes(session, imported_products)
        await session.commit()

    return stats


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Import products from xlsx")
    parser.add_argument("--file", required=True, help="Path to xlsx file visible inside the runtime")
    return parser.parse_args()


if __name__ == "__main__":
    args = parse_args()
    result = asyncio.run(import_products(Path(args.file)))
    print(
        "Import completed:",
        f"brands_created={result.brands_created}",
        f"categories_created={result.categories_created}",
        f"products_created={result.products_created}",
        f"products_updated={result.products_updated}",
        f"variant_groups_linked={result.variant_groups_linked}",
        f"product_variants_linked={result.product_variants_linked}",
    )
