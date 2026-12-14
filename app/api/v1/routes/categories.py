from __future__ import annotations

from collections import defaultdict
from decimal import Decimal
from hashlib import sha256
import json
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from sqlalchemy import Select, exists, false, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload
from slugify import slugify

from app.core.database import get_db_session
from app.dependencies.auth import get_catalog_manager
from app.dependencies.common import PaginationDep, parse_optional_bool_query, parse_optional_int_query
from app.models.brand import Brand
from app.models.category import Category
from app.models.product import Product
from app.repositories.base import BaseRepository
from app.schemas.category import (
    BackofficeCategoryResponse,
    BackofficeCategoryTreeNode,
    CategoryCreate,
    CategoryResponse,
    CategoryTreeNode,
    CategoryUpdate,
)
from app.schemas.common import PaginatedResponse
from app.schemas.product import (
    CategoryFiltersResponse,
    FilterGroupResponse,
    FilterValueResponse,
    PriceRangeResponse,
    ShopProductResponse,
)
from app.services.shop_promotion import shop_promotion_service
from app.services.category import CategoryService
from app.services.catalog_assembly import (
    CATALOG_IMAGE_LIMIT,
    build_shop_product_response,
    product_order_clauses as _product_order_clauses,
    review_stats as _review_stats,
)
from app.services.catalog_visibility import CatalogVisibility
from app.services.catalog_attribute_query import (
    CatalogAttributeDimension,
    aggregate_catalog_attribute_facets,
    facet_value_sort_key as _facet_value_sort_key,
    filter_group_slug as _filter_group_slug,
    filter_label_slug as _filter_label_slug,
    load_filterable_attribute_groups,
    load_filterable_attribute_dimensions,
    product_attribute_selection_clause,
    size_filter_value as _size_filter_value,
)

public_router = APIRouter()
backoffice_router = APIRouter()
repo = BaseRepository(Category)
service = CategoryService()

_KNOWN_CATEGORY_PRODUCTS_PARAMS = {
    "page",
    "page_size",
    "limit",
    "offset",
    "sort",
    "ordering",
    "priceMin",
    "priceMax",
    "price_min",
    "price_max",
    "is_top",
    "has_discount",
}
def _category_node(category: Category) -> CategoryTreeNode:
    return CategoryTreeNode(
        id=category.id,
        name=category.name,
        name_en=category.name_en,
        slug=category.slug,
        description=category.description,
        description_en=category.description_en,
        seo_title=category.seo_title,
        seo_description=category.seo_description,
        is_indexable=category.is_indexable,
        content_updated_at=category.content_updated_at,
        is_active=category.is_active,
        parent_id=category.parent_id,
        created_at=category.created_at,
        updated_at=category.updated_at,
        children=[],
    )


def _backoffice_category_response(
    category: Category,
    visibility: CatalogVisibility,
) -> BackofficeCategoryResponse:
    state = visibility.category_state(category.id)
    return BackofficeCategoryResponse(
        **CategoryResponse.model_validate(category).model_dump(),
        is_effectively_visible=state.is_effectively_visible,
        hidden_reason=state.hidden_reason,
    )


def _category_tree(
    categories: list[Category],
    product_category_ids: set[int],
    *,
    include_empty: bool = False,
) -> list[CategoryTreeNode]:
    nodes: dict[int, CategoryTreeNode] = {
        category.id: _category_node(category)
        for category in categories
    }
    children_by_parent: dict[int | None, list[Category]] = defaultdict(list)
    for category in categories:
        children_by_parent[category.parent_id].append(category)

    def build(category: Category) -> CategoryTreeNode | None:
        node = nodes[category.id].model_copy(update={"children": []})
        for child in children_by_parent.get(category.id, []):
            child_node = build(child)
            if child_node is not None:
                node.children.append(child_node)
        if include_empty or category.id in product_category_ids or node.children:
            return node
        return None

    roots: list[CategoryTreeNode] = []
    for category in children_by_parent.get(None, []):
        root = build(category)
        if root is not None:
            roots.append(root)
    return roots


def _active_categories(visibility: CatalogVisibility) -> list[Category]:
    return sorted(
        (visibility.categories_by_id[category_id] for category_id in visibility.visible_category_ids()),
        key=lambda category: (category.name, category.id),
    )


