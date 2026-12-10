from __future__ import annotations

import unicodedata
from dataclasses import dataclass
from typing import Literal
from urllib.parse import quote, unquote_to_bytes

from fastapi import HTTPException, status
from sqlalchemy import Integer, String, column, func, or_, select, table, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.category import Category
from app.models.product import Product
from app.models.shop_redirect import ShopRedirect
from app.schemas.shop_redirect import (
    ShopRedirectCreate,
    ShopRedirectListResponse,
    ShopRedirectResponse,
    ShopRedirectUpdate,
)


PUBLIC_STATIC_SHOP_PATHS = frozenset(
    {
        "/shop/",
        "/shop/catalog",
        "/shop/brands",
        "/shop/sale",
        "/shop/top",
        "/shop/contacts",
        "/shop/delivery-payment",
    }
)

_PRODUCT_PATH_PREFIX = "/shop/products/"
_CATEGORY_PATH_PREFIX = "/shop"
_SITEMAP_ENTRIES = table(
    "seo_sitemap_entries",
    column("entity_type", String(16)),
    column("entity_id", Integer),
    column("url_path", String),
)


@dataclass(frozen=True)
class ShopRedirectTarget:
    kind: Literal["product", "category", "static"]
    target_id: int | None
    static_target_path: str | None
    canonical_path: str


def _bad_path() -> HTTPException:
    return HTTPException(status.HTTP_400_BAD_REQUEST, "Use a valid path inside the shop")


def _normalize_shop_path(raw_path: str) -> str:
    """Decode one URI layer and return a safe, human-readable shop pathname."""
    if not raw_path or len(raw_path) > 500 or raw_path != raw_path.strip():
        raise _bad_path()
    if not raw_path.startswith("/shop/"):
        raise _bad_path()

    raw_segments = raw_path.split("/")
    if raw_segments[:2] != ["", "shop"]:
        raise _bad_path()
    if any(segment == "" for segment in raw_segments[2:-1]):
        raise _bad_path()

    trailing_slash = raw_path.endswith("/")
    path_segments: list[str] = ["", "shop"]
    for raw_segment in raw_segments[2:]:
        if raw_segment == "" and trailing_slash and raw_segments[-1] == "":
            continue
        try:
            segment = unquote_to_bytes(raw_segment).decode("utf-8", errors="strict")
        except (UnicodeDecodeError, UnicodeEncodeError):
            raise _bad_path() from None

        if (
            not segment
            or segment in {".", ".."}
            or "/" in segment
            or "\\" in segment
            or "?" in segment
            or "#" in segment
            or "%" in segment
            or any(character.isspace() or unicodedata.category(character).startswith("C") for character in segment)
        ):
            raise _bad_path()
        path_segments.append(segment)

    normalized = "/".join(path_segments)
    if trailing_slash:
        normalized += "/"
    if len(normalized) > 500 or normalized == "/shop/":
        # The shop root is permitted as a destination, but never a useful alias source.
        if normalized != "/shop/":
            raise _bad_path()
    return normalized


def _encoded_location(path: str) -> str:
    return quote(path, safe="/-._~")


def _response(row: ShopRedirect, *, target_is_available: bool = True) -> ShopRedirectResponse:
    return ShopRedirectResponse(
        id=row.id,
        source_path=row.source_path,
        target_path=(row.last_target_path or row.static_target_path) if target_is_available else None,
        origin=row.origin,
        is_active=row.is_active,
        created_at=row.created_at,
    )


async def _category_is_public(session: AsyncSession, category_id: int) -> bool:
    result = await session.scalar(
        text(
            """
            WITH RECURSIVE ancestors(id, parent_id, is_active, path, is_cycle) AS (
                SELECT category.id, category.parent_id, category.is_active,
                    ARRAY[category.id], FALSE
                FROM categories AS category
                WHERE category.id = :category_id
                UNION ALL
                SELECT parent.id, parent.parent_id, parent.is_active,
                    ancestors.path || parent.id, parent.id = ANY(ancestors.path)
                FROM categories AS parent
                JOIN ancestors ON parent.id = ancestors.parent_id
                WHERE NOT ancestors.is_cycle
            )
            SELECT COALESCE(bool_and(is_active) AND NOT bool_or(is_cycle), FALSE)
            FROM ancestors
            """
        ),
        {"category_id": category_id},
    )
    return bool(result)


