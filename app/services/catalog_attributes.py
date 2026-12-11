from __future__ import annotations

from collections.abc import Iterable

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import bad_request
from app.models.catalog_attribute import CatalogAttribute, CatalogAttributeValue, ProductCatalogAttributeValue
from app.models.product import Product
from app.utils.catalog_attribute_normalization import canonical_attribute_value, catalog_slug


_IMPORTED_ATTRIBUTE_SLUGS = ("size", "color")


async def validate_attribute_value_ids(session: AsyncSession, value_ids: Iterable[int]) -> set[int]:
    requested_ids = list(value_ids)
    unique_ids = set(requested_ids)
    if len(unique_ids) != len(requested_ids):
        raise bad_request("Attribute value IDs must be unique")
    if not unique_ids:
        return unique_ids

    found_ids = set(
        (await session.scalars(select(CatalogAttributeValue.id).where(CatalogAttributeValue.id.in_(unique_ids)))).all()
    )
    if found_ids != unique_ids:
        raise bad_request("One or more catalog attribute values do not exist")
    return unique_ids


async def assign_product_attribute_values(
    session: AsyncSession,
    product_id: int,
    value_ids: Iterable[int],
) -> None:
    desired_ids = await validate_attribute_value_ids(session, value_ids)
    product_id_in_db = await session.scalar(
        select(Product.id).where(Product.id == product_id).with_for_update()
    )
    if product_id_in_db is None:
        raise bad_request("Product does not exist")
    current_links = list(
        (
            await session.scalars(
                select(ProductCatalogAttributeValue)
                .where(ProductCatalogAttributeValue.product_id == product_id)
                .with_for_update()
            )
        ).all()
    )
    current_by_value_id = {link.value_id: link for link in current_links}

    for value_id, link in current_by_value_id.items():
        if value_id not in desired_ids:
            await session.delete(link)
    for value_id in desired_ids - current_by_value_id.keys():
        session.add(ProductCatalogAttributeValue(product_id=product_id, value_id=value_id, source="manual"))


def _import_values(attribute_slug: str, raw_value: object) -> list[tuple[str, str, set[str]]]:
    if raw_value in (None, "", []):
        return []
    raw_values = raw_value if isinstance(raw_value, list) else [raw_value]
    values: list[tuple[str, str, set[str]]] = []
    for raw_item in raw_values:
        if isinstance(raw_item, dict):
            display = raw_item.get("name") or raw_item.get("value") or raw_item.get("label")
            source_slug = raw_item.get("slug")
        else:
            display = raw_item
            source_slug = None
        if display in (None, ""):
            continue
        display_name = str(display).strip()
        if not display_name:
            continue
        try:
            canonical_slug, canonical_name = canonical_attribute_value(attribute_slug, display_name)
            label_slug = catalog_slug(display_name)
        except ValueError:
            continue
        if source_slug:
            try:
                explicit_slug = catalog_slug(str(source_slug))
            except ValueError:
                explicit_slug = label_slug
        else:
            explicit_slug = label_slug
        aliases = {slug for slug in (label_slug, explicit_slug) if slug != canonical_slug}
        values.append((canonical_slug, canonical_name, aliases))
    return values


