from __future__ import annotations

import unicodedata
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Literal
from urllib.parse import quote, unquote_to_bytes
from zoneinfo import ZoneInfo

from fastapi import HTTPException, status
from sqlalchemy import Integer, String, column, func, or_, select, table, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.brand import Brand
from app.models.blog_editorial import BlogEditorialPost
from app.models.category import Category
from app.models.local_editorial import LocalEditorialLocation
from app.models.product import Product
from app.models.shop_editorial_page import ShopEditorialPage
from app.models.site_redirect import SiteRedirect
from app.schemas.site_redirect import (
    RedirectSection,
    RedirectSectionFilter,
    SiteRedirectCreate,
    SiteRedirectListResponse,
    SiteRedirectResponse,
    SiteRedirectUpdate,
)
from app.services.catalog_visibility import CatalogVisibility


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
PUBLIC_STATIC_BARBERSHOP_PATHS = frozenset(
    {
        "/",
        "/about",
        "/barbershop-odesa",
        "/contacts",
        "/services",
        "/masters",
        "/careers",
        "/znyzhka-dlia-zsu",
        "/terms",
        "/blog-faq",
    }
)
PUBLIC_STATIC_BLOG_PATHS = frozenset(
    {
        "/blog/",
        "/blog/posts",
        "/blog/about",
        "/blog/contacts",
        "/blog/terms",
    }
)

_RESERVED_ROOT_SEGMENTS = frozenset(
    {
        "_ipx",
        "_nuxt",
        "admin",
        "api",
        "assets",
        "auth",
        "backoffice",
        "book",
        "booking",
        "bookings",
        "cart",
        "checkout",
        "checkouts",
        "favicon.ico",
        "login",
        "logout",
        "media",
        "orders",
        "payment",
        "payments",
        "private",
        "robots.txt",
        "sitemap.xml",
        "sitemap_index.xml",
        "sitemaps",
        "uploads",
    }
)
_RESERVED_SHOP_SEGMENTS = frozenset(
    {
        "account",
        "assets",
        "cabinet",
        "cart",
        "checkout",
        "favorites",
        "general-balance",
        "login",
        "mock-fiscal-documents",
        "orders",
        "payment",
        "payments",
        "recover",
        "recovery",
        "returns",
        "robots.txt",
        "sitemap.xml",
        "sitemap_index.xml",
        "tracking",
        "wishlist",
    }
)
_RESERVED_BLOG_SEGMENTS = frozenset(
    {"assets", "newsletter", "robots.txt", "sitemap.xml", "sitemap_index.xml", "subscribe", "subscriptions", "unsubscribe"}
)
_RESERVED_PRIVATE_SEGMENTS = frozenset(
    {"auth", "book", "booking", "bookings", "checkout", "login", "logout", "orders", "payment", "payments", "token", "tokens"}
)
_PUBLIC_SLUG_PATTERN = re.compile(r"[\w-]{1,160}\Z", re.UNICODE)
_SITE_REDIRECT_GRAPH_LOCK_KEY = 20_261_210_018_0

_PRODUCT_PATH_PREFIX = "/shop/products/"
_CATEGORY_PATH_PREFIX = "/shop"
_SITEMAP_ENTRIES = table(
    "seo_sitemap_entries",
    column("entity_type", String(16)),
    column("entity_id", Integer),
    column("url_path", String),
)


@dataclass(frozen=True)
class SiteRedirectTarget:
    kind: Literal["product", "category", "static"]
    target_id: int | None
    static_target_path: str | None
    canonical_path: str
    is_verified_canonical: bool = True


def _bad_path() -> HTTPException:
    return HTTPException(status.HTTP_400_BAD_REQUEST, "Use a valid public site path")