async def _active_product_category_ids(session: AsyncSession, visibility: CatalogVisibility) -> set[int]:
    has_visible_product = exists(
        select(Product.id).where(
            Product.is_active.is_(True),
            Product.category_id == Category.id,
        )
    )
    return set(
        (
            await session.execute(
                select(Category.id).where(
                    visibility.visible_category_clause(),
                    has_visible_product,
                )
            )
        )
        .scalars()
        .all()
    )


_PUBLIC_SPECIAL_FILTER_GROUP_SLUGS = {"brand", "type"}
_PUBLIC_RESERVED_FILTER_GROUP_SLUGS = _PUBLIC_SPECIAL_FILTER_GROUP_SLUGS | {
    _filter_group_slug(key)
    for key in (
        "category", "attribute", "q", "search", "in_stock", "view", "page", "page_size",
        "limit", "offset", "sort", "ordering", "priceMin", "priceMax", "price_min", "price_max",
        "is_top", "has_discount",
    )
}
_CATEGORY_RESERVED_PARAMETER_SLUGS = _PUBLIC_RESERVED_FILTER_GROUP_SLUGS - {"brand"}


def _selected_filters(request: Request) -> dict[str, set[str]]:
    selected: dict[str, set[str]] = defaultdict(set)
    for key, value in request.query_params.multi_items():
        group_slug = _filter_group_slug(key)
        if (
            key in _KNOWN_CATEGORY_PRODUCTS_PARAMS
            or group_slug in _CATEGORY_RESERVED_PARAMETER_SLUGS
            or not value
        ):
            continue
        for part in value.split(","):
            normalized = part.strip()
            if normalized:
                selected[group_slug].add(slugify(normalized) or normalized.lower())
    return selected


async def _indexed_catalog_facets(
    session: AsyncSession,
    product_ids: list[int],
) -> dict[str, FilterGroupResponse]:
    if not product_ids:
        return {}

    brand_rows = (
        await session.execute(
            select(Brand.slug, Brand.name, func.count(Product.id))
            .join(Product, Product.brand_id == Brand.id)
            .where(Product.id.in_(product_ids))
            .group_by(Brand.slug, Brand.name)
        )
    ).all()
    groups: dict[str, dict[str, Any]] = {}
    brand_values = {
        slug: {"name": name, "count": int(count)}
        for slug, name, count in brand_rows
    }
    if brand_values:
        groups["brand"] = {"name": "Бренд", "values": brand_values}

    facet_counts = await aggregate_catalog_attribute_facets(
        session,
        set(product_ids),
        {},
        _PUBLIC_RESERVED_FILTER_GROUP_SLUGS,
    )
    for facet in facet_counts:
        group = groups.setdefault(facet.group_slug, {"name": facet.group_name, "values": {}})
        group["values"][facet.value_slug] = {"name": facet.value_name, "count": facet.count}

    return {
        group_slug: FilterGroupResponse(
            slug=group_slug,
            name=group["name"],
            values=[
                FilterValueResponse(slug=value_slug, name=value["name"], count=value["count"])
                for value_slug, value in sorted(
                    group["values"].items(),
                    key=lambda item: _facet_value_sort_key(
                        _filter_group_slug(group["name"]),
                        item[1]["name"],
                    ),
                )
                if value["count"] > 0
            ],
        )
        for group_slug, group in groups.items()
        if group["values"]
    }


async def _category_products_stmt(
    session: AsyncSession,
    category_slug: str,
) -> tuple[Select[tuple[Product]], set[int], CatalogVisibility]:
    visibility = await CatalogVisibility.load(session)
    categories = _active_categories(visibility)
    category = next((item for item in categories if item.slug == category_slug), None)
    if category is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Category not found")
    category_ids = visibility.descendant_ids(category.id)
    stmt = (
        select(Product)
        .where(visibility.visible_product_clause(), Product.category_id.in_(category_ids))
    )
    return stmt, category_ids, visibility


