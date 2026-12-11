from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from functools import lru_cache
import re

from sqlalchemy import Integer, bindparam, cast, column, exists, false, func, or_, select, union_all, values
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement
from slugify import slugify

from app.models.catalog_attribute import CatalogAttribute, CatalogAttributeValue, ProductCatalogAttributeValue
from app.models.product import Product


_MEASUREMENT = re.compile(r"(\d+(?:[.,]\d+)?)\s*(мл|ml|л|l|г|g|кг|kg)\.?", re.IGNORECASE)
_SIZE_FILTER_GROUPS = {
    slugify(name)
    for name in ("Розмір", "Размер", "Об’єм", "Объем", "Обсяг", "size", "volume")
}


@dataclass(frozen=True)
class CatalogAttributeGroup:
    attribute_id: int
    attribute_slug: str
    attribute_name: str


@dataclass(frozen=True)
class CatalogAttributeDimension:
    attribute_id: int
    attribute_slug: str
    attribute_name: str
    value_id: int
    value_slug: str
    value_name: str


@dataclass(frozen=True)
class CatalogAttributeFacetCount:
    group_slug: str
    group_name: str
    value_slug: str
    value_name: str
    count: int


@lru_cache(maxsize=2048)
def _cached_filter_label_slug(label: str) -> str:
    return slugify(label)


def filter_label_slug(label: str) -> str:
    return _cached_filter_label_slug(label) if len(label) <= 255 else slugify(label)


def filter_group_slug(name: str) -> str:
    return filter_label_slug(name) or name.strip().lower().replace(" ", "-")


def size_filter_value(group_slug: str, name: str) -> tuple[str, str, Decimal] | None:
    if group_slug not in _SIZE_FILTER_GROUPS:
        return None
    match = _MEASUREMENT.fullmatch(name.strip())
    if match is None:
        return None
    amount = Decimal(match[1].replace(",", "."))
    unit = match[2].lower()
    if unit in {"л", "l", "кг", "kg"}:
        amount *= 1000
    base_unit = "мл" if unit in {"мл", "ml", "л", "l"} else "г"
    label = f"{format(amount.normalize(), 'f')} {base_unit}"
    return slugify(label), label, amount


def facet_value_sort_key(group_slug: str, name: str) -> tuple[str, Decimal, str]:
    normalized = size_filter_value(group_slug, name)
    if normalized:
        _slug, label, amount = normalized
        return ("0" + label.split()[-1], amount, label)
    return ("1", Decimal(0), name)


async def load_filterable_attribute_dimensions(
    session: AsyncSession,
    attribute_slugs: set[str] | None = None,
    attribute_ids: set[int] | None = None,
) -> list[CatalogAttributeDimension]:
    stmt = (
        select(
            CatalogAttribute.id,
            CatalogAttribute.slug,
            CatalogAttribute.name,
            CatalogAttributeValue.id,
            CatalogAttributeValue.slug,
            CatalogAttributeValue.name,
        )
        .join(CatalogAttributeValue, CatalogAttributeValue.attribute_id == CatalogAttribute.id)
        .where(CatalogAttribute.is_filterable.is_(True))
        .order_by(CatalogAttribute.id, CatalogAttributeValue.id)
    )
    if attribute_slugs is not None:
        stmt = stmt.where(CatalogAttribute.slug.in_(attribute_slugs))
    if attribute_ids is not None:
        stmt = stmt.where(CatalogAttribute.id.in_(attribute_ids))
    result = await session.execute(stmt)
    return [CatalogAttributeDimension(*row) for row in result.all()]


async def load_filterable_attribute_groups(
    session: AsyncSession,
) -> list[CatalogAttributeGroup]:
    result = await session.execute(
        select(CatalogAttribute.id, CatalogAttribute.slug, CatalogAttribute.name)
        .where(CatalogAttribute.is_filterable.is_(True))
        .order_by(CatalogAttribute.id)
    )
    return [CatalogAttributeGroup(*row) for row in result.all()]