def _normalize_site_path(raw_path: str) -> str:
    """Decode one URI layer and return a safe, human-readable site pathname."""
    if not raw_path or len(raw_path) > 500 or raw_path != raw_path.strip():
        raise _bad_path()
    if not raw_path.startswith("/"):
        raise _bad_path()

    raw_segments = raw_path.split("/")
    if any(segment == "" for segment in raw_segments[1:-1]):
        raise _bad_path()

    trailing_slash = raw_path.endswith("/")
    path_segments: list[str] = []
    segments = raw_segments[1:-1] if trailing_slash else raw_segments[1:]
    for raw_segment in segments:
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

    normalized = "/" + "/".join(path_segments)
    if trailing_slash and normalized != "/":
        normalized += "/"
    if len(normalized) > 500:
        raise _bad_path()
    return normalized


def _section_for_path(path: str) -> RedirectSection:
    first_segment = path[1:].split("/", 1)[0] if path.startswith("/") else ""
    if first_segment == "shop":
        return "shop"
    if first_segment == "blog":
        return "blog"
    return "barbershop"


def _is_reserved_path(path: str) -> bool:
    segments = [segment for segment in path.split("/") if segment]
    if segments and segments[0] == "en":
        segments = segments[1:]
    if not segments:
        return False

    first_segment = segments[0].lower()
    if first_segment in _RESERVED_ROOT_SEGMENTS:
        return True
    if first_segment in {"shop", "blog"} and any(
        segment.lower() in {"assets", "robots.txt", "sitemap.xml", "sitemap_index.xml"}
        for segment in segments[1:]
    ):
        return True
    if first_segment == "shop" and len(segments) > 1:
        return segments[1].lower() in _RESERVED_SHOP_SEGMENTS
    if first_segment == "blog" and len(segments) > 1:
        return segments[1].lower() in _RESERVED_BLOG_SEGMENTS
    if first_segment in {"masters", "services"} and len(segments) > 2:
        return any(segment.lower() in _RESERVED_PRIVATE_SEGMENTS for segment in segments[2:])
    return False


def _barbershop_path_without_locale(path: str) -> str:
    if path == "/en":
        return "/"
    if path.startswith("/en/"):
        return path[3:]
    return path


def _is_public_barbershop_static_path(path: str) -> bool:
    return _barbershop_path_without_locale(path) in PUBLIC_STATIC_BARBERSHOP_PATHS


def _is_public_barbershop_dynamic_path(path: str) -> bool:
    if path.endswith("/"):
        return False
    segments = _barbershop_path_without_locale(path).strip("/").split("/")
    return (
        len(segments) == 2
        and segments[0] in {"masters", "services"}
        and _PUBLIC_SLUG_PATTERN.fullmatch(segments[1]) is not None
    )


def _is_public_location_path(path: str) -> bool:
    normalized = _barbershop_path_without_locale(path)
    segments = normalized.strip("/").split("/")
    return (
        normalized == "/barbershop-odesa"
        or (
            len(segments) == 2
            and segments[0] == "locations"
            and _PUBLIC_SLUG_PATTERN.fullmatch(segments[1]) is not None
        )
    )


async def _location_target_by_path(session: AsyncSession, path: str) -> SiteRedirectTarget | None:
    requested_path = _barbershop_path_without_locale(path)
    location = await session.scalar(
        select(LocalEditorialLocation).where(
            LocalEditorialLocation.public_path == requested_path,
            LocalEditorialLocation.is_published.is_(True),
        )
    )
    if location is None:
        return None
    return SiteRedirectTarget("static", None, location.public_path, location.public_path, is_verified_canonical=False)


def _is_public_static_path(path: str) -> bool:
    return (
        path in PUBLIC_STATIC_SHOP_PATHS
        or path in PUBLIC_STATIC_BLOG_PATHS
        or _is_public_barbershop_static_path(path)
    )


def _is_public_static_or_dynamic_target(path: str) -> bool:
    if _is_reserved_path(path):
        return False
    if _is_public_static_path(path) or _is_public_barbershop_dynamic_path(path) or _is_public_location_path(path) or _is_public_shop_editorial_path(path):
        return True
    return _is_public_blog_article_path(path)