async def _category_filter_clauses(
    session: AsyncSession,
    selected_filters: dict[str, set[str]],
) -> list[Any]:
    clauses: list[Any] = []
    if not selected_filters:
        return clauses

    attribute_dimensions: list[CatalogAttributeDimension] = []
    if any(group_slug != "brand" for group_slug in selected_filters):
        attributes = await load_filterable_attribute_groups(session)
        attribute_ids_by_group: dict[str, set[int]] = defaultdict(set)
        for attribute in attributes:
            for group_alias in {
                attribute.attribute_slug,
                _filter_group_slug(attribute.attribute_slug),
                _filter_group_slug(attribute.attribute_name),
            }:
                attribute_ids_by_group[group_alias].add(attribute.attribute_id)
        selected_attribute_ids = {
            attribute_id
            for group_slug in selected_filters
            for attribute_id in attribute_ids_by_group.get(group_slug, ())
        }
        if selected_attribute_ids:
            attribute_dimensions = await load_filterable_attribute_dimensions(
                session,
                attribute_ids=selected_attribute_ids,
            )
    dimensions_by_group: dict[str, dict[int, list[CatalogAttributeDimension]]] = defaultdict(dict)
    for dimension in attribute_dimensions:
        for group_slug in {
            dimension.attribute_slug,
            _filter_group_slug(dimension.attribute_slug),
            _filter_group_slug(dimension.attribute_name),
        }:
            dimensions_by_group[group_slug].setdefault(dimension.attribute_id, []).append(dimension)

    brand_rows = None
    if "brand" in selected_filters:
        brand_rows = (
            await session.execute(select(Brand.id, Brand.slug, Brand.name))
        ).all()

    for group_slug, required_values in selected_filters.items():
        if group_slug == "brand":
            selected_brand_ids = {
                row.id
                for row in brand_rows or ()
                if row.slug in required_values or _filter_label_slug(row.name) in required_values
            }
            clauses.append(Product.brand_id.in_(selected_brand_ids) if selected_brand_ids else false())
            continue

        attribute_options = dimensions_by_group.get(group_slug, {})
        if not attribute_options:
            clauses.append(false())
            continue
        matching_attributes: list[Any] = []
        for attribute_id, dimension_values in attribute_options.items():
            matching_value_ids: set[int] = set()
            known_value_slugs: set[str] = set()
            for dimension in dimension_values:
                value_slugs = {dimension.value_slug, _filter_label_slug(dimension.value_name)}
                normalized = _size_filter_value(
                    _filter_group_slug(dimension.attribute_name),
                    dimension.value_name,
                )
                if normalized:
                    value_slugs.add(normalized[0])
                known_value_slugs.update(value_slugs)
                if not value_slugs.isdisjoint(required_values):
                    matching_value_ids.add(dimension.value_id)
            matching_attributes.append(
                product_attribute_selection_clause(
                    attribute_id,
                    matching_value_ids,
                    required_values - known_value_slugs,
                )
            )
        clauses.append(or_(*matching_attributes))
    return clauses


def _category_product_metadata_stmt(
    stmt: Select[tuple[Product]],
    *,
    include_effective_price: bool = True,
    include_stock_sort: bool = False,
) -> Select[Any]:
    columns: list[Any] = [Product.id.label("id")]
    if include_effective_price:
        columns.extend((
            Product.category_id.label("category_id"),
            Product.brand_id.label("brand_id"),
            func.coalesce(Product.shop_price, Product.price).label("base_price"),
        ))
    if include_stock_sort:
        stock = Product.stock_quantity - func.coalesce(Product.reserved_quantity, 0)
        columns.append((stock <= 0).label("out_of_stock"))
    return stmt.with_only_columns(*columns)


def _category_product_page_stmt(stmt: Select[tuple[Product]]) -> Select[tuple[Product]]:
    return stmt.options(
        selectinload(Product.brand),
        selectinload(Product.category),
        selectinload(Product.images),
        selectinload(Product.image_variants),
    )


def catalog_tree(visibility: CatalogVisibility) -> list[CategoryTreeNode]:
    return _category_tree(_active_categories(visibility), set(), include_empty=True)


@public_router.get("/tree", response_model=list[CategoryTreeNode])
async def public_category_tree(
    request: Request,
    response: Response,
    include_empty: bool = Query(default=False, alias="includeEmpty"),
    session: AsyncSession = Depends(get_db_session),
) -> list[CategoryTreeNode] | Response:
    await session.connection(execution_options={"isolation_level": "REPEATABLE READ"})
    visibility = await CatalogVisibility.load(session)
    categories = _active_categories(visibility)
    product_category_ids = await _active_product_category_ids(session, visibility)
    tree = _category_tree(categories, product_category_ids, include_empty=include_empty)
    etag_payload = json.dumps(
        {
            "include_empty": include_empty,
            "categories": [
                {
                    "id": category.id,
                    "parent_id": category.parent_id,
                    "content_updated_at": category.content_updated_at.isoformat() if category.content_updated_at else None,
                    "is_indexable": category.is_indexable,
                    "has_products": category.id in product_category_ids,
                }
                for category in categories
            ],
        },
        sort_keys=True,
    )
    etag = f'W/"{sha256(etag_payload.encode("utf-8")).hexdigest()}"'
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=status.HTTP_304_NOT_MODIFIED, headers={"ETag": etag})
    response.headers["ETag"] = etag
    return tree


