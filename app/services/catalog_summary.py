"""Counts and price bounds when the entire listing scope can be expressed in SQL."""

from collections import Counter
from dataclasses import dataclass
from decimal import Decimal

from sqlalchemy import Select, func, select
from sqlalchemy.dialects.postgresql import aggregate_order_by, array_agg
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.brand import Brand
from app.models.product import Product
from app.models.shop_promotion import shop_promotion_products
from app.services.shop_promotion import ShopPriceResult, shop_promotion_service


@dataclass
class CatalogSummary:
    total: int
    category_counts: Counter[int | None]
    brand_counts: Counter[str]
    brand_names: dict[str, str]
    minimum: Decimal | None
    maximum: Decimal | None
    prices: dict[int, ShopPriceResult]


async def summarize_catalog(
    session: AsyncSession,
    scope: Select,
    items: list[Product],
    category_parents: dict[int, int | None],
) -> CatalogSummary:
    # Each product-specific promotion target is its own group, even when it
    # participates in multiple promotions. Remaining group members share rules.
    targets = select(shop_promotion_products.c.product_id).distinct().subquery()
    base = func.coalesce(Product.shop_price, Product.price)
    groups = await session.execute(
        scope.outerjoin(Brand, Brand.id == Product.brand_id)
        .outerjoin(targets, targets.c.product_id == Product.id)
        .with_only_columns(
            Product.category_id, Product.brand_id, Brand.slug, Brand.name, func.count().label("quantity"),
            array_agg(aggregate_order_by(Product.id, base.asc()))[1].label("low_id"),
            func.min(base).label("low"),
            array_agg(aggregate_order_by(Product.id, base.desc()))[1].label("high_id"),
            func.max(base).label("high"),
        )
        .group_by(Product.category_id, Product.brand_id, Brand.slug, Brand.name, targets.c.product_id)
    )
    category_counts = Counter()
    brand_counts = Counter()
    brand_names = {}
    low_ids, high_ids = [], []
    samples = []
    # Percent, amount and fixed-price discounts are monotone in base price.
    # Their minimum is monotone too. Price both endpoints and the actual page
    # together, using the same rules and instant, even for an empty page.
    for group in groups:
        category_counts[group.category_id] += group.quantity
        if group.slug is not None:
            brand_counts[group.slug] += group.quantity
            brand_names[group.slug] = group.name
        low_ids.append(group.low_id)
        high_ids.append(group.high_id)
        samples.append((group.low_id, group.category_id, group.brand_id, group.low))
        samples.append((group.high_id, group.category_id, group.brand_id, group.high))
    for item in items:
        price = item.effective_shop_price
        samples.append((item.id, item.category_id, item.brand_id, price))
    prices = await shop_promotion_service.price_catalog(session, samples, category_parents=category_parents) if samples else {}
    return CatalogSummary(
        total=category_counts.total(),
        category_counts=category_counts,
        brand_counts=brand_counts,
        brand_names=brand_names,
        minimum=min((prices[pid].price for pid in low_ids), default=None),
        maximum=max((prices[pid].price for pid in high_ids), default=None),
        prices=prices,
    )
