"""Normalize legacy product filter attributes.

Revision ID: 0188_catalog_attributes
Revises: 0187_catalog_search_trgm
Create Date: 2026-12-11
"""

from __future__ import annotations

from collections import defaultdict
from decimal import Decimal
import json
import re

from alembic import op
import sqlalchemy as sa
from sqlalchemy import tuple_
from sqlalchemy.dialects.postgresql import ARRAY
from slugify import slugify


revision = "0188_catalog_attributes"
down_revision = "0187_catalog_search_trgm"
branch_labels = None
depends_on = None


_PRODUCT_BATCH_SIZE = 400
_BUILTIN_RESERVED_GROUP_SLUGS = frozenset({"brand", "type", "product-type", "producttype"})
_PUBLIC_RESERVED_GROUP_SLUGS = _BUILTIN_RESERVED_GROUP_SLUGS | frozenset({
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
_TOP_LEVEL_METADATA_KEYS = frozenset({
    "barcode",
    "display_sku",
    "external_id",
    "external_url",
    "extra_category_paths",
    "filters",
    "gallery",
    "id",
    "image_urls",
    "image_url",
    "images",
    "link",
    "mpn",
    "parent_sku",
    "product_id",
    "sku",
    "source_added_at",
    "source_url",
    "product_url",
    "url",
    "urls",
    "vendor_id",
    "vendor_url",
    "video_url",
    "website",
    "description",
    "short_description",
})
_SIZE_FILTER_GROUPS = frozenset(
    slugify(name)
    for name in ("Розмір", "Размер", "Об’єм", "Объем", "Обсяг", "size", "volume")
)
_MEASUREMENT = re.compile(r"(\d+(?:[.,]\d+)?)\s*(мл|ml|л|l|г|g|кг|kg)\.?", re.IGNORECASE)
_SAFE_SLUG = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*\Z")


def _safe_slug(value: str) -> str | None:
    slug = slugify(value, lowercase=True).strip("-")
    return slug if slug and len(slug) <= 255 and _SAFE_SLUG.fullmatch(slug) else None


def _attributes(value: object | None) -> dict[str, object]:
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError:
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def _group_slug(name: str) -> str | None:
    return _safe_slug(name.strip())


def _filter_value(raw_value: object) -> tuple[str, str, set[str]] | None:
    source_slug: object | None = None
    if isinstance(raw_value, dict):
        display = raw_value.get("name") or raw_value.get("value") or raw_value.get("label")
        source_slug = raw_value.get("slug")
    else:
        display = raw_value
    if display in (None, ""):
        return None

    display_name = str(display).strip()
    if not display_name:
        return None
    label_slug = _safe_slug(display_name)
    source_value_slug = _safe_slug(str(source_slug)) if source_slug else label_slug
    return display_name, source_value_slug or "", {slug for slug in (label_slug, source_value_slug) if slug}


def _canonical_value(group_slug: str, display_name: str) -> tuple[str, str]:
    if len(display_name) > 255:
        return "", display_name
    if group_slug in _SIZE_FILTER_GROUPS:
        match = _MEASUREMENT.fullmatch(display_name.strip())
        if match is not None:
            amount = Decimal(match[1].replace(",", "."))
            unit = match[2].lower()
            if unit in {"л", "l", "кг", "kg"}:
                amount *= 1000
            base_unit = "мл" if unit in {"мл", "ml", "л", "l"} else "г"
            display_name = f"{format(amount.normalize(), 'f')} {base_unit}"
    return _safe_slug(display_name) or "", display_name


def _iter_attribute_filters(attributes_json: object | None):
    attrs = _attributes(attributes_json)
    explicit_filters = isinstance(attrs.get("filters"), dict)
    source = attrs["filters"] if explicit_filters else attrs
    for key, raw_value in source.items():
        group_name = str(key).strip()
        group_slug = _group_slug(group_name)
        normalized_key = group_name.casefold()
        if not group_name or len(group_name) > 255 or group_slug is None or group_slug in _PUBLIC_RESERVED_GROUP_SLUGS:
            continue
        if not explicit_filters and normalized_key in _TOP_LEVEL_METADATA_KEYS:
            continue
        if raw_value in (None, "", []):
            continue
        for value in raw_value if isinstance(raw_value, list) else [raw_value]:
            parsed_value = _filter_value(value)
            if parsed_value is None:
                continue
            display_name, _source_slug, aliases = parsed_value
            value_slug, canonical_name = _canonical_value(group_slug, display_name)
            if not value_slug:
                continue
            aliases.discard(value_slug)
            yield group_slug, group_name[:255], value_slug, canonical_name, aliases


def _backfill_catalog_attributes() -> None:
    bind = op.get_bind()
    products = sa.table(
        "products",
        sa.column("id", sa.Integer()),
        sa.column("attributes_json", sa.JSON()),
    )
    attributes = sa.table(
        "catalog_attributes",
        sa.column("id", sa.Integer()),
        sa.column("slug", sa.String(255)),
        sa.column("name", sa.String(255)),
        sa.column("is_filterable", sa.Boolean()),
    )
    values = sa.table(
        "catalog_attribute_values",
        sa.column("id", sa.Integer()),
        sa.column("attribute_id", sa.Integer()),
        sa.column("slug", sa.String(255)),
        sa.column("name", sa.String(255)),
    )
    assignments = sa.table(
        "product_catalog_attribute_values",
        sa.column("product_id", sa.Integer()),
        sa.column("value_id", sa.Integer()),
        sa.column("aliases", ARRAY(sa.Text())),
        sa.column("source", sa.String(16)),
    )

    last_product_id = 0
    while True:
        product_rows = bind.execute(
            sa.select(products.c.id, products.c.attributes_json)
            .where(products.c.id > last_product_id)
            .order_by(products.c.id)
            .limit(_PRODUCT_BATCH_SIZE)
        ).mappings().all()
        if not product_rows:
            break
        last_product_id = int(product_rows[-1]["id"])

        attribute_names: dict[str, str] = {}
        value_names: dict[tuple[str, str], str] = {}
        assignment_aliases: dict[tuple[int, str, str], set[str]] = defaultdict(set)
        for product in product_rows:
            product_id = int(product["id"])
            for group_slug, group_name, value_slug, value_name, aliases_for_value in _iter_attribute_filters(product["attributes_json"]):
                attribute_names.setdefault(group_slug, group_name)
                value_names.setdefault((group_slug, value_slug), value_name)
                assignment_aliases[(product_id, group_slug, value_slug)].update(aliases_for_value)

        if not attribute_names:
            continue

        existing_attribute_rows = bind.execute(
            sa.select(attributes.c.id, attributes.c.slug).where(attributes.c.slug.in_(list(attribute_names)))
        ).all()
        attribute_ids = {row.slug: int(row.id) for row in existing_attribute_rows}
        new_attributes = [
            {"slug": slug, "name": name, "is_filterable": True}
            for slug, name in attribute_names.items()
            if slug not in attribute_ids
        ]
        if new_attributes:
            bind.execute(sa.insert(attributes), new_attributes)
            attribute_ids.update({
                str(row.slug): int(row.id)
                for row in bind.execute(
                    sa.select(attributes.c.id, attributes.c.slug).where(
                        attributes.c.slug.in_([str(item["slug"]) for item in new_attributes])
                    )
                )
            })

        value_keys = {
            (attribute_ids[group_slug], value_slug)
            for group_slug, value_slug in value_names
        }
        existing_value_rows = bind.execute(
            sa.select(values.c.id, values.c.attribute_id, values.c.slug).where(
                tuple_(values.c.attribute_id, values.c.slug).in_(list(value_keys))
            )
        ).all()
        value_ids = {(int(row.attribute_id), str(row.slug)): int(row.id) for row in existing_value_rows}
        new_values = [
            {
                "attribute_id": attribute_ids[group_slug],
                "slug": value_slug,
                "name": value_name,
            }
            for (group_slug, value_slug), value_name in value_names.items()
            if (attribute_ids[group_slug], value_slug) not in value_ids
        ]
        if new_values:
            bind.execute(sa.insert(values), new_values)
            value_ids.update({
                (int(row.attribute_id), str(row.slug)): int(row.id)
                for row in bind.execute(
                    sa.select(values.c.id, values.c.attribute_id, values.c.slug).where(
                        tuple_(values.c.attribute_id, values.c.slug).in_(list(value_keys))
                    )
                )
            })

        assignment_rows: dict[tuple[int, int], dict[str, object]] = {}
        for (product_id, group_slug, value_slug), aliases in assignment_aliases.items():
            value_id = value_ids[(attribute_ids[group_slug], value_slug)]
            assignment_rows[(product_id, value_id)] = {
                "product_id": product_id,
                "value_id": value_id,
                "aliases": sorted(aliases),
                "source": "legacy",
            }
        if assignment_rows:
            bind.execute(sa.insert(assignments), list(assignment_rows.values()))


def _assert_downgrade_representable() -> None:
    """Keep the old JSON source intact and refuse a downgrade after normalized-only edits."""
    bind = op.get_bind()
    products = sa.table(
        "products",
        sa.column("id", sa.Integer()),
        sa.column("attributes_json", sa.JSON()),
    )
    attributes = sa.table(
        "catalog_attributes",
        sa.column("id", sa.Integer()),
        sa.column("slug", sa.String(255)),
        sa.column("name", sa.String(255)),
        sa.column("is_filterable", sa.Boolean()),
    )
    values = sa.table(
        "catalog_attribute_values",
        sa.column("id", sa.Integer()),
        sa.column("attribute_id", sa.Integer()),
        sa.column("slug", sa.String(255)),
        sa.column("name", sa.String(255)),
    )
    assignments = sa.table(
        "product_catalog_attribute_values",
        sa.column("product_id", sa.Integer()),
        sa.column("value_id", sa.Integer()),
        sa.column("aliases", ARRAY(sa.Text())),
        sa.column("source", sa.String(16)),
    )
    manual_assignment_count = bind.execute(
        sa.select(sa.func.count()).select_from(assignments).where(assignments.c.source == "manual")
    ).scalar_one()
    if manual_assignment_count:
        raise RuntimeError(
            "Cannot downgrade catalog attributes: manually assigned values rely on provenance not represented in attributes_json."
        )

    expected_attribute_names: dict[str, str] = {}
    expected_value_names: dict[tuple[str, str], str] = {}
    last_product_id = 0
    while True:
        product_rows = bind.execute(
            sa.select(products.c.id, products.c.attributes_json)
            .where(products.c.id > last_product_id)
            .order_by(products.c.id)
            .limit(_PRODUCT_BATCH_SIZE)
        ).mappings().all()
        if not product_rows:
            break
        product_ids = [int(row["id"]) for row in product_rows]
        last_product_id = product_ids[-1]

        expected_by_product: dict[int, dict[tuple[str, str], set[str]]] = defaultdict(dict)
        for product in product_rows:
            product_id = int(product["id"])
            for group_slug, group_name, value_slug, value_name, aliases_for_value in _iter_attribute_filters(product["attributes_json"]):
                expected_attribute_names.setdefault(group_slug, group_name)
                expected_value_names.setdefault((group_slug, value_slug), value_name)
                key = (group_slug, value_slug)
                expected_by_product[product_id].setdefault(key, set()).update(aliases_for_value)

        actual_rows = bind.execute(
            sa.select(
                assignments.c.product_id,
                attributes.c.slug.label("attribute_slug"),
                values.c.slug.label("value_slug"),
                assignments.c.aliases,
            )
            .select_from(
                assignments.join(values, values.c.id == assignments.c.value_id).join(
                    attributes,
                    attributes.c.id == values.c.attribute_id,
                )
            )
            .where(assignments.c.product_id.in_(product_ids))
        ).all()
        actual_by_product: dict[int, dict[tuple[str, str], set[str]]] = defaultdict(dict)
        for row in actual_rows:
            key = (str(row.attribute_slug), str(row.value_slug))
            actual_by_product[int(row.product_id)].setdefault(key, set()).update(row.aliases or [])

        for product_id in product_ids:
            if expected_by_product.get(product_id, {}) != actual_by_product.get(product_id, {}):
                raise RuntimeError(
                    "Cannot downgrade catalog attributes: normalized product facets differ from attributes_json. "
                    f"The source JSON for product {product_id} does not represent the current assignments."
                )

    attribute_rows = bind.execute(sa.select(attributes.c.slug, attributes.c.name, attributes.c.is_filterable)).all()
    expected_attributes = {
        slug: name
        for slug, name in expected_attribute_names.items()
    }
    actual_attributes = {str(row.slug): (str(row.name), bool(row.is_filterable)) for row in attribute_rows}
    if set(expected_attributes) != set(actual_attributes):
        raise RuntimeError(
            "Cannot downgrade catalog attributes: catalog attribute definitions include data that attributes_json cannot represent."
        )
    for slug, expected_name in expected_attributes.items():
        actual_name, is_filterable = actual_attributes[slug]
        if actual_name != expected_name or not is_filterable:
            raise RuntimeError(
                "Cannot downgrade catalog attributes: attribute names or filterability changed after migration."
            )

    attribute_ids = {int(row.id): str(row.slug) for row in bind.execute(sa.select(attributes.c.id, attributes.c.slug)).all()}
    actual_value_names = {
        (attribute_ids[int(row.attribute_id)], str(row.slug)): str(row.name)
        for row in bind.execute(sa.select(values.c.attribute_id, values.c.slug, values.c.name)).all()
    }
    if actual_value_names != expected_value_names:
        raise RuntimeError(
            "Cannot downgrade catalog attributes: catalog values include edits or definitions not represented in attributes_json."
        )


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '3s'")
    op.create_table(
        "catalog_attributes",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("slug", sa.String(length=255), nullable=False),
        sa.Column("name", sa.String(length=255), nullable=False),
        sa.Column("is_filterable", sa.Boolean(), server_default=sa.true(), nullable=False),
    )
    op.create_unique_constraint("uq_catalog_attributes_slug", "catalog_attributes", ["slug"])
    op.create_index(
        "uq_catalog_attributes_name_lower",
        "catalog_attributes",
        [sa.text("lower(name)")],
        unique=True,
    )
    op.create_table(
        "catalog_attribute_values",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "attribute_id",
            sa.Integer(),
            sa.ForeignKey("catalog_attributes.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("slug", sa.String(length=255), nullable=False),
        sa.Column("name", sa.String(length=255), nullable=False),
    )
    op.create_unique_constraint(
        "uq_catalog_attribute_values_attribute_slug",
        "catalog_attribute_values",
        ["attribute_id", "slug"],
    )
    op.create_index(
        "uq_catalog_attribute_values_attribute_name_lower",
        "catalog_attribute_values",
        ["attribute_id", sa.text("lower(name)")],
        unique=True,
    )
    op.create_table(
        "product_catalog_attribute_values",
        sa.Column(
            "product_id",
            sa.Integer(),
            sa.ForeignKey("products.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column(
            "value_id",
            sa.Integer(),
            sa.ForeignKey("catalog_attribute_values.id", ondelete="RESTRICT"),
            primary_key=True,
        ),
        sa.Column(
            "aliases",
            ARRAY(sa.Text()),
            server_default=sa.text("ARRAY[]::text[]"),
            nullable=False,
        ),
        sa.Column("source", sa.String(length=16), server_default="manual", nullable=False),
        sa.CheckConstraint(
            "source IN ('manual', 'import', 'legacy')",
            name="product_catalog_attribute_values_source_valid",
        ),
    )
    op.create_index(
        "ix_product_catalog_attribute_values_value_product",
        "product_catalog_attribute_values",
        ["value_id", "product_id"],
    )
    op.create_index(
        "ix_product_catalog_attribute_values_aliases_gin",
        "product_catalog_attribute_values",
        ["aliases"],
        postgresql_using="gin",
    )
    _backfill_catalog_attributes()


def downgrade() -> None:
    _assert_downgrade_representable()
    op.drop_index("ix_product_catalog_attribute_values_aliases_gin", table_name="product_catalog_attribute_values")
    op.drop_index("ix_product_catalog_attribute_values_value_product", table_name="product_catalog_attribute_values")
    op.drop_table("product_catalog_attribute_values")
    op.drop_index("uq_catalog_attribute_values_attribute_name_lower", table_name="catalog_attribute_values")
    op.drop_table("catalog_attribute_values")
    op.drop_index("uq_catalog_attributes_name_lower", table_name="catalog_attributes")
    op.drop_table("catalog_attributes")