@public_router.get("/{category_slug}/products", response_model=PaginatedResponse[ShopProductResponse])
async def list_category_products(
    category_slug: str,
    request: Request,
    pagination: PaginationDep,
    sort: str | None = Query(default=None),
    ordering: str | None = Query(default=None),
    price_min: Decimal | None = Query(default=None, alias="priceMin", ge=0, le=1000000000, allow_inf_nan=False, decimal_places=2),
    price_max: Decimal | None = Query(default=None, alias="priceMax", ge=0, le=1000000000, allow_inf_nan=False, decimal_places=2),
    price_min_snake: Decimal | None = Query(default=None, alias="price_min", ge=0, le=1000000000, allow_inf_nan=False, decimal_places=2),
    price_max_snake: Decimal | None = Query(default=None, alias="price_max", ge=0, le=1000000000, allow_inf_nan=False, decimal_places=2),
    has_discount: bool | None = Query(default=None, description="Filter by current public discount, excluding unapplied coupons."),
    is_top: bool | None = Query(default=None),
    limit: int | None = Query(default=None, ge=1, le=100),
    offset: int | None = Query(default=None, ge=0),
    session: AsyncSession = Depends(get_db_session),
) -> PaginatedResponse[ShopProductResponse]:
    min_price = price_min if price_min is not None else price_min_snake
    max_price = price_max if price_max is not None else price_max_snake
    if min_price is not None and max_price is not None and min_price > max_price:
        raise HTTPException(status_code=422, detail='Minimum price cannot exceed maximum price')
    await session.connection(execution_options={"isolation_level": "REPEATABLE READ"})
    stmt, _category_ids, visibility = await _category_products_stmt(session, category_slug)
    if is_top is not None:
        stmt = stmt.where(Product.is_top.is_(is_top))
    selected_filters = _selected_filters(request)
    stmt = stmt.where(*await _category_filter_clauses(session, selected_filters))
    sort_value = (sort or ordering or "newest").strip()
    price_sort_ascending = sort_value in {"price_asc", "price", "cheap", "cheaper"}
    price_sort_descending = sort_value in {"price_desc", "-price", "expensive"}
    order_clauses = _product_order_clauses(sort, ordering)
    page_size = limit or pagination.page_size
    page_offset = offset if offset is not None else (pagination.page - 1) * pagination.page_size
    page = page_offset // page_size + 1
    categories = visibility.categories_by_id

    needs_effective_price = (
        has_discount is not None
        or min_price is not None
        or max_price is not None
        or price_sort_ascending
        or price_sort_descending
    )
    if not needs_effective_price:
        count_stmt = select(func.count()).select_from(
            stmt.with_only_columns(Product.id).order_by(None).subquery()
        )
        total = (await session.execute(count_stmt)).scalar_one()
        page_stmt = (
            _category_product_page_stmt(stmt)
            .order_by(*order_clauses)
            .offset(page_offset)
            .limit(page_size)
        )
        paginated = list((await session.execute(page_stmt)).scalars().all())
        if paginated:
            prices = await shop_promotion_service.price_products(
                session,
                paginated,
                category_parents=visibility.category_parents(),
            )
        else:
            prices = {}
    else:
        candidate_stmt = _category_product_metadata_stmt(
            stmt,
            include_effective_price=needs_effective_price,
            include_stock_sort=price_sort_ascending or price_sort_descending,
        )
        if not price_sort_ascending and not price_sort_descending:
            candidate_stmt = candidate_stmt.order_by(*order_clauses)
        candidates = list((await session.execute(candidate_stmt)).all())
        if candidates and needs_effective_price:
            prices = await shop_promotion_service.price_catalog(
                session,
                ((item.id, item.category_id, item.brand_id, item.base_price) for item in candidates),
                category_parents=visibility.category_parents(),
            )
        else:
            prices = {}
        matches = []
        for item in candidates:
            if needs_effective_price:
                pricing = prices[item.id]
                if has_discount is not None and (pricing.price < pricing.base_price) != has_discount:
                    continue
                if min_price is not None and pricing.price < min_price:
                    continue
                if max_price is not None and pricing.price > max_price:
                    continue
            matches.append(item)

        if price_sort_ascending:
            matches.sort(key=lambda item: (item.out_of_stock, prices[item.id].price, item.id))
        elif price_sort_descending:
            matches.sort(key=lambda item: (item.out_of_stock, -prices[item.id].price, item.id))

        total = len(matches)
        page_ids = [item.id for item in matches[page_offset : page_offset + page_size]]
        if page_ids:
            page_stmt = _category_product_page_stmt(stmt).where(Product.id.in_(page_ids))
            loaded = await session.execute(page_stmt)
            products_by_id = {product.id: product for product in loaded.scalars()}
            paginated = [products_by_id[product_id] for product_id in page_ids if product_id in products_by_id]
        else:
            paginated = []
        if not needs_effective_price and paginated:
            prices = await shop_promotion_service.price_products(
                session,
                paginated,
                category_parents=visibility.category_parents(),
            )

    stats = await _review_stats(session, [product.id for product in paginated])
    return PaginatedResponse[ShopProductResponse](
        total=total,
        page=page,
        page_size=page_size,
        items=[
            build_shop_product_response(
                product,
                categories=categories,
                image_limit=CATALOG_IMAGE_LIMIT,
                stats=stats,
                pricing=prices[product.id],
                visibility_state=visibility.product_state(product),
                is_available_for_purchase=visibility.is_available_for_purchase(product),
            )
            for product in paginated
        ],
    )