async def _category_by_canonical_path(
    session: AsyncSession,
    path: str,
) -> ShopRedirectTarget | None:
    if not path.startswith(_CATEGORY_PATH_PREFIX + "/"):
        return None
    sitemap_path = path[len(_CATEGORY_PATH_PREFIX) :]
    category_id = await session.scalar(
        select(_SITEMAP_ENTRIES.c.entity_id)
        .where(
            _SITEMAP_ENTRIES.c.entity_type == "category",
            _SITEMAP_ENTRIES.c.url_path == sitemap_path,
        )
        .limit(1)
    )
    if category_id is None:
        return None
    if not await _category_is_public(session, int(category_id)):
        return None
    return ShopRedirectTarget("category", int(category_id), None, path)


async def _product_by_canonical_path(
    session: AsyncSession,
    path: str,
) -> ShopRedirectTarget | None:
    if not path.startswith(_PRODUCT_PATH_PREFIX):
        return None
    slug = path[len(_PRODUCT_PATH_PREFIX) :]
    if not slug or "/" in slug:
        return None
    product = (
        await session.execute(
            select(Product.id, Product.slug, Product.category_id, Product.is_active).where(Product.slug == slug)
        )
    ).one_or_none()
    if product is None or not product.is_active:
        return None
    if product.category_id is not None and not await _category_is_public(session, product.category_id):
        return None
    return ShopRedirectTarget(
        "product",
        int(product.id),
        None,
        f"{_PRODUCT_PATH_PREFIX}{product.slug}",
    )


async def _target_by_path(session: AsyncSession, path: str) -> ShopRedirectTarget | None:
    if path in PUBLIC_STATIC_SHOP_PATHS:
        return ShopRedirectTarget("static", None, path, path)
    product = await _product_by_canonical_path(session, path)
    if product is not None:
        return product
    return await _category_by_canonical_path(session, path)


async def _current_page_target(
    session: AsyncSession,
    path: str,
    *,
    include_route_variants: bool,
) -> ShopRedirectTarget | None:
    candidates = [path]
    if include_route_variants:
        if path.startswith(_PRODUCT_PATH_PREFIX) and path.endswith("/"):
            candidates.append(path.rstrip("/"))
        if path not in PUBLIC_STATIC_SHOP_PATHS and not path.startswith(_PRODUCT_PATH_PREFIX):
            if path.endswith("/goods/"):
                candidates.append(path[: -len("/goods/")])
            else:
                landing_path = path.rstrip("/")
                if landing_path.startswith("/shop/") and landing_path != "/shop/":
                    candidates.append(f"{landing_path}/goods/")

    for candidate in dict.fromkeys(candidates):
        target = await _target_by_path(session, candidate)
        if target is not None:
            return target
    return None


async def _target_by_reference(
    session: AsyncSession,
    redirect: ShopRedirect,
) -> ShopRedirectTarget | None:
    if redirect.target_kind == "static":
        path = redirect.static_target_path
        if path in PUBLIC_STATIC_SHOP_PATHS:
            return ShopRedirectTarget("static", None, path, path)
        return None

    if redirect.target_id is None:
        return None
    if redirect.target_kind == "product":
        product = await session.get(Product, redirect.target_id)
        if product is None or not product.is_active:
            return None
        if product.category_id is not None and not await _category_is_public(session, product.category_id):
            return None
        path = f"{_PRODUCT_PATH_PREFIX}{product.slug}"
        try:
            if _normalize_shop_path(path) != path:
                return None
        except HTTPException:
            return None
        return ShopRedirectTarget("product", product.id, None, path)

    if redirect.target_kind == "category":
        category = await session.get(Category, redirect.target_id)
        if category is None or not await _category_is_public(session, category.id):
            return None
        url_path = await session.scalar(
            select(_SITEMAP_ENTRIES.c.url_path).where(
                _SITEMAP_ENTRIES.c.entity_type == "category",
                _SITEMAP_ENTRIES.c.entity_id == category.id,
            )
        )
        if url_path is None:
            return None
        path = f"/shop{url_path}"
        try:
            if _normalize_shop_path(path) != path:
                return None
        except HTTPException:
            return None
        return ShopRedirectTarget("category", category.id, None, path)

    return None


def _set_target(redirect: ShopRedirect, target: ShopRedirectTarget) -> None:
    redirect.target_kind = target.kind
    redirect.target_id = target.target_id
    redirect.static_target_path = target.static_target_path
    redirect.last_target_path = target.canonical_path