def _is_public_blog_article_path(path: str) -> bool:
    if path.endswith("/"):
        return False
    segments = path.strip("/").split("/")
    return (
        len(segments) == 3
        and segments[:2] == ["blog", "posts"]
        and _PUBLIC_SLUG_PATTERN.fullmatch(segments[2]) is not None
    )


def _is_public_shop_editorial_path(path: str) -> bool:
    segments = path.strip("/").split("/")
    return (
        len(segments) == 3
        and segments[0] == "shop"
        and segments[1] in {"brands", "editorial"}
        and re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", segments[2]) is not None
    )


async def _shop_editorial_target_by_path(
    session: AsyncSession,
    path: str,
) -> SiteRedirectTarget | None:
    segments = path.strip("/").split("/")
    if len(segments) != 3 or segments[0] != "shop":
        return None

    slug = segments[2]
    if segments[1] == "brands":
        visibility = await CatalogVisibility.load(session)
        brand_id = await session.scalar(
            select(Brand.id).where(
                Brand.slug == slug,
                Brand.is_active.is_(True),
                Brand.products.any(visibility.visible_product_clause()),
            )
        )
        if brand_id is None:
            return None
        return SiteRedirectTarget("static", None, path, path, is_verified_canonical=False)

    if segments[1] == "editorial":
        today = datetime.now(ZoneInfo("Europe/Kyiv")).date()
        page_id = await session.scalar(
            select(ShopEditorialPage.id).where(
                ShopEditorialPage.slug == slug,
                ShopEditorialPage.publication_status == "published",
                (ShopEditorialPage.publish_on.is_(None)) | (ShopEditorialPage.publish_on <= today),
                (ShopEditorialPage.starts_on.is_(None)) | (ShopEditorialPage.starts_on <= today),
                (ShopEditorialPage.ends_on.is_(None))
                | (ShopEditorialPage.ends_on >= today)
                | ShopEditorialPage.keep_after_end.is_(True),
            )
        )
        if page_id is None:
            return None
        return SiteRedirectTarget("static", None, path, path, is_verified_canonical=False)

    return None


async def _blog_article_target_by_path(
    session: AsyncSession,
    path: str,
) -> SiteRedirectTarget | None:
    if not _is_public_blog_article_path(path):
        return None
    slug = path.rsplit("/", 1)[-1]
    post_id = await session.scalar(
        select(BlogEditorialPost.id).where(
            BlogEditorialPost.slug == slug,
            BlogEditorialPost.status == "published",
        )
    )
    if post_id is None:
        return None
    return SiteRedirectTarget("static", None, path, path, is_verified_canonical=False)


def _validated_path(raw_path: str) -> str:
    path = _normalize_site_path(raw_path)
    if _is_reserved_path(path):
        raise _bad_path()
    return path


def _encoded_location(path: str) -> str:
    return quote(path, safe="/-._~")


def _response(row: SiteRedirect, *, target_is_available: bool = True) -> SiteRedirectResponse:
    return SiteRedirectResponse(
        id=row.id,
        section=row.section,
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
) -> SiteRedirectTarget | None:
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
    return SiteRedirectTarget("category", int(category_id), None, path)


async def _product_by_canonical_path(
    session: AsyncSession,
    path: str,
) -> SiteRedirectTarget | None:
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
    return SiteRedirectTarget(
        "product",
        int(product.id),
        None,
        f"{_PRODUCT_PATH_PREFIX}{product.slug}",
    )


async def _shop_target_by_path(session: AsyncSession, path: str) -> SiteRedirectTarget | None:
    if path in PUBLIC_STATIC_SHOP_PATHS:
        return SiteRedirectTarget("static", None, path, path)
    if _is_public_shop_editorial_path(path):
        return await _shop_editorial_target_by_path(session, path)
    product = await _product_by_canonical_path(session, path)
    if product is not None:
        return product
    return await _category_by_canonical_path(session, path)