@public_router.get("/{category_slug}/filters", response_model=CategoryFiltersResponse)
async def category_filters(
    category_slug: str,
    has_discount: bool | None = Query(default=None, description="Filter by current public discount, excluding unapplied coupons."),
    is_top: bool | None = Query(default=None),
    session: AsyncSession = Depends(get_db_session),
) -> CategoryFiltersResponse:
    await session.connection(execution_options={"isolation_level": "REPEATABLE READ"})
    stmt, _category_ids, visibility = await _category_products_stmt(session, category_slug)
    if is_top is not None:
        stmt = stmt.where(Product.is_top.is_(is_top))
    products = list((await session.execute(
        _category_product_metadata_stmt(stmt)
    )).all())
    if products:
        product_prices = await shop_promotion_service.price_catalog(
            session,
            ((product.id, product.category_id, product.brand_id, product.base_price) for product in products),
            category_parents=visibility.category_parents(),
        )
    else:
        product_prices = {}
    if has_discount is not None:
        products = [product for product in products if (product_prices[product.id].price < product_prices[product.id].base_price) == has_discount]
    prices = [product_prices[product.id].price for product in products]
    filters = await _indexed_catalog_facets(session, [product.id for product in products])
    return CategoryFiltersResponse(
        price=PriceRangeResponse(
            min=min(prices) if prices else None,
            max=max(prices) if prices else None,
        ),
        filters=filters,
    )


@public_router.get("", response_model=PaginatedResponse[CategoryResponse])
async def list_categories(
    pagination: PaginationDep,
    search: str | None = Query(default=None),
    session: AsyncSession = Depends(get_db_session),
) -> PaginatedResponse[CategoryResponse]:
    visibility = await CatalogVisibility.load(session)
    stmt = select(Category).order_by(Category.name.asc())
    stmt = stmt.where(visibility.visible_category_clause())
    if search:
        stmt = stmt.where(or_(Category.name.ilike(f"%{search}%"), Category.name_en.ilike(f"%{search}%")))
    items, total = await repo.list(session, stmt=stmt, page=pagination.page, page_size=pagination.page_size)
    return PaginatedResponse[CategoryResponse](
        total=total,
        page=pagination.page,
        page_size=pagination.page_size,
        items=[CategoryResponse.model_validate(item) for item in items],
    )


@public_router.get("/{category_id}", response_model=CategoryResponse)
async def get_category(category_id: int, session: AsyncSession = Depends(get_db_session)) -> CategoryResponse:
    visibility = await CatalogVisibility.load(session)
    category = visibility.categories_by_id.get(category_id)
    if category is None or not visibility.category_state(category_id).is_effectively_visible:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Category not found")
    return CategoryResponse.model_validate(category)


