from __future__ import annotations

from collections import Counter
import re
from typing import Annotated, Literal

from decimal import Decimal
from typing import Any

from fastapi import (
    APIRouter,
    Depends,
    File,
    Form,
    HTTPException,
    Query,
    Request,
    Response,
    UploadFile,
    status,
)
from pydantic import Field
from sqlalchemy import Select, and_, false, func, inspect as sa_inspect, or_, select, true
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload, load_only, selectinload
from sqlalchemy.orm.attributes import NO_VALUE

from app.core.config import settings
from app.core.database import get_db_session
from app.api.v1.routes.brands import catalog_brands
from app.api.v1.routes.categories import catalog_tree
from app.services.catalog_summary import summarize_catalog
from app.services.catalog_page_cache import CatalogPageSlot, catalog_page_slot
from app.services.sales_access import restricted_master
from app.dependencies.shop_input import SearchText
from app.dependencies.auth import (
    get_current_admin_user,
    get_catalog_manager,
    get_current_customer,
    get_optional_current_customer,
)
from app.dependencies.common import (
    PaginationDep,
    parse_optional_bool_query,
    parse_optional_int_query,
)
from app.models.brand import Brand
from app.models.category import Category
from app.models.customer import Customer
from app.models.product import Product
from app.models.admin_user import AdminUser
from app.models.shop import ProductImageVariant, ProductReview, ProductReviewComment
from app.repositories.base import BaseRepository
from app.schemas.category import CategoryResponse
from app.schemas.common import PaginatedResponse
from app.schemas.product import (
    BackofficeProductResponse,
    FilterGroupResponse,
    FilterValueResponse,
    PriceRangeResponse,
    CatalogListingResponse,
    ProductCardCatalogResponse,
    ProductCatalogResponse,
    ProductCreate,
    ProductImageReorderRequest,
    ProductImageResponse,
    ProductImageVariantResponse,
    ProductImageUpdate,
    ProductRecommendationsResponse,
    ProductResponse,
    ProductReviewCommentCreate,
    ProductReviewCommentResponse,
    ProductReviewCreate,
    ProductReviewListResponse,
    ProductReviewResponse,
    ProductSearchResponse,
    ProductUpdate,
    ProductViewResponse,
    ShopProductCardResponse,
    ShopProductDetailResponse,
    ShopProductResponse,
)
# Compatibility reexports preserve existing helper imports and route-local patches.
from app.services.catalog_assembly import (
    CATALOG_IMAGE_LIMIT,
    product_stock_order_clause,
    product_stock_sort_key,
    _category_path,
    _dedupe_urls,
    _original_product_image_urls,
    build_shop_product_card,
    build_shop_product_response,
    is_new_product as _is_new_product,
    loaded_relationship as _loaded_relationship,
    product_image_alts,
    product_image_urls,
    product_detail_category_path,
    product_order_clauses as _product_order_clauses,
    review_stats as _review_stats,
    volume_variant_responses as _volume_variant_responses,
)
from app.services.catalog_visibility import CatalogVisibility
from app.services.catalog_attribute_query import (
    CatalogAttributeDimension,
    aggregate_catalog_attribute_facets,
    facet_value_sort_key,
    filter_group_slug,
    load_filterable_attribute_dimensions,
    product_attribute_selection_clause,
)
from app.services.merchant_feed import merchant_xml, offer_availability, public_gtin
from app.services.product import ProductService
from app.services.product_images import product_image_service
from app.services.product_search import product_listing_search_clause, product_search_clause
from app.services.catalog_attribute_selection import products_match_attribute_values
from app.services.product_popularity import (
    build_visitor_hash,
    product_popularity_service,
)
from app.services.shop_promotion import shop_promotion_service
from app.services.shop_ingress_limits import admit_shop_subject

public_router = APIRouter()
backoffice_router = APIRouter()
repo = BaseRepository(Product)
service = ProductService()

_EXCLUDED_ATTRIBUTE_KEYS = {
    "images",
    "image_urls",
    "gallery",
    "filters",
    "description",
    "short_description",
    "external_url",
}


async def _paginate(
    session: AsyncSession,
    stmt: Select[tuple[Product]],
    *,
    limit: int,
    offset: int,
) -> tuple[list[Product], int]:
    count_stmt = select(func.count()).select_from(stmt.order_by(None).subquery())
    total = (await session.execute(count_stmt)).scalar_one()
    result = await session.execute(stmt.offset(offset).limit(limit))
    return list(result.scalars().all()), total


def _pagination_from_aliases(
    pagination: Any,
    *,
    limit: int | None,
    offset: int | None,
) -> tuple[int, int, int, int]:
    page_size = limit or pagination.page_size
    page_offset = offset if offset is not None else (pagination.page - 1) * pagination.page_size
    page = page_offset // page_size + 1
    return page_size, page_offset, page, page_size


def _active_product_stmt(visibility: CatalogVisibility) -> Select[tuple[Product]]:
    return (
        select(Product)
        .options(
            selectinload(Product.brand),
            selectinload(Product.category),
            selectinload(Product.images),
            selectinload(Product.image_variants),
        )
        .where(visibility.visible_product_clause())
    )


def _product_card_stmt(visibility: CatalogVisibility) -> Select[tuple[Product]]:
    return (
        select(Product)
        .options(
            load_only(
                Product.id, Product.name, Product.name_en, Product.model_name, Product.product_type, Product.product_type_en, Product.package_size,
                Product.slug, Product.sku, Product.brand_id, Product.category_id, Product.image_url,
                Product.attributes_json, Product.is_active, Product.price, Product.shop_price,
                Product.stock_quantity, Product.reserved_quantity, Product.allow_backorder,
                Product.created_at, Product.is_top,
                Product.is_indexable, Product.content_updated_at,
                raiseload=True,
            ),
            joinedload(Product.brand).load_only(Brand.id, Brand.name, Brand.slug),
            selectinload(Product.images),
            selectinload(Product.image_variants.and_(
                ProductImageVariant.status == "succeeded", ProductImageVariant.is_preferred.is_(True),
            )),
        )
        .where(visibility.visible_product_clause())
    )


def _customer_display_name(customer: Customer | None) -> str | None:
    if customer is None:
        return None
    value = " ".join(part for part in (customer.name, customer.surname) if part).strip()
    return value or None


def _review_response(review: ProductReview, *, comments_count: int | None = None) -> ProductReviewResponse:
    if comments_count is None:
        comments_count = len(review.comments) if _loaded_relationship(review, "comments") else 0
    return ProductReviewResponse(
        id=review.id,
        product_id=review.product_id,
        customer_id=review.customer_id,
        customer_name=_customer_display_name(review.customer if _loaded_relationship(review, "customer") else None),
        rating=review.rating,
        comment=review.comment,
        comments_count=comments_count,
        created_at=review.created_at,
        updated_at=review.updated_at,
    )


async def _review_comment_counts(session: AsyncSession, review_ids: list[int]) -> dict[int, int]:
    if not review_ids:
        return {}
    rows = (
        await session.execute(
            select(ProductReviewComment.review_id, func.count(ProductReviewComment.id))
            .where(ProductReviewComment.review_id.in_(review_ids))
            .group_by(ProductReviewComment.review_id)
        )
    ).all()
    return {review_id: int(count) for review_id, count in rows}


