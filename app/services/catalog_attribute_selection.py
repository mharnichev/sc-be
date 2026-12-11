from collections.abc import Sequence

from sqlalchemy import distinct, func, select

from app.models.catalog_attribute import CatalogAttributeValue, ProductCatalogAttributeValue
from app.models.product import Product


def products_match_attribute_values(value_ids: Sequence[int]):
    """Match one selected value per attribute and require every requested ID to exist."""
    selected_ids = set(value_ids)
    selected = select(CatalogAttributeValue.id, CatalogAttributeValue.attribute_id).where(
        CatalogAttributeValue.id.in_(selected_ids),
    ).cte()
    group_count = select(func.count(distinct(selected.c.attribute_id))).scalar_subquery()
    value_count = select(func.count()).select_from(selected).scalar_subquery()
    matched_products = (
        select(ProductCatalogAttributeValue.product_id)
        .join(selected, selected.c.id == ProductCatalogAttributeValue.value_id)
        .group_by(ProductCatalogAttributeValue.product_id)
        .having(func.count(distinct(selected.c.attribute_id)) == group_count)
    )
    return (value_count == len(selected_ids)) & Product.id.in_(matched_products)