async def list_shop_redirects(
    session: AsyncSession,
    *,
    search: str | None,
    limit: int,
    offset: int,
) -> ShopRedirectListResponse:
    statement = select(ShopRedirect)
    count_statement = select(func.count()).select_from(ShopRedirect)
    normalized_search = (search or "").strip()
    if normalized_search:
        matches = or_(
            ShopRedirect.source_path.icontains(normalized_search, autoescape=True),
            ShopRedirect.last_target_path.icontains(normalized_search, autoescape=True),
        )
        statement = statement.where(matches)
        count_statement = count_statement.where(matches)

    total = int(await session.scalar(count_statement) or 0)
    redirects = (
        await session.scalars(
            statement.order_by(ShopRedirect.created_at.desc(), ShopRedirect.id.desc())
            .limit(limit)
            .offset(offset)
        )
    ).all()

    product_ids = {row.target_id for row in redirects if row.target_kind == "product"}
    category_ids = {row.target_id for row in redirects if row.target_kind == "category"}
    visible_products: set[int] = set()
    visible_categories: set[int] = set()
    if product_ids:
        visible_products.update(
            await session.scalars(
                select(Product.id).where(
                    Product.id.in_(product_ids), Product.is_active,
                    func.seo_sitemap_category_visible(Product.category_id),
                )
            )
        )
    if category_ids:
        visible_categories.update(
            await session.scalars(
                select(_SITEMAP_ENTRIES.c.entity_id).where(
                    _SITEMAP_ENTRIES.c.entity_type == "category",
                    _SITEMAP_ENTRIES.c.entity_id.in_(category_ids),
                    func.seo_sitemap_category_visible(_SITEMAP_ENTRIES.c.entity_id),
                )
            )
        )

    return ShopRedirectListResponse(
        items=[
            _response(
                row,
                target_is_available=(
                    (row.target_kind == "product" and row.target_id in visible_products)
                    or (row.target_kind == "category" and row.target_id in visible_categories)
                    or row.static_target_path in PUBLIC_STATIC_SHOP_PATHS
                ),
            )
            for row in redirects
        ],
        total=total,
    )


async def create_shop_redirect(
    session: AsyncSession,
    payload: ShopRedirectCreate,
) -> ShopRedirectResponse:
    source_path = _normalize_shop_path(payload.source_path)
    target_path = _normalize_shop_path(payload.target_path)
    if await _current_page_target(session, source_path, include_route_variants=True) is not None:
        raise HTTPException(status.HTTP_409_CONFLICT, "The source path is already a live shop page")
    target = await _target_by_path(session, target_path)
    if target is None:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "The target must be a public shop page")
    if source_path == target.canonical_path:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "A redirect cannot point to itself")

    redirect = ShopRedirect(source_path=source_path, origin="manual", is_active=True)
    _set_target(redirect, target)
    session.add(redirect)
    try:
        await session.commit()
    except IntegrityError:
        await session.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, "A redirect already uses this source path") from None
    await session.refresh(redirect)
    return _response(redirect)


async def update_shop_redirect(
    session: AsyncSession,
    redirect_id: int,
    payload: ShopRedirectUpdate,
) -> ShopRedirectResponse:
    redirect = await session.get(ShopRedirect, redirect_id)
    if redirect is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Redirect not found")
    provided = payload.model_fields_set
    if not provided:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Provide at least one change")

    if redirect.origin == "automatic" and "source_path" in provided:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Automatic redirect sources cannot be changed")

    if "source_path" in provided:
        if payload.source_path is None:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Source path cannot be empty")
        source_path = _normalize_shop_path(payload.source_path)
        if source_path != redirect.source_path and await _current_page_target(
            session, source_path, include_route_variants=True
        ) is not None:
            raise HTTPException(status.HTTP_409_CONFLICT, "The source path is already a live shop page")
        redirect.source_path = source_path

    if "target_path" in provided:
        if payload.target_path is None:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Target path cannot be empty")
        target_path = _normalize_shop_path(payload.target_path)
        target = await _target_by_path(session, target_path)
        if target is None:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "The target must be a public shop page")
        if redirect.source_path == target.canonical_path:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "A redirect cannot point to itself")
        _set_target(redirect, target)
        if redirect.origin == "automatic":
            redirect.origin = "manual"

    if "is_active" in provided:
        if payload.is_active is None:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Activation state cannot be empty")
        redirect.is_active = payload.is_active

    try:
        await session.commit()
    except IntegrityError:
        await session.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, "A redirect already uses this source path") from None
    await session.refresh(redirect)
    return _response(redirect)


async def resolve_shop_redirect(session: AsyncSession, path: str) -> str | None:
    try:
        source_path = _normalize_shop_path(path)
    except HTTPException:
        return None

    redirect = await session.scalar(
        select(ShopRedirect).where(
            ShopRedirect.source_path == source_path,
            ShopRedirect.is_active.is_(True),
        )
    )
    if redirect is None:
        return None
    # Check only registered sources. Unknown paths stay a cheap indexed miss;
    # a path that later became canonical still wins over its old alias.
    if await _current_page_target(session, source_path, include_route_variants=True) is not None:
        return None
    target = await _target_by_reference(session, redirect)
    if target is None or target.canonical_path == source_path:
        return None
    return _encoded_location(target.canonical_path)