def _review_comment_response(comment: ProductReviewComment) -> ProductReviewCommentResponse:
    return ProductReviewCommentResponse(
        id=comment.id,
        review_id=comment.review_id,
        customer_id=comment.customer_id,
        customer_name=_customer_display_name(comment.customer if _loaded_relationship(comment, "customer") else None),
        comment=comment.comment,
        created_at=comment.created_at,
        updated_at=comment.updated_at,
    )


@public_router.get("/search", response_model=ProductSearchResponse)
async def search_products(
    q: Annotated[SearchText, Query(min_length=3, max_length=120)],
    limit: int = Query(default=8, ge=1, le=20),
    session: AsyncSession = Depends(get_db_session),
) -> ProductSearchResponse:
    visibility = await CatalogVisibility.load(session)
    pattern = f"%{q.strip()}%"
    product_stmt = (
        select(Product)
        .options(selectinload(Product.brand), selectinload(Product.category), selectinload(Product.images), selectinload(Product.image_variants))
        .where(
            visibility.visible_product_clause(),
            product_search_clause(q.strip()),
        )
        .order_by(*_product_order_clauses("name", None))
        .limit(limit)
    )
    category_stmt = (
        select(Category)
        .where(visibility.visible_category_clause(), or_(Category.name.ilike(pattern), Category.name_en.ilike(pattern)))
        .order_by(Category.name.asc())
        .limit(limit)
    )
    products = list((await session.execute(product_stmt)).scalars().all())
    categories = list((await session.execute(category_stmt)).scalars().all())
    categories_by_id = visibility.categories_by_id
    stats = await _review_stats(session, [product.id for product in products])
    prices = await shop_promotion_service.price_products(
        session,
        products,
        category_parents=visibility.category_parents(),
    )
    suggestions = [product.model_name or product.name for product in products[:5]]
    suggestions.extend(category.name for category in categories[:5] if category.name not in suggestions)
    return ProductSearchResponse(
        suggestions=suggestions[:limit],
        products=[
            build_shop_product_response(
                product,
                categories=categories_by_id,
                image_limit=CATALOG_IMAGE_LIMIT,
                stats=stats,
                pricing=prices[product.id],
                visibility_state=visibility.product_state(product),
                is_available_for_purchase=visibility.is_available_for_purchase(product),
            )
            for product in products
        ],
        categories=[CategoryResponse.model_validate(category) for category in categories],
    )


@public_router.get("/google-merchant.xml", response_class=Response)
async def google_merchant_feed(session: AsyncSession = Depends(get_db_session)) -> Response:
    visibility = await CatalogVisibility.load(session)
    stmt = _active_product_stmt(visibility).where(Product.is_indexable.is_(True)).order_by(Product.id)
    products = list((await session.scalars(stmt)).all())
    prices = await shop_promotion_service.price_catalog(
        session,
        ((p.id, p.category_id, p.brand_id, p.effective_shop_price) for p in products),
        category_parents=visibility.category_parents(),
    )
    return Response(
        merchant_xml(products, prices, visibility, settings.public_site_url),
        media_type="application/xml",
        headers={"Cache-Control": "public, max-age=300", "X-Robots-Tag": "noindex"},
    )


async def _public_product_detail(
    session: AsyncSession, *, slug: str | None = None, product_id: int | None = None,
) -> ShopProductDetailResponse:
    visibility = await CatalogVisibility.load(session)
    requested_product_clause = Product.slug == slug if slug is not None else Product.id == product_id
    requested_variant_group = (
        select(Product.variant_group_key)
        .where(
            requested_product_clause,
            Product.volume_ml.is_not(None),
            visibility.visible_product_clause(),
        )
        .scalar_subquery()
    )
    stmt = (
        select(Product)
        .options(
            joinedload(Product.brand),
            joinedload(Product.category),
            selectinload(Product.images),
            selectinload(Product.image_variants.and_(
                ProductImageVariant.status == "succeeded",
                ProductImageVariant.is_preferred.is_(True),
            )).load_only(
                ProductImageVariant.source_url,
                ProductImageVariant.output_url,
                ProductImageVariant.status,
                ProductImageVariant.is_preferred,
            ),
        )
        .where(
            visibility.visible_product_clause(),
            or_(
                requested_product_clause,
                and_(
                    Product.variant_group_key == requested_variant_group,
                    Product.volume_ml.is_not(None),
                ),
            ),
        )
        .order_by(product_stock_order_clause(), Product.volume_ml.asc(), Product.id.asc())
    )
    loaded_products = list((await session.execute(stmt)).scalars().all())
    if slug is not None:
        product = next((item for item in loaded_products if item.slug == slug), None)
    else:
        product = next((item for item in loaded_products if item.id == product_id), None)
    if not product:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Product not found")
    categories = visibility.categories_by_id
    variant_products = (
        loaded_products
        if product.variant_group_key is not None and product.volume_ml is not None
        else []
    )
    price_products = variant_products or [product]
    stats = await _review_stats(session, [item.id for item in price_products])
    prices = await shop_promotion_service.price_catalog(
        session,
        ((item.id, item.category_id, item.brand_id, item.effective_shop_price) for item in price_products),
        category_parents=visibility.category_parents(),
    )
    volume_variants = _volume_variant_responses(variant_products, prices, visibility)
    response = build_shop_product_response(
        product,
        categories=categories,
        stats=stats,
        pricing=prices[product.id],
        visibility_state=visibility.product_state(product),
        is_available_for_purchase=visibility.is_available_for_purchase(product),
        volume_variants=volume_variants,
    )
    category_tree = response.category_tree
    if category_tree:
        category_tree = product_detail_category_path(
            category_tree,
            categories_by_id=categories,
            visible_category_ids=visibility.visible_category_ids(),
        )
    dates = [date for date in (product.content_updated_at, product.public_state_updated_at) if date is not None]
    for category in response.category_tree:
        changed_at = categories[category.id].content_updated_at
        if changed_at is not None:
            dates.append(changed_at)
    for variant in variant_products:
        if variant.public_state_updated_at is not None:
            dates.append(variant.public_state_updated_at)
    return ShopProductDetailResponse(
        **response.model_dump(exclude={"content_updated_at", "category_tree"}),
        category_tree=category_tree,
        content_updated_at=max(dates, default=None),
        offer_availability=offer_availability(product, response.is_available_for_purchase),
        gtin=public_gtin(product.barcode),
        image_alts=product_image_alts(product),
        volume_variant_cards=[
            build_shop_product_card(item, visibility=visibility, stats=stats, pricing=prices[item.id])
            for item in variant_products
        ],
    )


@public_router.get("/by-slug/{slug}", response_model=ShopProductDetailResponse)
async def get_product_by_slug(slug: str, session: AsyncSession = Depends(get_db_session)) -> ShopProductDetailResponse:
    return await _public_product_detail(session, slug=slug)


def _normalized_product_type(value: str | None) -> str:
    return " ".join((value or "").casefold().split())


