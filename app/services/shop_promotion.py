from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP
from functools import cache
from typing import Literal

from fastapi import HTTPException, status
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import raiseload, selectinload

from app.models.brand import Brand
from app.models.category import Category
from app.models.order import Order, OrderStatus
from app.models.product import Product
from app.models.shop_promotion import (
    SHOP_PROMOTION_TIMEZONE,
    ShopPromotion,
    ShopPromotionDiscountType,
    ShopPromotionTrigger,
    normalize_shop_promotion_datetime,
    shop_promotion_brands,
    shop_promotion_categories,
    shop_promotion_products,
)
from app.schemas.shop_promotion import normalize_shop_promotion_code

MONEY_QUANTUM = Decimal("0.01")


@dataclass(frozen=True)
class ShopPriceResult:
    base_price: Decimal
    price: Decimal
    discount_amount: Decimal
    discount_percent: Decimal | None
    promotion_id: int | None = None
    promotion_name: str | None = None
    promotion_code: str | None = None
    promotion_trigger: ShopPromotionTrigger | None = None


class ShopPromotionService:
    """Apply one best product discount consistently across catalog, quote, and checkout.

    Discounts never stack. Matching candidates are ordered by lowest final price,
    then lowest priority, then lowest promotion id.
    """

    promotion_options = (
        selectinload(ShopPromotion.products),
        selectinload(ShopPromotion.categories),
        selectinload(ShopPromotion.brands),
    )

    @staticmethod
    def _money(value: Decimal) -> Decimal:
        return value.quantize(MONEY_QUANTUM, rounding=ROUND_HALF_UP)

    @staticmethod
    def is_active_at(promotion: ShopPromotion, at: datetime) -> bool:
        if not promotion.is_active:
            return False
        comparable_at = normalize_shop_promotion_datetime(at)
        if promotion.starts_at is not None and comparable_at < normalize_shop_promotion_datetime(promotion.starts_at):
            return False
        if promotion.ends_at is not None and comparable_at >= normalize_shop_promotion_datetime(promotion.ends_at):
            return False
        return True

    @staticmethod
    def category_ancestor_ids(category_id: int | None, parents: dict[int, int | None]) -> set[int]:
        ancestors: set[int] = set()
        current = category_id
        while current is not None and current not in ancestors:
            ancestors.add(current)
            current = parents.get(current)
        return ancestors

    @classmethod
    def matches_product(
        cls,
        promotion: ShopPromotion,
        product: Product,
        *,
        category_parents: dict[int, int | None],
    ) -> bool:
        if promotion.applies_to_all_products:
            return True
        if product.id in promotion.product_ids:
            return True
        if product.brand_id is not None and product.brand_id in promotion.brand_ids:
            return True
        if product.category_id is None:
            return False
        category_ids = (
            cls.category_ancestor_ids(product.category_id, category_parents)
            if promotion.include_subcategories
            else {product.category_id}
        )
        return bool(category_ids.intersection(promotion.category_ids))

    @classmethod
    def apply_promotion(cls, base_price: Decimal, promotion: ShopPromotion) -> Decimal:
        value = Decimal(promotion.discount_value)
        if promotion.discount_type == ShopPromotionDiscountType.percent:
            price = base_price * (Decimal("1") - value / Decimal("100"))
        elif promotion.discount_type == ShopPromotionDiscountType.fixed_amount:
            price = base_price - value
        else:
            price = value
        return cls._money(max(Decimal("0.00"), price))

    @classmethod
    def calculate_product_price(
        cls,
        product: Product,
        promotions: list[ShopPromotion],
        *,
        category_parents: dict[int, int | None],
        at: datetime | None = None,
        barbershop_pricing: bool | Literal["supplier"] = False,
    ) -> ShopPriceResult:
        """Return the single winning discount using the shared conflict semantics."""
        at = at or datetime.now(SHOP_PROMOTION_TIMEZONE)
        base_price = (
            product.effective_pos_price(barbershop_pricing=barbershop_pricing is True)
            if barbershop_pricing else product.effective_shop_price
        )
        return cls._best_price(
            Decimal(base_price),
            (
                promotion for promotion in promotions
                if cls.is_active_at(promotion, at)
                and cls.matches_product(promotion, product, category_parents=category_parents)
            ),
        )

    @classmethod
    def _best_price(cls, base_price: Decimal, promotions: Iterable[ShopPromotion]) -> ShopPriceResult:
        base_price = cls._money(base_price)
        candidates: list[tuple[Decimal, int, int, ShopPromotion]] = []
        for promotion in promotions:
            price = cls.apply_promotion(base_price, promotion)
            if price >= base_price:
                continue
            candidates.append((price, promotion.priority, promotion.id, promotion))

        if not candidates:
            return ShopPriceResult(
                base_price=base_price,
                price=base_price,
                discount_amount=Decimal("0.00"),
                discount_percent=None,
            )

        price, _priority, _promotion_id, promotion = min(candidates, key=lambda item: item[:3])
        discount_amount = cls._money(base_price - price)
        discount_percent = cls._money(discount_amount / base_price * Decimal("100")) if base_price else None
        return ShopPriceResult(
            base_price=base_price,
            price=price,
            discount_amount=discount_amount,
            discount_percent=discount_percent,
            promotion_id=promotion.id,
            promotion_name=promotion.name,
            promotion_code=promotion.code,
            promotion_trigger=promotion.trigger,
        )

    async def _category_parents(self, session: AsyncSession) -> dict[int, int | None]:
        rows = (await session.execute(select(Category.id, Category.parent_id))).all()
        return {row.id: row.parent_id for row in rows}

    @staticmethod
    def _active_automatic(at: datetime):
        return (
            select(ShopPromotion)
            .where(
                ShopPromotion.trigger == ShopPromotionTrigger.automatic,
                ShopPromotion.is_active.is_(True),
                or_(ShopPromotion.starts_at.is_(None), ShopPromotion.starts_at <= at),
                or_(ShopPromotion.ends_at.is_(None), ShopPromotion.ends_at > at),
            )
            .order_by(ShopPromotion.priority.asc(), ShopPromotion.id.asc())
        )

    async def _automatic_promotions(self, session: AsyncSession, *, at: datetime) -> list[ShopPromotion]:
        stmt = self._active_automatic(at).options(
            selectinload(ShopPromotion.products).load_only(Product.id),
            selectinload(ShopPromotion.categories).load_only(Category.id),
            selectinload(ShopPromotion.brands).load_only(Brand.id),
        )
        return list((await session.execute(stmt)).scalars().all())

    async def price_catalog(
        self,
        session: AsyncSession,
        products: Iterable[tuple[int, int | None, int | None, Decimal]],
        *,
        category_parents: dict[int, int | None],
    ) -> dict[int, ShopPriceResult]:
        """Price rows of product id, category id, brand id and base price at one instant."""
        at = datetime.now(SHOP_PROMOTION_TIMEZONE)
        global_rules: set[ShopPromotion] = set()
        by_product: dict[int, set[ShopPromotion]] = defaultdict(set)
        by_brand: dict[int, set[ShopPromotion]] = defaultdict(set)
        by_category: dict[int, set[ShopPromotion]] = defaultdict(set)
        by_ancestor: dict[int, set[ShopPromotion]] = defaultdict(set)
        # Catalog reads only need target IDs. Independent aggregates avoid both
        # three extra queries and a product × brand × category join.
        def target_ids(column):
            return select(func.array_agg(column)).where(
                column.table.c.promotion_id == ShopPromotion.id,
            ).scalar_subquery()

        stmt = self._active_automatic(at).options(raiseload("*")).add_columns(
            target_ids(shop_promotion_products.c.product_id),
            target_ids(shop_promotion_brands.c.brand_id),
            target_ids(shop_promotion_categories.c.category_id),
        )
        for rule, product_ids, brand_ids, category_ids in await session.execute(stmt):
            if not self.is_active_at(rule, at):
                continue
            if rule.applies_to_all_products:
                global_rules.add(rule)
                continue
            for product_id in product_ids or ():
                by_product[product_id].add(rule)
            for brand_id in brand_ids or ():
                by_brand[brand_id].add(rule)
            category_rules = by_ancestor if rule.include_subcategories else by_category
            for category_id in category_ids or ():
                category_rules[category_id].add(rule)

        @cache
        def rules_for_category(category_id: int | None) -> frozenset[ShopPromotion]:
            rules = set(by_category.get(category_id, ()))
            for ancestor_id in self.category_ancestor_ids(category_id, category_parents):
                rules.update(by_ancestor.get(ancestor_id, ()))
            return frozenset(rules)

        @cache
        def rules_for_scope(category_id: int | None, brand_id: int | None) -> frozenset[ShopPromotion]:
            return rules_for_category(category_id) | global_rules | by_brand.get(brand_id, set())

        @cache
        def price(base: Decimal, rules: frozenset[ShopPromotion]) -> ShopPriceResult:
            return self._best_price(base, rules)

        prices: dict[int, ShopPriceResult] = {}
        for product_id, category_id, brand_id, base in products:
            rules = rules_for_scope(category_id, brand_id)
            if product_rules := by_product.get(product_id):
                rules = rules | product_rules
            prices[product_id] = price(base, rules)
        return prices

    async def _promotion_by_code(
        self,
        session: AsyncSession,
        code: str,
        *,
        at: datetime | None,
        for_update: bool = False,
    ) -> ShopPromotion:
        normalized = normalize_shop_promotion_code(code)
        stmt = (
            select(ShopPromotion)
            .options(*self.promotion_options)
            .where(
                ShopPromotion.trigger == ShopPromotionTrigger.promocode,
                ShopPromotion.code == normalized,
            )
        )
        if for_update:
            stmt = stmt.with_for_update()
        promotion = (
            await session.execute(stmt)
        ).scalar_one_or_none()
        if promotion is None or not self.is_active_at(promotion, at or datetime.now(SHOP_PROMOTION_TIMEZONE)):
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Promo code is invalid or inactive")
        return promotion

    async def _validate_usage_limits(
        self,
        session: AsyncSession,
        promotion: ShopPromotion,
        *,
        customer_phone: str | None,
        customer_id: int | None = None,
    ) -> None:
        base_conditions = (
            Order.promo_code == promotion.code,
            Order.status != OrderStatus.cancelled,
        )
        if promotion.usage_limit is not None:
            total_uses = (
                await session.execute(select(func.count(Order.id)).where(*base_conditions))
            ).scalar_one()
            if total_uses >= promotion.usage_limit:
                raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Promo code usage limit reached")
        if promotion.usage_limit_per_customer is not None:
            if customer_id is None and not customer_phone:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Customer phone is required for this promo code",
                )
            # The recipient phone can differ from the account's verified phone.
            # Authenticated limits follow account ownership; guests retain the
            # phone-based limit without claiming ownership of any account.
            customer_condition = (
                Order.customer_id == customer_id
                if customer_id is not None
                else Order.customer_phone == customer_phone
            )
            customer_uses = (
                await session.execute(
                    select(func.count(Order.id)).where(*base_conditions, customer_condition)
                )
            ).scalar_one()
            if customer_uses >= promotion.usage_limit_per_customer:
                raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Customer promo code limit reached")

    def _pos_promotion_prices(self, products, promotion, *, category_parents, at, barbershop_pricing):
        # Automatic promotions normally have no quota or customer requirement.
        if promotion.usage_limit is not None or promotion.usage_limit_per_customer is not None:
            return {}
        matches = {}
        for product in products:
            price = self.calculate_product_price(
                product, [promotion], category_parents=category_parents, at=at, barbershop_pricing=barbershop_pricing,
            )
            if price.promotion_id is not None:
                if price.price <= 0:
                    return {}
                matches[product.id] = price
        return matches

    async def pos_promotion_options(
        self, session: AsyncSession, products: list[Product], *, barbershop_pricing: bool | Literal["supplier"] = False,
    ) -> list[dict]:
        at = datetime.now(SHOP_PROMOTION_TIMEZONE)
        automatic = await self._automatic_promotions(session, at=at)
        if not automatic:
            return []
        parents = await self._category_parents(session)
        zero_price_products = {
            product.id for product in products
            if self.calculate_product_price(
                product, automatic, category_parents=parents, at=at, barbershop_pricing=barbershop_pricing,
            ).price <= 0
        }
        options = []
        for promotion in automatic:
            matches = self._pos_promotion_prices(
                products, promotion, category_parents=parents, at=at, barbershop_pricing=barbershop_pricing,
            )
            if matches and zero_price_products.issubset(matches):
                options.append({"id": promotion.id, "name": promotion.name, "product_ids": sorted(matches)})
        return options

    async def price_products(
        self,
        session: AsyncSession,
        products: list[Product],
        *,
        category_parents: dict[int, int | None] | None = None,
        promo_code: str | None = None,
        customer_phone: str | None = None,
        customer_id: int | None = None,
        validate_code_usage: bool = False,
        lock_code: bool = False,
        at: datetime | None = None,
        pos_promotion_id: int | None = None,
        barbershop_pricing: bool | Literal["supplier"] = False,
    ) -> dict[int, ShopPriceResult]:
        code_promotion: ShopPromotion | None = None
        if promo_code:
            # Checkout locks the promotion row before counting redemptions. The
            # transaction keeps that lock through order insertion and commit,
            # so concurrent checkouts cannot both pass the same limit.
            code_promotion = await self._promotion_by_code(session, promo_code, at=at, for_update=lock_code)
            if validate_code_usage:
                await self._validate_usage_limits(
                    session, code_promotion, customer_phone=customer_phone, customer_id=customer_id,
                )
        # A competing redemption may have held the code lock while automatic
        # promotions changed. Resolve the current automatic prices after the wait.
        at = at or datetime.now(SHOP_PROMOTION_TIMEZONE)
        promotions = await self._automatic_promotions(session, at=at)
        if code_promotion is not None:
            promotions.append(code_promotion)

        if category_parents is None:
            category_parents = await self._category_parents(session)
        prices = {
            product.id: self.calculate_product_price(
                product,
                promotions,
                category_parents=category_parents,
                at=at,
                barbershop_pricing=barbershop_pricing,
            )
            for product in products
        }
        if pos_promotion_id is not None:
            selected = next((promo for promo in promotions if promo.id == pos_promotion_id), None)
            selected_prices = (
                self._pos_promotion_prices(
                    products, selected, category_parents=category_parents, at=at, barbershop_pricing=barbershop_pricing,
                )
                if selected is not None and code_promotion is None else {}
            )
            if not selected_prices:
                raise HTTPException(409, detail={"code": "promotion_not_applicable"})
            prices.update(selected_prices)
        if code_promotion is not None:
            code_has_discount = any(
                self.matches_product(code_promotion, product, category_parents=category_parents)
                and self.apply_promotion(prices[product.id].base_price, code_promotion) < prices[product.id].base_price
                for product in products
            )
            if not code_has_discount:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Promo code does not apply to these products",
                )
        return prices


shop_promotion_service = ShopPromotionService()