async def aggregate_catalog_attribute_facets(
    session: AsyncSession,
    base_product_ids: set[int],
    exception_product_ids_by_attribute: dict[int, set[int]],
    excluded_group_slugs: set[str],
) -> list[CatalogAttributeFacetCount]:
    count_queries = []
    if base_product_ids:
        base_products = select(
            cast(
                func.unnest(
                    bindparam("catalog_facet_base_product_ids", sorted(base_product_ids), type_=ARRAY(Integer))
                ),
                Integer,
            ).label("product_id")
        ).cte("catalog_facet_base_products")
        count_queries.append(
            select(
                CatalogAttribute.slug.label("group_slug"),
                CatalogAttribute.name.label("group_name"),
                CatalogAttributeValue.slug.label("value_slug"),
                CatalogAttributeValue.name.label("value_name"),
                func.count().label("value_count"),
            )
            .select_from(
                base_products
                .join(ProductCatalogAttributeValue, ProductCatalogAttributeValue.product_id == base_products.c.product_id)
                .join(CatalogAttributeValue, CatalogAttributeValue.id == ProductCatalogAttributeValue.value_id)
                .join(CatalogAttribute, CatalogAttribute.id == CatalogAttributeValue.attribute_id)
            )
            .where(
                CatalogAttribute.is_filterable.is_(True),
                CatalogAttribute.slug.not_in(excluded_group_slugs),
            )
            .group_by(
                CatalogAttribute.slug,
                CatalogAttribute.name,
                CatalogAttributeValue.slug,
                CatalogAttributeValue.name,
            )
        )
    exception_ids = {
        attribute_id: product_ids
        for attribute_id, product_ids in exception_product_ids_by_attribute.items()
        if product_ids
    }
    if exception_ids:
        exceptions = values(
            column("attribute_id", Integer),
            column("product_ids", ARRAY(Integer)),
            name="catalog_attribute_facet_exceptions",
        ).data([
            (attribute_id, sorted(product_ids))
            for attribute_id, product_ids in sorted(exception_ids.items())
        ]).cte()
        exception_products = select(
            exceptions.c.attribute_id,
            cast(func.unnest(exceptions.c.product_ids), Integer).label("product_id"),
        ).cte("catalog_facet_exception_products")
        count_queries.append(
            select(
                CatalogAttribute.slug.label("group_slug"),
                CatalogAttribute.name.label("group_name"),
                CatalogAttributeValue.slug.label("value_slug"),
                CatalogAttributeValue.name.label("value_name"),
                func.count().label("value_count"),
            )
            .select_from(
                exception_products
                .join(ProductCatalogAttributeValue, ProductCatalogAttributeValue.product_id == exception_products.c.product_id)
                .join(CatalogAttributeValue, CatalogAttributeValue.id == ProductCatalogAttributeValue.value_id)
                .join(CatalogAttribute, CatalogAttribute.id == CatalogAttributeValue.attribute_id)
            )
            .where(
                CatalogAttribute.id == exception_products.c.attribute_id,
                CatalogAttribute.is_filterable.is_(True),
                CatalogAttribute.slug.not_in(excluded_group_slugs),
            )
            .group_by(
                CatalogAttribute.slug,
                CatalogAttribute.name,
                CatalogAttributeValue.slug,
                CatalogAttributeValue.name,
            )
        )
    if not count_queries:
        return []

    scoped_counts = union_all(*count_queries).cte("catalog_attribute_scoped_counts")
    result = await session.execute(
        select(
            scoped_counts.c.group_slug,
            scoped_counts.c.group_name,
            scoped_counts.c.value_slug,
            scoped_counts.c.value_name,
            func.sum(scoped_counts.c.value_count),
        )
        .group_by(
            scoped_counts.c.group_slug,
            scoped_counts.c.group_name,
            scoped_counts.c.value_slug,
            scoped_counts.c.value_name,
        )
    )
    return [CatalogAttributeFacetCount(*row) for row in result.all()]


def product_attribute_selection_clause(
    attribute_id: int,
    value_ids: set[int],
    value_aliases: set[str],
) -> ColumnElement[bool]:
    matches: list[ColumnElement[bool]] = []
    if value_ids:
        matches.append(CatalogAttributeValue.id.in_(value_ids))
    if value_aliases:
        matches.append(ProductCatalogAttributeValue.aliases.overlap(sorted(value_aliases)))
    if not matches:
        matches.append(false())
    return exists(
        select(1)
        .select_from(ProductCatalogAttributeValue)
        .join(CatalogAttributeValue, CatalogAttributeValue.id == ProductCatalogAttributeValue.value_id)
        .where(
            ProductCatalogAttributeValue.product_id == Product.id,
            CatalogAttributeValue.attribute_id == attribute_id,
            or_(*matches),
        )
    )