@public_router.get("/by-slug/{slug}/recommendations", response_model=ProductRecommendationsResponse)
async def get_product_recommendations(
    slug: str, session: AsyncSession = Depends(get_db_session),
) -> ProductRecommendationsResponse:
    # Keep visibility, ranking and card hydration on the same catalog snapshot.
    await session.connection(execution_options={"isolation_level": "REPEATABLE READ"})
    visibility = await CatalogVisibility.load(session)
    ranking_stmt = select(Product).options(load_only(
        Product.id, Product.is_active, Product.category_id, Product.product_type,
        Product.variant_group_key, Product.brand_id, Product.top_score,
        Product.stock_quantity, Product.reserved_quantity, Product.allow_backorder,
        Product.price, Product.shop_price,
    )).where(visibility.visible_product_clause())
    source = (await session.execute(ranking_stmt.where(Product.slug == slug))).scalar_one_or_none()
    if source is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Product not found")
    categories = visibility.categories_by_id
    category = categories.get(source.category_id)
    if category is None:
        return ProductRecommendationsResponse(items=[])

    source_type = _normalized_product_type(source.product_type)
    limit = 8
    available_stock = Product.stock_quantity - func.coalesce(Product.reserved_quantity, 0)
    candidate_stmt = ranking_stmt.where(
        Product.id != source.id,
        or_(available_stock > 0, Product.allow_backorder.is_(True)),
    )
    if source.variant_group_key is not None:
        candidate_stmt = candidate_stmt.where(Product.variant_group_key.is_distinct_from(source.variant_group_key))

    local_products = (await session.scalars(candidate_stmt.where(Product.category_id == category.id))).all()
    candidates = [
        (0 if source_type and _normalized_product_type(product.product_type) == source_type else 1, product)
        for product in local_products
    ]
    family_count = len({
        product.variant_group_key if product.variant_group_key is not None else product.id
        for product in local_products
    })
    # Sibling candidates always rank below the source category, regardless of price.
    if family_count < limit and source_type and category.parent_id in categories:
        sibling_ids = [
            node.id for node in categories.values()
            if node.id != category.id and node.parent_id == category.parent_id
        ]
        if sibling_ids:
            siblings = await session.scalars(candidate_stmt.where(Product.category_id.in_(sibling_ids)))
            candidates.extend((2, product) for product in siblings if _normalized_product_type(product.product_type) == source_type)
    if not candidates:
        return ProductRecommendationsResponse(items=[])

    prices = await shop_promotion_service.price_products(
        session, [source, *(product for _, product in candidates)], category_parents=visibility.category_parents(),
    )
    source_price = prices[source.id].price
    candidates.sort(key=lambda candidate: (
        candidate[0],
        product_stock_sort_key(candidate[1]),
        abs(prices[candidate[1].id].price - source_price),
        source.brand_id is None or candidate[1].brand_id != source.brand_id,
        -candidate[1].top_score,
        candidate[1].id,
    ))

    selected_ids: list[int] = []
    seen_families: set[str] = set()
    for _, product in candidates:
        family = product.variant_group_key
        if family is not None:
            if family in seen_families:
                continue
            seen_families.add(family)
        selected_ids.append(product.id)
        if len(selected_ids) == limit:
            break

    selected = await session.scalars(_active_product_stmt(visibility).where(Product.id.in_(selected_ids)))
    items = {product.id: product for product in selected}
    stats = await _review_stats(session, selected_ids)
    return ProductRecommendationsResponse(items=[
        build_shop_product_response(
            items[pid],
            categories=categories,
            image_limit=CATALOG_IMAGE_LIMIT,
            stats=stats,
            pricing=prices[pid],
            visibility_state=visibility.product_state(items[pid]),
            is_available_for_purchase=True,
        )
        for pid in selected_ids
    ])


def _apply_listing_search(stmt: Select, term: str | None) -> Select:
    if not (term := (term or "").strip()):
        return stmt
    return stmt.where(product_listing_search_clause(term))


def _price_sort_direction(ordering: str) -> int:
    if ordering in {"price_asc", "price", "cheap", "cheaper"}:
        return 1
    if ordering in {"price_desc", "-price", "expensive"}:
        return -1
    return 0


_PUBLIC_RESERVED_FILTER_GROUP_SLUGS = {
    filter_group_slug(key)
    for key in (
        "category", "attribute", "type", "brand", "q", "search", "in_stock", "is_top",
        "has_discount", "priceMin", "priceMax", "price_min", "price_max", "ordering", "sort",
        "page", "page_size", "limit", "offset", "view",
    )
}
_ATTRIBUTE_SELECTOR_RE = re.compile(r"([a-z0-9]+(?:-[a-z0-9]+)*):([a-z0-9]+(?:-[a-z0-9]+)*)")
_MAX_ATTRIBUTE_SELECTORS = 32
_MAX_ATTRIBUTE_GROUPS = 12


def _parse_catalog_attribute_params(selectors: list[str] | None) -> dict[str, set[str]]:
    selected: dict[str, set[str]] = {}
    selectors = selectors or []
    if len(selectors) > _MAX_ATTRIBUTE_SELECTORS:
        raise HTTPException(status_code=422, detail="Too many attribute filters")
    for selector in selectors:
        if len(selector) > 511 or (match := _ATTRIBUTE_SELECTOR_RE.fullmatch(selector)) is None:
            raise HTTPException(status_code=422, detail="Attribute filters must use attribute-slug:value-slug")
        group_slug, value_slug = match.groups()
        selected.setdefault(group_slug, set()).add(value_slug)
    if len(selected) > _MAX_ATTRIBUTE_GROUPS:
        raise HTTPException(status_code=422, detail="Too many attribute filter groups")
    return selected


def _catalog_attribute_selection_clauses(
    selected: dict[str, set[str]],
    dimensions: list[CatalogAttributeDimension],
) -> dict[str, Any]:
    dimensions_by_slug: dict[str, dict[int, list[CatalogAttributeDimension]]] = {}
    for dimension in dimensions:
        dimensions_by_slug.setdefault(dimension.attribute_slug, {}).setdefault(
            dimension.attribute_id,
            [],
        ).append(dimension)

    clauses: dict[str, Any] = {}
    for group_slug, value_slugs in selected.items():
        if filter_group_slug(group_slug) in _PUBLIC_RESERVED_FILTER_GROUP_SLUGS:
            clauses[group_slug] = false()
            continue
        attributes = dimensions_by_slug.get(group_slug, {})
        if not attributes:
            clauses[group_slug] = false()
            continue
        attribute_clauses = []
        for attribute_id, values in attributes.items():
            value_ids = {value.value_id for value in values if value.value_slug in value_slugs}
            attribute_clauses.append(
                product_attribute_selection_clause(attribute_id, value_ids, set())
            )
        clauses[group_slug] = or_(*attribute_clauses)
    return clauses


def _matches_effective_price(price: Decimal, minimum: Decimal | None, maximum: Decimal | None) -> bool:
    return (minimum is None or price >= minimum) and (maximum is None or price <= maximum)