async def sync_imported_product_attributes(session: AsyncSession, products: Iterable[Product]) -> None:
    products_by_id = {product.id: product for product in products if product.id is not None}
    if not products_by_id:
        return

    desired_by_product: dict[int, dict[tuple[str, str], set[str]]] = {}
    definitions: dict[tuple[str, str], str] = {}
    for product_id, product in products_by_id.items():
        attributes_json = product.attributes_json if isinstance(product.attributes_json, dict) else {}
        if isinstance(attributes_json.get("filters"), dict):
            continue
        desired: dict[tuple[str, str], set[str]] = {}
        for attribute_slug in _IMPORTED_ATTRIBUTE_SLUGS:
            for value_slug, value_name, aliases in _import_values(attribute_slug, attributes_json.get(attribute_slug)):
                desired.setdefault((attribute_slug, value_slug), set()).update(aliases)
                definitions.setdefault((attribute_slug, value_slug), value_name)
        desired_by_product[product_id] = desired

    if not desired_by_product:
        return

    attribute_rows = (
        await session.scalars(select(CatalogAttribute).where(CatalogAttribute.slug.in_(_IMPORTED_ATTRIBUTE_SLUGS)))
    ).all()
    attributes_by_slug = {attribute.slug: attribute for attribute in attribute_rows}
    for attribute_slug in _IMPORTED_ATTRIBUTE_SLUGS:
        if attribute_slug in {key[0] for key in definitions} and attribute_slug not in attributes_by_slug:
            attribute = CatalogAttribute(slug=attribute_slug, name=attribute_slug, is_filterable=True)
            session.add(attribute)
            attributes_by_slug[attribute_slug] = attribute
    await session.flush()

    needed_values = {key for key in definitions if key[0] in attributes_by_slug}
    value_rows = (
        await session.scalars(
            select(CatalogAttributeValue).where(
                CatalogAttributeValue.attribute_id.in_([attribute.id for attribute in attributes_by_slug.values()]),
                CatalogAttributeValue.slug.in_([slug for _attribute_slug, slug in needed_values]),
            )
        )
    ).all()
    values_by_key = {
        (attribute_slug, value.slug): value
        for value in value_rows
        for attribute_slug, attribute in attributes_by_slug.items()
        if attribute.id == value.attribute_id
    }
    missing_values = [
        CatalogAttributeValue(
            attribute_id=attributes_by_slug[attribute_slug].id,
            slug=value_slug,
            name=value_name,
        )
        for (attribute_slug, value_slug), value_name in definitions.items()
        if (attribute_slug, value_slug) not in values_by_key
    ]
    session.add_all(missing_values)
    await session.flush()
    values_by_key.update({
        (attribute_slug, value.slug): value
        for value in missing_values
        for attribute_slug, attribute in attributes_by_slug.items()
        if attribute.id == value.attribute_id
    })

    desired_ids_by_product: dict[int, dict[int, set[str]]] = {
        product_id: {
            values_by_key[key].id: aliases
            for key, aliases in desired.items()
            if key in values_by_key
        }
        for product_id, desired in desired_by_product.items()
    }
    product_ids = list(desired_by_product)
    for offset in range(0, len(product_ids), 400):
        product_batch = product_ids[offset : offset + 400]
        link_rows = (
            await session.execute(
                select(ProductCatalogAttributeValue, CatalogAttribute.slug)
                .join(CatalogAttributeValue, CatalogAttributeValue.id == ProductCatalogAttributeValue.value_id)
                .join(CatalogAttribute, CatalogAttribute.id == CatalogAttributeValue.attribute_id)
                .where(ProductCatalogAttributeValue.product_id.in_(product_batch))
                .with_for_update()
            )
        ).all()
        links_by_product: dict[int, dict[int, ProductCatalogAttributeValue]] = {}
        slugs_by_link: dict[tuple[int, int], str] = {}
        for link, attribute_slug in link_rows:
            links_by_product.setdefault(link.product_id, {})[link.value_id] = link
            slugs_by_link[(link.product_id, link.value_id)] = attribute_slug

        for product_id in product_batch:
            desired = desired_ids_by_product.get(product_id, {})
            current_links = links_by_product.get(product_id, {})
            for value_id, link in current_links.items():
                attribute_slug = slugs_by_link[(product_id, value_id)]
                if attribute_slug not in _IMPORTED_ATTRIBUTE_SLUGS or link.source == "manual":
                    continue
                if value_id not in desired:
                    await session.delete(link)
                else:
                    link.source = "import"
                    link.aliases = sorted(desired[value_id])
            for value_id, aliases in desired.items():
                if value_id not in current_links:
                    session.add(
                        ProductCatalogAttributeValue(
                            product_id=product_id,
                            value_id=value_id,
                            aliases=sorted(aliases),
                            source="import",
                        )
                    )