async def _target_by_path(session: AsyncSession, path: str) -> SiteRedirectTarget | None:
    if _is_reserved_path(path):
        return None
    if _is_public_location_path(path):
        return await _location_target_by_path(session, path)
    if _is_public_static_path(path):
        return SiteRedirectTarget("static", None, path, path)
    if _is_public_shop_editorial_path(path):
        return await _shop_editorial_target_by_path(session, path)
    if _is_public_blog_article_path(path):
        return await _blog_article_target_by_path(session, path)
    if _is_public_barbershop_dynamic_path(path):
        return SiteRedirectTarget("static", None, path, path, is_verified_canonical=False)
    if _section_for_path(path) == "shop":
        return await _shop_target_by_path(session, path)
    return None


async def _current_page_target(
    session: AsyncSession,
    path: str,
    *,
    include_route_variants: bool,
) -> SiteRedirectTarget | None:
    if _is_public_location_path(path):
        return await _location_target_by_path(session, path)
    if _is_public_blog_article_path(path):
        return await _blog_article_target_by_path(session, path)
    if _section_for_path(path) != "shop":
        if _is_public_static_path(path):
            return SiteRedirectTarget("static", None, path, path)
        if path == "/shop":
            return SiteRedirectTarget("static", None, "/shop/", "/shop/")
        if path == "/blog":
            return SiteRedirectTarget("static", None, "/blog/", "/blog/")
        return None

    candidates = [path]
    if include_route_variants:
        if path == "/shop":
            candidates.append("/shop/")
        elif path == "/shop/":
            candidates.append("/shop")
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
    redirect: SiteRedirect,
) -> SiteRedirectTarget | None:
    if redirect.target_kind == "static":
        path = redirect.static_target_path
        if path and _is_public_shop_editorial_path(path):
            return await _shop_editorial_target_by_path(session, path)
        if path and _is_public_location_path(path):
            return await _location_target_by_path(session, path)
        if path and _is_public_blog_article_path(path):
            return await _blog_article_target_by_path(session, path)
        if path and _is_public_static_or_dynamic_target(path):
            return SiteRedirectTarget(
                "static",
                None,
                path,
                path,
                is_verified_canonical=_is_public_static_path(path),
            )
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
            if _normalize_site_path(path) != path or _section_for_path(path) != "shop":
                return None
        except HTTPException:
            return None
        return SiteRedirectTarget("product", product.id, None, path)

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
            if _normalize_site_path(path) != path or _section_for_path(path) != "shop":
                return None
        except HTTPException:
            return None
        return SiteRedirectTarget("category", category.id, None, path)

    return None


def _set_target(redirect: SiteRedirect, target: SiteRedirectTarget) -> None:
    redirect.target_kind = target.kind
    redirect.target_id = target.target_id
    redirect.static_target_path = target.static_target_path
    redirect.last_target_path = target.canonical_path


async def _ensure_redirect_graph_is_flat(
    session: AsyncSession,
    source_path: str,
    target: SiteRedirectTarget,
    *,
    excluding_id: int | None = None,
) -> None:
    target_path = target.canonical_path
    if source_path == target_path:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "A redirect cannot point to itself")

    target_source_query = select(SiteRedirect.id).where(
        SiteRedirect.source_path == target_path,
        SiteRedirect.is_active.is_(True),
    )
    incoming_target_query = select(SiteRedirect.id).where(
        SiteRedirect.is_active.is_(True),
        or_(SiteRedirect.last_target_path == source_path, SiteRedirect.static_target_path == source_path),
    )
    if excluding_id is not None:
        target_source_query = target_source_query.where(SiteRedirect.id != excluding_id)
        incoming_target_query = incoming_target_query.where(SiteRedirect.id != excluding_id)

    if not target.is_verified_canonical and await session.scalar(target_source_query.limit(1)) is not None:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "The target is already an active redirect source",
        )
    if await session.scalar(incoming_target_query.limit(1)) is not None:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "The source is already targeted by an active redirect",
        )