@public_router.get("/catalog", response_model=ProductCatalogResponse | ProductCardCatalogResponse | CatalogListingResponse)
async def list_catalog(
    pagination: PaginationDep,
    category: str | None = Query(default=None, max_length=255),
    types: list[str] | None = Query(default=None, alias="type"),
    brands: list[str] | None = Query(default=None, alias="brand"),
    attributes: list[str] | None = Query(default=None, alias="attribute", max_length=32),
    q: Annotated[SearchText | None, Query(max_length=120)] = None,
    in_stock: bool | None = Query(default=None),
    is_top: bool | None = Query(default=None),
    has_discount: bool | None = Query(default=None),
    price_min: Decimal | None = Query(default=None, alias="priceMin", ge=0, le=1000000000, allow_inf_nan=False, decimal_places=2),
    price_max: Decimal | None = Query(default=None, alias="priceMax", ge=0, le=1000000000, allow_inf_nan=False, decimal_places=2),
    ordering: str | None = Query(default=None),
    limit: int | None = Query(default=None, ge=1, le=100),
    offset: int | None = Query(default=None, ge=0),
    view: Literal["full", "card", "listing"] = "full",
    session: AsyncSession = Depends(get_db_session),
    cache: CatalogPageSlot | None = Depends(catalog_page_slot, scope="function"),
) -> ProductCatalogResponse | ProductCardCatalogResponse | CatalogListingResponse:
    if price_min is not None and price_max is not None and price_min > price_max:
        raise HTTPException(status_code=422, detail="Minimum price cannot exceed maximum price")
    await session.connection(execution_options={"isolation_level": "REPEATABLE READ"})
    if cache is not None and (cached := await cache.read(session)) is not None:
        return cached
    order_clauses = _product_order_clauses(None, ordering)
    page_size, page_offset, page, response_page_size = _pagination_from_aliases(pagination, limit=limit, offset=offset)
    visibility = await CatalogVisibility.load(session)
    visible_ids = visibility.visible_category_ids()
    categories = visibility.categories_by_id
    scope_ids = visible_ids
    root_id = None
    if category is not None:
        root_id = next((cid for cid in visible_ids if categories[cid].slug == category), None)
        if root_id is None:
            raise HTTPException(status_code=404, detail="Category not found")
        scope_ids = visible_ids & visibility.descendant_ids(root_id)

    selected_types, selected_brands = set(types or ()), set(brands or ())
    selected_attributes = _parse_catalog_attribute_params(attributes)
    attribute_dimensions = (
        await load_filterable_attribute_dimensions(session, set(selected_attributes))
        if selected_attributes
        else []
    )
    attribute_clauses = _catalog_attribute_selection_clauses(selected_attributes, attribute_dimensions)
    attribute_match_labels = {
        group_slug: f"attribute_match_{index}"
        for index, group_slug in enumerate(attribute_clauses)
    }
    attribute_id_by_slug = {
        dimension.attribute_slug: dimension.attribute_id
        for dimension in attribute_dimensions
        if filter_group_slug(dimension.attribute_slug) not in _PUBLIC_RESERVED_FILTER_GROUP_SLUGS
    }
    known_attribute_slugs = set(attribute_id_by_slug)

    price_direction = _price_sort_direction((ordering or "newest").strip())
    stock = Product.stock_quantity - func.coalesce(Product.reserved_quantity, 0)
    scope = select(Product.id.label("product_id")).where(visibility.visible_product_clause())
    if root_id is not None:
        scope = scope.where(Product.category_id.in_(scope_ids))
    if is_top is not None:
        scope = scope.where(Product.is_top.is_(is_top))
    if in_stock is not None:
        scope = scope.where(stock > 0 if in_stock else stock <= 0)
    scope = _apply_listing_search(scope, q)
    type_names = {categories[cid].slug: categories[cid].name for cid in scope_ids if cid != root_id}

    paths: dict[int | None, set[str]] = {}

    def type_path(category_id: int | None) -> set[str]:
        if category_id not in paths:
            slugs = set()
            cid = category_id
            while cid in scope_ids and cid != root_id:
                node = categories[cid]
                slugs.add(node.slug)
                cid = node.parent_id
            paths[category_id] = slugs
        return paths[category_id]

    counts: dict[str, Counter[str]] = {"type": Counter(), "brand": Counter()}
    page_stmt = _product_card_stmt(visibility) if view != "full" else _active_product_stmt(visibility)
    # Contextual facets and effective-price ordering need the full candidate set.
    # Plain listings can page in SQL and price just the page and group bounds.
    if (
        not (selected_types or selected_brands or selected_attributes or price_direction)
        and price_min is None and price_max is None and has_discount is None
    ):
        page_query = scope.order_by(*order_clauses).offset(page_offset).limit(page_size)
        items = list(await session.scalars(page_stmt.where(Product.id.in_(page_query)).order_by(*order_clauses)))
        page_items = {item.id: item for item in items}
        page_ids = list(page_items)
        summary = await summarize_catalog(session, scope, items, visibility.category_parents())
        total, prices = summary.total, summary.prices
        min_available, max_available = summary.minimum, summary.maximum
        category_counts = summary.category_counts
        counts["brand"], brand_names = summary.brand_counts, summary.brand_names
        base_product_ids = scope
        exception_product_ids_by_attribute = {}
    else:
        stmt = (
            scope.with_only_columns(
                Product.id, Product.category_id, Product.brand_id,
                func.coalesce(Product.shop_price, Product.price).label("base_price"),
                (stock <= 0).label("out_of_stock"),
                Brand.slug.label("brand_slug"), Brand.name.label("brand_name"),
            )
            .outerjoin(Brand, Product.brand_id == Brand.id)
        )
        if attribute_clauses:
            candidate_selection_clauses = {
                group_slug: clause
                for group_slug, clause in attribute_clauses.items()
                if group_slug in known_attribute_slugs
            }
            candidate_scope = (
                or_(
                    *(
                        and_(*(
                            clause
                            for group_slug, clause in candidate_selection_clauses.items()
                            if group_slug != excluded_group
                        ))
                        if len(candidate_selection_clauses) > 1
                        else true()
                        for excluded_group in candidate_selection_clauses
                    )
                )
                if candidate_selection_clauses
                else true()
            )
            stmt = stmt.where(candidate_scope).add_columns(*(
                clause.label(attribute_match_labels[group_slug])
                for group_slug, clause in attribute_clauses.items()
            ))
        if not price_direction:
            stmt = stmt.order_by(*order_clauses)
        candidates = (await session.execute(stmt)).tuples().all()
        prices = await shop_promotion_service.price_catalog(
            session,
            (row[:4] for row in candidates),
            category_parents=visibility.category_parents(),
        )

        category_counts: Counter[int | None] = Counter()
        brand_names: dict[str, str] = {}
        base_product_ids = set()
        exception_product_ids_by_attribute = {
            attribute_id: set()
            for attribute_id in attribute_id_by_slug.values()
        }
        matches = []
        min_available = max_available = None
        for candidate in candidates:
            product_id, category_id, _, _, out_of_stock, brand_slug, brand_name, *attribute_values = candidate
            pricing = prices[product_id]
            if has_discount is not None and (pricing.price < pricing.base_price) != has_discount:
                continue
            # Match flags follow the order of the clauses added to the select.
            all_attributes_match = all(attribute_values)
            failed_known_attributes = [
                slug for slug, matched in zip(attribute_clauses, attribute_values, strict=True)
                if not matched and slug in known_attribute_slugs
            ] if not all_attributes_match else ()
            known_attributes_match = not failed_known_attributes

            type_matches = not selected_types or not selected_types.isdisjoint(type_path(category_id))
            brand_matches = not selected_brands or brand_slug in selected_brands
            price_matches = _matches_effective_price(pricing.price, price_min, price_max)

            if type_matches and brand_matches and price_matches:
                if not failed_known_attributes:
                    base_product_ids.add(product_id)
                elif len(failed_known_attributes) == 1:
                    exception_attribute_id = attribute_id_by_slug[failed_known_attributes[0]]
                    exception_product_ids_by_attribute[exception_attribute_id].add(product_id)

            if known_attributes_match:
                if price_matches and brand_matches:
                    category_counts[category_id] += 1
                if price_matches and type_matches and brand_slug is not None:
                    counts["brand"][brand_slug] += 1
                    brand_names[brand_slug] = brand_name
                if type_matches and brand_matches:
                    min_available = pricing.price if min_available is None else min(min_available, pricing.price)
                    max_available = pricing.price if max_available is None else max(max_available, pricing.price)
            if all_attributes_match and type_matches and brand_matches and price_matches:
                matches.append((product_id, out_of_stock))

        if price_direction:
            matches.sort(key=lambda pair: (pair[1], price_direction * prices[pair[0]].price, pair[0]))
        page_ids = [product_id for product_id, _ in matches[page_offset : page_offset + page_size]]
        page_items = {}
        if page_ids:
            loaded = await session.execute(page_stmt.where(Product.id.in_(page_ids)))
            page_items = {item.id: item for item in loaded.scalars()}
        total = len(matches)

    for category_id, count in category_counts.items():
        for slug in type_path(category_id):
            counts["type"][slug] += count
    indexed_facet_counts = await aggregate_catalog_attribute_facets(
        session,
        base_product_ids,
        exception_product_ids_by_attribute,
        _PUBLIC_RESERVED_FILTER_GROUP_SLUGS,
    )
    custom_groups: dict[str, dict[str, Any]] = {}
    for facet in indexed_facet_counts:
        group = custom_groups.setdefault(
            facet.group_slug,
            {"name": facet.group_name, "values": {}},
        )
        group["values"][facet.value_slug] = {"name": facet.value_name, "count": facet.count}
    selected_custom_values: dict[str, set[str]] = {}
    for group_slug, selected_values in selected_attributes.items():
        if filter_group_slug(group_slug) in _PUBLIC_RESERVED_FILTER_GROUP_SLUGS:
            continue
        matching_dimensions = [
            dimension
            for dimension in attribute_dimensions
            if dimension.attribute_slug == group_slug
        ]
        if not matching_dimensions:
            continue
        response_group_slug = matching_dimensions[0].attribute_slug
        group = custom_groups.setdefault(
            response_group_slug,
            {"name": matching_dimensions[0].attribute_name, "values": {}},
        )
        selected_custom_values.setdefault(response_group_slug, set())
        for dimension in matching_dimensions:
            if dimension.value_slug in selected_values:
                selected_custom_values[response_group_slug].add(dimension.value_slug)
                group["values"].setdefault(
                    dimension.value_slug,
                    {"name": dimension.value_name, "count": 0},
                )
    stats = await _review_stats(session, list(page_items))
    filters = {
        group: FilterGroupResponse(
            slug=group,
            name=label,
            values=[
                FilterValueResponse(slug=slug, name=names[slug], count=counts[group][slug])
                for slug in sorted(counts[group], key=lambda slug: (names[slug].casefold(), slug))
            ],
        )
        for group, label, names in (("type", "Тип", type_names), ("brand", "Бренд", brand_names))
        if counts[group]
    }
    for group_slug, group in custom_groups.items():
        filters[group_slug] = FilterGroupResponse(
            slug=group_slug,
            name=group["name"],
            values=[
                FilterValueResponse(slug=value_slug, name=value["name"], count=value["count"])
                for value_slug, value in sorted(
                    group["values"].items(),
                    key=lambda item: facet_value_sort_key(
                        filter_group_slug(group["name"]),
                        item[1]["name"],
                    ),
                )
                if value["count"] > 0 or value_slug in selected_custom_values.get(group_slug, set())
            ],
        )
    metadata = dict(
        total=total,
        page=page,
        page_size=response_page_size,
        price=PriceRangeResponse(min=min_available, max=max_available),
        filters=filters,
    )
    if view != "full":
        result = ProductCardCatalogResponse(
            **metadata,
            items=[
                build_shop_product_card(item, visibility=visibility, stats=stats, pricing=prices[product_id])
                for product_id in page_ids if (item := page_items.get(product_id)) is not None
            ],
        )
        if view == "listing":
            result = CatalogListingResponse(
                catalog=result,
                categories=catalog_tree(visibility),
                brands=await catalog_brands(session, visibility),
            )
    else:
        result = ProductCatalogResponse(
            **metadata,
            items=[
                build_shop_product_response(
                    item,
                    categories=categories,
                    image_limit=CATALOG_IMAGE_LIMIT,
                    stats=stats,
                    pricing=prices[item.id],
                    visibility_state=visibility.product_state(item),
                    is_available_for_purchase=visibility.is_available_for_purchase(item),
                )
                for pid in page_ids if (item := page_items.get(pid)) is not None
            ],
        )
    if cache is not None:
        cache.store(result, (item.created_at for item in page_items.values()))
    return result