@backoffice_router.get("", response_model=PaginatedResponse[BackofficeCategoryResponse])
async def backoffice_list_categories(
    pagination: PaginationDep,
    is_active: str | None = Query(default=None),
    parent_id: str | None = Query(default=None),
    search: str | None = Query(default=None),
    _: object = Depends(get_catalog_manager),
    session: AsyncSession = Depends(get_db_session),
) -> PaginatedResponse[BackofficeCategoryResponse]:
    visibility = await CatalogVisibility.load(session)
    parsed_is_active = parse_optional_bool_query(is_active, "is_active")
    parsed_parent_id = parse_optional_int_query(parent_id, "parent_id")
    stmt = select(Category).order_by(Category.name.asc())
    if parsed_is_active is not None:
        stmt = stmt.where(Category.is_active.is_(parsed_is_active))
    if parsed_parent_id is not None:
        stmt = stmt.where(Category.parent_id == parsed_parent_id)
    if search:
        stmt = stmt.where(or_(Category.name.ilike(f"%{search}%"), Category.name_en.ilike(f"%{search}%")))
    items, total = await repo.list(session, stmt=stmt, page=pagination.page, page_size=pagination.page_size)
    return PaginatedResponse[BackofficeCategoryResponse](
        total=total,
        page=pagination.page,
        page_size=pagination.page_size,
        items=[_backoffice_category_response(item, visibility) for item in items],
    )


@backoffice_router.get("/tree", response_model=list[BackofficeCategoryTreeNode])
async def backoffice_category_tree(
    _: object = Depends(get_catalog_manager),
    session: AsyncSession = Depends(get_db_session),
) -> list[BackofficeCategoryTreeNode]:
    visibility = await CatalogVisibility.load(session)
    categories = sorted(
        visibility.categories_by_id.values(),
        key=lambda category: (category.name, category.id),
    )

    nodes: dict[int, BackofficeCategoryTreeNode] = {}
    for category in categories:
        response = _backoffice_category_response(category, visibility)
        nodes[category.id] = BackofficeCategoryTreeNode(
            **response.model_dump(),
            children=[],
        )
    roots: list[BackofficeCategoryTreeNode] = []

    for category in categories:
        node = nodes[category.id]
        if category.parent_id and category.parent_id in nodes:
            parent = nodes[category.parent_id]
            parent.children.append(node)
        else:
            roots.append(node)

    return roots


@backoffice_router.get("/{category_id}", response_model=BackofficeCategoryResponse)
async def backoffice_get_category(
    category_id: int,
    _: object = Depends(get_catalog_manager),
    session: AsyncSession = Depends(get_db_session),
) -> BackofficeCategoryResponse:
    visibility = await CatalogVisibility.load(session)
    category = visibility.categories_by_id.get(category_id)
    if not category:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Category not found")
    return _backoffice_category_response(category, visibility)


@backoffice_router.post("", response_model=BackofficeCategoryResponse, status_code=status.HTTP_201_CREATED)
async def create_category(
    payload: CategoryCreate,
    _: object = Depends(get_catalog_manager),
    session: AsyncSession = Depends(get_db_session),
) -> BackofficeCategoryResponse:
    category = await service.create_category(session, payload.model_dump())
    visibility = await CatalogVisibility.load(session)
    return _backoffice_category_response(category, visibility)


@backoffice_router.put("/{category_id}", response_model=BackofficeCategoryResponse)
async def update_category(
    category_id: int,
    payload: CategoryUpdate,
    _: object = Depends(get_catalog_manager),
    session: AsyncSession = Depends(get_db_session),
) -> BackofficeCategoryResponse:
    category = await repo.get(session, category_id)
    if not category:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Category not found")
    updated = await service.update_category(session, category, payload.model_dump(exclude_unset=True))
    visibility = await CatalogVisibility.load(session)
    return _backoffice_category_response(updated, visibility)


@backoffice_router.delete("/{category_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_category(
    category_id: int,
    _: object = Depends(get_catalog_manager),
    session: AsyncSession = Depends(get_db_session),
) -> None:
    category = await repo.get(session, category_id)
    if not category:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Category not found")
    await service.delete_category(session, category)