async def _lock_redirect_graph(session: AsyncSession) -> None:
    await session.execute(
        text("SELECT pg_advisory_xact_lock(:lock_key)"),
        {"lock_key": _SITE_REDIRECT_GRAPH_LOCK_KEY},
    )


async def register_automatic_editorial_redirect(
    session: AsyncSession,
    *,
    source_path: str,
    target_path: str,
) -> SiteRedirect:
    """Record an automatic redirect within the caller's page-update transaction."""
    await _lock_redirect_graph(session)
    source = _validated_path(source_path)
    destination = _validated_path(target_path)
    shop_paths = _is_public_shop_editorial_path(source) and _is_public_shop_editorial_path(destination)
    blog_paths = _is_public_blog_article_path(source) and _is_public_blog_article_path(destination)
    if not shop_paths and not blog_paths:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Use valid editorial paths from one site section")
    if source == destination:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "A redirect cannot point to itself")
    if await _current_page_target(session, source, include_route_variants=True) is not None:
        raise HTTPException(status.HTTP_409_CONFLICT, "The source path is already a live public page")

    target = await _target_by_path(session, destination)
    if target is None:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "The target must be a live editorial page")

    redirect = await session.scalar(select(SiteRedirect).where(SiteRedirect.source_path == source))
    if redirect is not None and redirect.origin != "automatic":
        raise HTTPException(status.HTTP_409_CONFLICT, "A manual redirect already uses this source path")

    target_alias = await session.scalar(
        select(SiteRedirect).where(SiteRedirect.source_path == destination, SiteRedirect.is_active.is_(True))
    )
    if target_alias is not None and target_alias.origin == "automatic":
        target_alias.is_active = False

    incoming_redirects = list((await session.scalars(
        select(SiteRedirect).where(
            SiteRedirect.is_active.is_(True),
            or_(SiteRedirect.last_target_path == source, SiteRedirect.static_target_path == source),
        )
    )).all())
    for incoming in incoming_redirects:
        _set_target(incoming, target)

    if redirect is None:
        redirect = SiteRedirect(
            section="shop" if shop_paths else "blog",
            source_path=source,
            origin="automatic",
            is_active=True,
        )
        session.add(redirect)
    else:
        redirect.is_active = True

    _set_target(redirect, target)
    await _ensure_redirect_graph_is_flat(
        session,
        source,
        target,
        excluding_id=redirect.id,
    )
    await session.flush()
    return redirect