@public_router.get("", response_model=PaginatedResponse[ShopProductResponse] | PaginatedResponse[ShopProductCardResponse])
async def list_products(
    pagination: PaginationDep,
    ids: list[Annotated[int, Field(gt=0, le=2_147_483_647)]] | None = Query(default=None, min_length=1, max_length=100),
    attribute_value_ids: list[Annotated[int, Field(gt=0, le=2_147_483_647)]] | None = Query(default=None, min_length=1, max_length=40),
    category_id: int | None = Query(default=None),
    brand_id: int | None = Query(default=None),
    category_slug: str | None = Query(default=None),
    brand_slug: str | None = Query(default=None),
    price_min: Decimal | None = Query(default=None, alias="priceMin", ge=0, le=1000000000, allow_inf_nan=False, decimal_places=2),
    price_max: Decimal | None = Query(default=None, alias="priceMax", ge=0, le=1000000000, allow_inf_nan=False, decimal_places=2),
    price_min_snake: Decimal | None = Query(default=None, alias="price_min", ge=0, le=1000000000, allow_inf_nan=False, decimal_places=2),
    price_max_snake: Decimal | None = Query(default=None, alias="price_max", ge=0, le=1000000000, allow_inf_nan=False, decimal_places=2),
    has_discount: bool | None = Query(default=None, description="Filter by the current public price: true for a price below its compare-at base; false for no discount. Automatic promotions only, without coupons."),
    is_top: bool | None = Query(default=None),
    in_stock: bool | None = Query(default=None, description="Filter by positive unreserved local stock"),
    search: Annotated[SearchText | None, Query(max_length=120)] = None,
    q: Annotated[SearchText | None, Query(max_length=120)] = None,
    sort: str | None = Query(default=None),
    ordering: str | None = Query(default=None),
    limit: int | None = Query(default=None, ge=1, le=100),
    offset: int | None = Query(default=None, ge=0),
    view: Literal["full", "card"] = "full",
    session: AsyncSession = Depends(get_db_session),
    cache: CatalogPageSlot | None = Depends(catalog_page_slot, scope="function"),
) -> PaginatedResponse[ShopProductResponse] | PaginatedResponse[ShopProductCardResponse]:
    min_price = price_min if price_min is not None else price_min_snake
    max_price = price_max if price_max is not None else price_max_snake
    if min_price is not None and max_price is not None and min_price > max_price:
        raise HTTPException(status_code=422, detail="Minimum price cannot exceed maximum price")
    price_direction = _price_sort_direction((sort or ordering or "newest").strip())
    uses_effective_price = has_discount is not None or min_price is not None or max_price is not None or price_direction != 0
    if uses_effective_price or cache is not None:
        await session.connection(execution_options={"isolation_level": "REPEATABLE READ"})
    if cache is not None and (cached := await cache.read(session)) is not None:
        return cached
    visibility = await CatalogVisibility.load(session)
    stmt = _product_card_stmt(visibility) if view == "card" else _active_product_stmt(visibility)
    if ids is not None:
        stmt = stmt.where(Product.id.in_(ids))
    if attribute_value_ids:
        stmt = stmt.where(products_match_attribute_values(attribute_value_ids))
    if category_slug:
        category = (
            await session.execute(
                select(Category).where(Category.slug == category_slug, visibility.visible_category_clause())
            )
        ).scalar_one_or_none()
        if not category:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Category not found")
        category_id = category.id
    if brand_slug:
        brand = (await session.execute(select(Brand).where(Brand.slug == brand_slug))).scalar_one_or_none()
        if not brand:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Brand not found")
        brand_id = brand.id
    if category_id:
        if attribute_value_ids and category_slug:
            stmt = stmt.where(Product.category_id.in_(visibility.descendant_ids(category_id)))
        else:
            stmt = stmt.where(Product.category_id == category_id)
    if brand_id:
        stmt = stmt.where(Product.brand_id == brand_id)
    if is_top is not None:
        stmt = stmt.where(Product.is_top.is_(is_top))
    available_stock = Product.stock_quantity - func.coalesce(Product.reserved_quantity, 0)
    if in_stock is not None:
        stmt = stmt.where(available_stock > 0 if in_stock else available_stock <= 0)
    term = (q or search or "").strip()
    if term:
        stmt = stmt.where(product_search_clause(term))
    stmt = stmt.order_by(*_product_order_clauses(sort, ordering))
    page_size, page_offset, page, response_page_size = _pagination_from_aliases(
        pagination,
        limit=limit,
        offset=offset,
    )
    if uses_effective_price:
        candidates = await session.execute((stmt.order_by(None) if price_direction else stmt).with_only_columns(
            Product.id, Product.category_id, Product.brand_id,
            func.coalesce(Product.shop_price, Product.price).label("base_price"),
            (available_stock <= 0).label("out_of_stock"),
        ))
        rows = candidates.all()
        prices = await shop_promotion_service.price_catalog(
            session,
            ((row.id, row.category_id, row.brand_id, row.base_price) for row in rows),
            category_parents=visibility.category_parents(),
        )
        matches = [
            row for row in rows
            if _matches_effective_price(prices[row.id].price, min_price, max_price)
            and (has_discount is None or (prices[row.id].price < prices[row.id].base_price) == has_discount)
        ]
        if price_direction:
            matches.sort(key=lambda row: (row.out_of_stock, price_direction * prices[row.id].price, row.id))
        total = len(matches)
        page_ids = [row.id for row in matches[page_offset : page_offset + page_size]]
        items = []
        if page_ids:
            page_stmt = _product_card_stmt(visibility) if view == "card" else _active_product_stmt(visibility)
            hydrated = await session.scalars(page_stmt.where(Product.id.in_(page_ids)))
            items_by_id = {item.id: item for item in hydrated}
            items = [items_by_id[item_id] for item_id in page_ids]
    else:
        items, total = await _paginate(session, stmt, limit=page_size, offset=page_offset)
        prices = await shop_promotion_service.price_catalog(
            session,
            ((item.id, item.category_id, item.brand_id, item.effective_shop_price) for item in items),
            category_parents=visibility.category_parents(),
        ) if items else {}
    categories = visibility.categories_by_id
    stats = await _review_stats(session, [item.id for item in items])
    if view == "card":
        cards = PaginatedResponse[ShopProductCardResponse](
            total=total,
            page=page,
            page_size=response_page_size,
            items=[
                build_shop_product_card(item, visibility=visibility, stats=stats, pricing=prices[item.id])
                for item in items
            ],
        )
        if cache is not None:
            cache.store(cards, (item.created_at for item in items))
        return cards
    return PaginatedResponse[ShopProductResponse](
        total=total,
        page=page,
        page_size=response_page_size,
        items=[
            build_shop_product_response(
                item,
                categories=categories,
                image_limit=CATALOG_IMAGE_LIMIT,
                stats=stats,
                pricing=prices[item.id],
                visibility_state=visibility.product_state(item),
                is_available_for_purchase=visibility.is_available_for_purchase(item),
            )
            for item in items
        ],
    )


@public_router.get("/{product_id}/reviews", response_model=ProductReviewListResponse)
async def list_product_reviews(
    product_id: int,
    limit: int | None = Query(default=None, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    session: AsyncSession = Depends(get_db_session),
) -> ProductReviewListResponse:
    visibility = await CatalogVisibility.load(session)
    visible_product_id = await session.scalar(
        select(Product.id).where(Product.id == product_id, visibility.visible_product_clause())
    )
    if visible_product_id is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Product not found")
    reviews_stmt = (
        select(ProductReview)
        .options(joinedload(ProductReview.customer).load_only(Customer.name, Customer.surname))
        .where(ProductReview.product_id == product_id)
        .order_by(ProductReview.created_at.desc(), ProductReview.id.desc())
        .offset(offset)
    )
    if limit is not None:
        reviews_stmt = reviews_stmt.limit(limit)
    reviews = list((await session.execute(reviews_stmt)).scalars().all())
    comment_counts = await _review_comment_counts(session, [review.id for review in reviews])
    stats = await _review_stats(session, [product_id])
    average_rating, reviews_count = stats.get(product_id, (None, 0))
    return ProductReviewListResponse(
        total=reviews_count,
        average_rating=average_rating,
        items=[_review_response(review, comments_count=comment_counts.get(review.id, 0)) for review in reviews],
    )


@public_router.post("/{product_id}/reviews", response_model=ProductReviewResponse, status_code=status.HTTP_201_CREATED)
async def upsert_product_review(
    product_id: int,
    payload: ProductReviewCreate,
    current_customer: Customer = Depends(get_current_customer),
    session: AsyncSession = Depends(get_db_session),
) -> ProductReviewResponse:
    await admit_shop_subject('review', f'customer:{current_customer.id}')
    visibility = await CatalogVisibility.load(session)
    product = (
        await session.execute(
            select(Product).where(Product.id == product_id, visibility.visible_product_clause())
        )
    ).scalar_one_or_none()
    if not product:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Product not found")
    review = (
        await session.execute(
            select(ProductReview)
            .options(selectinload(ProductReview.customer), selectinload(ProductReview.comments))
            .where(ProductReview.product_id == product_id, ProductReview.customer_id == current_customer.id)
        )
    ).scalar_one_or_none()
    if review:
        review.rating = payload.rating
        review.comment = payload.comment
    else:
        review = ProductReview(
            product_id=product_id,
            customer_id=current_customer.id,
            rating=payload.rating,
            comment=payload.comment,
        )
        session.add(review)
    await session.commit()
    refreshed = (
        await session.execute(
            select(ProductReview)
            .options(selectinload(ProductReview.customer), selectinload(ProductReview.comments))
            .where(ProductReview.id == review.id)
        )
    ).scalar_one()
    return _review_response(refreshed)


@public_router.delete("/{product_id}/reviews/{review_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_product_review(
    product_id: int,
    review_id: int,
    current_customer: Customer = Depends(get_current_customer),
    session: AsyncSession = Depends(get_db_session),
) -> None:
    visibility = await CatalogVisibility.load(session)
    review = (
        await session.execute(
            select(ProductReview)
            .join(Product, Product.id == ProductReview.product_id)
            .where(
                ProductReview.id == review_id,
                ProductReview.product_id == product_id,
                visibility.visible_product_clause(),
            )
        )
    ).scalar_one_or_none()
    if not review:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Review not found")
    if review.customer_id != current_customer.id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Cannot delete another customer's review")
    await session.delete(review)
    await session.commit()


@public_router.get("/reviews/{review_id}/comments", response_model=list[ProductReviewCommentResponse])
async def list_review_comments(
    review_id: int,
    session: AsyncSession = Depends(get_db_session),
) -> list[ProductReviewCommentResponse]:
    visibility = await CatalogVisibility.load(session)
    comments = list(
        (
            await session.execute(
                select(ProductReviewComment)
                .options(selectinload(ProductReviewComment.customer))
                .join(ProductReview, ProductReview.id == ProductReviewComment.review_id)
                .join(Product, Product.id == ProductReview.product_id)
                .where(ProductReviewComment.review_id == review_id, visibility.visible_product_clause())
                .order_by(ProductReviewComment.created_at.asc(), ProductReviewComment.id.asc())
            )
        )
        .scalars()
        .all()
    )
    return [_review_comment_response(comment) for comment in comments]


@public_router.post(
    "/reviews/{review_id}/comments",
    response_model=ProductReviewCommentResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_review_comment(
    review_id: int,
    payload: ProductReviewCommentCreate,
    current_customer: Customer = Depends(get_current_customer),
    session: AsyncSession = Depends(get_db_session),
) -> ProductReviewCommentResponse:
    await admit_shop_subject('review', f'customer:{current_customer.id}')
    visibility = await CatalogVisibility.load(session)
    review = (
        await session.execute(
            select(ProductReview)
            .join(Product, Product.id == ProductReview.product_id)
            .where(ProductReview.id == review_id, visibility.visible_product_clause())
        )
    ).scalar_one_or_none()
    if not review:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Review not found")
    comment = ProductReviewComment(
        review_id=review_id,
        customer_id=current_customer.id,
        comment=payload.comment,
    )
    session.add(comment)
    await session.commit()
    refreshed = (
        await session.execute(
            select(ProductReviewComment)
            .options(selectinload(ProductReviewComment.customer))
            .where(ProductReviewComment.id == comment.id)
        )
    ).scalar_one()
    return _review_comment_response(refreshed)


@public_router.delete("/reviews/{review_id}/comments/{comment_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_review_comment(
    review_id: int,
    comment_id: int,
    current_customer: Customer = Depends(get_current_customer),
    session: AsyncSession = Depends(get_db_session),
) -> None:
    visibility = await CatalogVisibility.load(session)
    comment = (
        await session.execute(
            select(ProductReviewComment)
            .join(ProductReview, ProductReview.id == ProductReviewComment.review_id)
            .join(Product, Product.id == ProductReview.product_id)
            .where(
                ProductReviewComment.id == comment_id,
                ProductReviewComment.review_id == review_id,
                visibility.visible_product_clause(),
            )
        )
    ).scalar_one_or_none()
    if not comment:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Comment not found")
    if comment.customer_id != current_customer.id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Cannot delete another customer's comment")
    await session.delete(comment)
    await session.commit()


@public_router.post(
    "/{product_id}/view",
    response_model=ProductViewResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
async def record_product_view(
    product_id: int,
    request: Request,
    current_customer: Customer | None = Depends(get_optional_current_customer),
    session: AsyncSession = Depends(get_db_session),
) -> ProductViewResponse:
    visibility = await CatalogVisibility.load(session)
    product = (
        await session.execute(
            select(Product).where(Product.id == product_id, visibility.visible_product_clause())
        )
    ).scalar_one_or_none()
    if not product:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Product not found")
    visitor_hash = build_visitor_hash(
        secret=settings.secret_key,
        customer_id=current_customer.id if current_customer is not None else None,
        visitor_id=request.headers.get("x-visitor-id"),
        client_host=request.client.host if request.client is not None else None,
        user_agent=request.headers.get("user-agent"),
    )
    result = await product_popularity_service.record_view(
        session,
        product_id=product.id,
        visitor_hash=visitor_hash,
    )
    return ProductViewResponse(recorded=result.recorded, viewed_on=result.viewed_on)


@public_router.get("/{product_id}", response_model=ShopProductDetailResponse)
async def get_product(product_id: int, session: AsyncSession = Depends(get_db_session)) -> ShopProductDetailResponse:
    return await _public_product_detail(session, product_id=product_id)


def _backoffice_product_response(
    product: Product, visibility: CatalogVisibility, *, show_shop_price: bool = True, master: bool = False,
) -> BackofficeProductResponse:
    state = visibility.product_state(product)
    images = [
        ProductImageResponse.model_validate(image)
        for image in sorted(product.images, key=lambda item: (item.sort_order, item.id))
    ]
    display_urls = product_image_urls(product)
    data = ProductResponse.model_validate(product).model_dump()
    assignments = sa_inspect(product).attrs.catalog_attribute_values.loaded_value
    attribute_value_ids = [] if assignments is NO_VALUE else sorted(link.value_id for link in assignments)
    data["purchase_unit_cost"] = product.current_purchase_unit_cost
    barbershop_price = product.barbershop_price if show_shop_price or master else None
    if not show_shop_price:
        data["shop_price"] = None
    if master:
        data.update(price=barbershop_price, recommended_retail_price=None, purchase_unit_cost=None)
    return BackofficeProductResponse(
        **data,
        barbershop_price=barbershop_price,
        barbershop_price_override=product.barbershop_price_override if show_shop_price else None,
        effective_shop_price=product.effective_shop_price if show_shop_price else None,
        display_image_url=display_urls[0] if display_urls else None,
        display_image_urls=display_urls,
        is_effectively_visible=state.is_effectively_visible,
        hidden_reason=state.hidden_reason,
        images=images,
        attribute_value_ids=attribute_value_ids,
    )


@backoffice_router.get("/{product_id}/image-variants", response_model=list[ProductImageVariantResponse])
async def list_product_image_variants(
    product_id: int,
    _: object = Depends(get_catalog_manager),
    session: AsyncSession = Depends(get_db_session),
) -> list[ProductImageVariantResponse]:
    product = await session.get(Product, product_id)
    if product is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Product not found")
    result = await session.execute(
        select(ProductImageVariant)
        .where(ProductImageVariant.product_id == product_id)
        .order_by(ProductImageVariant.source_key, ProductImageVariant.created_at.desc())
    )
    return [ProductImageVariantResponse.model_validate(item) for item in result.scalars().all()]


@backoffice_router.get("/{product_id}/images", response_model=list[ProductImageResponse])
async def list_product_images(
    product_id: int,
    _: object = Depends(get_catalog_manager),
    session: AsyncSession = Depends(get_db_session),
) -> list[ProductImageResponse]:
    images = await product_image_service.list_images(session, product_id)
    return [ProductImageResponse.model_validate(image) for image in images]


@backoffice_router.post(
    "/{product_id}/images",
    response_model=ProductImageResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_product_image(
    product_id: int,
    file: UploadFile = File(...),
    alt: str | None = Form(default=None, max_length=255),
    _: object = Depends(get_catalog_manager),
    session: AsyncSession = Depends(get_db_session),
) -> ProductImageResponse:
    image = await product_image_service.create_image(session, product_id, file, alt)
    return ProductImageResponse.model_validate(image)


@backoffice_router.patch("/{product_id}/images/reorder", response_model=list[ProductImageResponse])
async def reorder_product_images(
    product_id: int,
    payload: ProductImageReorderRequest,
    _: object = Depends(get_catalog_manager),
    session: AsyncSession = Depends(get_db_session),
) -> list[ProductImageResponse]:
    images = await product_image_service.reorder_images(session, product_id, payload.image_ids)
    return [ProductImageResponse.model_validate(image) for image in images]


@backoffice_router.put(
    "/{product_id}/images/{image_id}/file",
    response_model=ProductImageResponse,
)
async def replace_product_image_file(
    product_id: int,
    image_id: int,
    file: UploadFile = File(...),
    _: object = Depends(get_catalog_manager),
    session: AsyncSession = Depends(get_db_session),
) -> ProductImageResponse:
    image = await product_image_service.replace_file(session, product_id, image_id, file)
    return ProductImageResponse.model_validate(image)


@backoffice_router.patch("/{product_id}/images/{image_id}", response_model=ProductImageResponse)
async def update_product_image(
    product_id: int,
    image_id: int,
    payload: ProductImageUpdate,
    _: object = Depends(get_catalog_manager),
    session: AsyncSession = Depends(get_db_session),
) -> ProductImageResponse:
    image = await product_image_service.update_image(
        session,
        product_id,
        image_id,
        payload.model_dump(exclude_unset=True),
    )
    return ProductImageResponse.model_validate(image)


@backoffice_router.delete("/{product_id}/images/{image_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_product_image(
    product_id: int,
    image_id: int,
    _: object = Depends(get_catalog_manager),
    session: AsyncSession = Depends(get_db_session),
) -> None:
    await product_image_service.delete_image(session, product_id, image_id)


@backoffice_router.get("", response_model=PaginatedResponse[BackofficeProductResponse])
async def backoffice_list_products(
    pagination: PaginationDep,
    is_active: str | None = Query(default=None),
    availability_status: str | None = Query(default=None),
    category_id: str | None = Query(default=None),
    brand_id: str | None = Query(default=None),
    search: str | None = Query(default=None),
    actor: AdminUser = Depends(get_current_admin_user),
    session: AsyncSession = Depends(get_db_session),
) -> PaginatedResponse[BackofficeProductResponse]:
    master = await restricted_master(session, actor)
    if master and not (actor.can_record_sales and actor.can_accept_qr_payments):
        raise HTTPException(403, "Sales and QR payment permissions required")
    visibility = await CatalogVisibility.load(session)
    parsed_is_active = parse_optional_bool_query(is_active, "is_active")
    parsed_category_id = parse_optional_int_query(category_id, "category_id")
    parsed_brand_id = parse_optional_int_query(brand_id, "brand_id")
    stmt = (
        select(Product)
        .options(
            selectinload(Product.brand),
            selectinload(Product.category),
            selectinload(Product.images),
            selectinload(Product.image_variants),
            selectinload(Product.catalog_attribute_values),
        )
        .order_by(Product.created_at.desc())
    )
    if parsed_is_active is not None:
        stmt = stmt.where(Product.is_active.is_(parsed_is_active))
    if availability_status:
        stmt = stmt.where(Product.availability_status == availability_status)
    if parsed_category_id is not None:
        stmt = stmt.where(Product.category_id == parsed_category_id)
    if parsed_brand_id is not None:
        stmt = stmt.where(Product.brand_id == parsed_brand_id)
    if search:
        stmt = stmt.where(or_(Product.name.ilike(f"%{search}%"), Product.name_en.ilike(f"%{search}%"),
                              Product.product_type_en.ilike(f"%{search}%"), Product.old_name.ilike(f"%{search}%")))
    items, total = await repo.list(session, stmt=stmt, page=pagination.page, page_size=pagination.page_size)
    master = await restricted_master(session, actor)
    return PaginatedResponse[BackofficeProductResponse](
        total=total,
        page=pagination.page,
        page_size=pagination.page_size,
        items=[
            _backoffice_product_response(item, visibility, show_shop_price=actor.is_superuser, master=master)
            for item in items
        ],
    )


@backoffice_router.get("/{product_id}", response_model=BackofficeProductResponse)
async def backoffice_get_product(
    product_id: int,
    actor: AdminUser = Depends(get_current_admin_user),
    session: AsyncSession = Depends(get_db_session),
) -> BackofficeProductResponse:
    master = await restricted_master(session, actor)
    if master and not (actor.can_record_sales and actor.can_accept_qr_payments):
        raise HTTPException(403, "Sales and QR payment permissions required")
    visibility = await CatalogVisibility.load(session)
    stmt = (
        select(Product)
        .options(
            selectinload(Product.brand),
            selectinload(Product.category),
            selectinload(Product.images),
            selectinload(Product.image_variants),
            selectinload(Product.catalog_attribute_values),
        )
        .where(Product.id == product_id)
    )
    result = await session.execute(stmt)
    product = result.scalar_one_or_none()
    if not product:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Product not found")
    return _backoffice_product_response(product, visibility, show_shop_price=actor.is_superuser, master=master)


@backoffice_router.post("", response_model=BackofficeProductResponse, status_code=status.HTTP_201_CREATED)
async def create_product(
    payload: ProductCreate,
    current_user: AdminUser = Depends(get_catalog_manager),
    session: AsyncSession = Depends(get_db_session),
) -> BackofficeProductResponse:
    product = await service.create_product(session, payload.model_dump(), admin_user_id=current_user.id)
    visibility = await CatalogVisibility.load(session)
    product = (
        await session.execute(
            select(Product)
            .options(
                selectinload(Product.brand),
                selectinload(Product.category),
                selectinload(Product.images),
                selectinload(Product.image_variants),
                selectinload(Product.catalog_attribute_values),
            )
            .where(Product.id == product.id)
        )
    ).scalar_one()
    return _backoffice_product_response(product, visibility, show_shop_price=current_user.is_superuser)


@backoffice_router.put("/{product_id}", response_model=BackofficeProductResponse)
async def update_product(
    product_id: int,
    payload: ProductUpdate,
    current_user: AdminUser = Depends(get_catalog_manager),
    session: AsyncSession = Depends(get_db_session),
) -> BackofficeProductResponse:
    product = await repo.get(session, product_id)
    if not product:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Product not found")
    changes = payload.model_dump(exclude_unset=True)
    if "barbershop_price_override" in changes and not current_user.is_superuser:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Administrator access required to change barbershop price")
    if not current_user.is_superuser and changes.get("shop_price") is None:
        changes.pop("shop_price", None)
    updated = await service.update_product(session, product, changes)
    visibility = await CatalogVisibility.load(session)
    updated = (
        await session.execute(
            select(Product)
            .options(
                selectinload(Product.brand),
                selectinload(Product.category),
                selectinload(Product.images),
                selectinload(Product.image_variants),
                selectinload(Product.catalog_attribute_values),
            )
            .where(Product.id == updated.id)
        )
    ).scalar_one()
    return _backoffice_product_response(updated, visibility, show_shop_price=current_user.is_superuser)


@backoffice_router.delete("/{product_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_product(
    product_id: int,
    _: object = Depends(get_catalog_manager),
    session: AsyncSession = Depends(get_db_session),
) -> None:
    product = await repo.get(session, product_id)
    if not product:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Product not found")
    await service.delete_product(session, product)