async def list_site_redirects(
    session: AsyncSession,
    *,
    search: str | None,
    section: RedirectSectionFilter,
    limit: int,
    offset: int,
) -> SiteRedirectListResponse:
    statement = select(SiteRedirect)
    count_statement = select(func.count()).select_from(SiteRedirect)
    if section is not None:
        statement = statement.where(SiteRedirect.section == section)
        count_statement = count_statement.where(SiteRedirect.section == section)
    normalized_search = (search or "").strip()
    if normalized_search:
        matches = or_(
            SiteRedirect.source_path.icontains(normalized_search, autoescape=True),
            SiteRedirect.last_target_path.icontains(normalized_search, autoescape=True),
        )
        statement = statement.where(matches)
        count_statement = count_statement.where(matches)

    total = int(await session.scalar(count_statement) or 0)
    redirects = (
        await session.scalars(
            statement.order_by(SiteRedirect.created_at.desc(), SiteRedirect.id.desc())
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

    return SiteRedirectListResponse(
        items=[
            _response(
                row,
                target_is_available=(
                    (row.target_kind == "product" and row.target_id in visible_products)
                    or (row.target_kind == "category" and row.target_id in visible_categories)
                    or (row.static_target_path is not None
                        and _is_public_static_or_dynamic_target(row.static_target_path))
                ),
            )
            for row in redirects
        ],
        total=total,
    )


async def create_site_redirect(
    session: AsyncSession,
    payload: SiteRedirectCreate,
) -> SiteRedirectResponse:
    await _lock_redirect_graph(session)
    source_path = _validated_path(payload.source_path)
    target_path = _validated_path(payload.target_path)
    if await _current_page_target(session, source_path, include_route_variants=True) is not None:
        raise HTTPException(status.HTTP_409_CONFLICT, "The source path is already a live public page")
    target = await _target_by_path(session, target_path)
    if target is None:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "The target must be a known public page")
    await _ensure_redirect_graph_is_flat(session, source_path, target)

    redirect = SiteRedirect(
        section=_section_for_path(source_path),
        source_path=source_path,
        origin="manual",
        is_active=True,
    )
    _set_target(redirect, target)
    session.add(redirect)
    try:
        await session.commit()
    except IntegrityError:
        await session.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, "A redirect already uses this source path") from None
    await session.refresh(redirect)
    return _response(redirect)


async def update_site_redirect(
    session: AsyncSession,
    redirect_id: int,
    payload: SiteRedirectUpdate,
) -> SiteRedirectResponse:
    await _lock_redirect_graph(session)
    redirect = await session.get(SiteRedirect, redirect_id)
    if redirect is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Redirect not found")
    with session.no_autoflush:
        await _apply_site_redirect_update(session, redirect, payload)

    try:
        await session.commit()
    except IntegrityError:
        await session.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, "A redirect already uses this source path") from None
    await session.refresh(redirect)
    return _response(redirect)


async def _apply_site_redirect_update(
    session: AsyncSession,
    redirect: SiteRedirect,
    payload: SiteRedirectUpdate,
) -> None:
    provided = payload.model_fields_set
    if not provided:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Provide at least one change")

    if redirect.origin == "automatic" and "source_path" in provided:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Automatic redirect sources cannot be changed")

    if "source_path" in provided:
        if payload.source_path is None:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Source path cannot be empty")
        source_path = _validated_path(payload.source_path)
        if source_path != redirect.source_path and await _current_page_target(
            session, source_path, include_route_variants=True
        ) is not None:
            raise HTTPException(status.HTTP_409_CONFLICT, "The source path is already a live public page")
        redirect.source_path = source_path
        redirect.section = _section_for_path(source_path)

    if "target_path" in provided:
        if payload.target_path is None:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Target path cannot be empty")
        target_path = _validated_path(payload.target_path)
        target = await _target_by_path(session, target_path)
        if target is None:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "The target must be a known public page")
        _set_target(redirect, target)
        if redirect.origin == "automatic":
            redirect.origin = "manual"

    if "is_active" in provided:
        if payload.is_active is None:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Activation state cannot be empty")
        redirect.is_active = payload.is_active

    if redirect.is_active:
        target = await _target_by_reference(session, redirect)
        if target is not None:
            await _ensure_redirect_graph_is_flat(
                session,
                redirect.source_path,
                target,
                excluding_id=redirect.id,
            )


async def resolve_site_redirect(session: AsyncSession, path: str) -> str | None:
    try:
        source_path = _validated_path(path)
    except HTTPException:
        return None

    redirect = await session.scalar(
        select(SiteRedirect).where(
            SiteRedirect.source_path == source_path,
            SiteRedirect.is_active.is_(True),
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
    if not target.is_verified_canonical:
        chained_redirect = await session.scalar(
            select(SiteRedirect.id)
            .where(
                SiteRedirect.source_path == target.canonical_path,
                SiteRedirect.is_active.is_(True),
            )
            .limit(1)
        )
        if chained_redirect is not None:
            return None
    return _encoded_location(target.canonical_path)
