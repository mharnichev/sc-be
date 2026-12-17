from __future__ import annotations

import re
from datetime import UTC, date, datetime, time, timedelta
from typing import Annotated, Literal
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Path, Query, status
from slugify import slugify
from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db_session
from app.dependencies.auth import get_catalog_manager
from app.dependencies.common import PaginationDep
from app.models.brand import Brand
from app.models.catalog_attribute import CatalogAttributeValue
from app.models.category import Category
from app.models.product import Product
from app.models.shop_editorial_page import ShopEditorialPage
from app.repositories.base import BaseRepository
from app.schemas.brand import BrandResponse
from app.schemas.common import PaginatedResponse
from app.schemas.shop_editorial import (
    ShopEditorialBrandLink,
    ShopEditorialBrandResponse,
    ShopEditorialBrandUpdate,
    ShopEditorialFilters,
    ShopEditorialPageCreate,
    ShopEditorialPageResponse,
    ShopEditorialPageUpdate,
    ShopEditorialSitemapItem,
    ShopEditorialSitemapResponse,
)
from app.services.catalog_attribute_selection import products_match_attribute_values
from app.services.catalog_visibility import CatalogVisibility
from app.services.shop_promotion import shop_promotion_service
from app.services.site_redirects import register_automatic_editorial_redirect


public_router = APIRouter()
backoffice_router = APIRouter()
repo = BaseRepository(ShopEditorialPage)
SHOP_TIMEZONE = ZoneInfo("Europe/Kyiv")
EDITORIAL_MINIMUM_COPY_LENGTH = 160
PAGE_SLUG = r"[a-z0-9]+(?:-[a-z0-9]+)*"


def _shop_today() -> date:
    return datetime.now(SHOP_TIMEZONE).date()


def _lastmod(value: datetime) -> str:
    timestamp = value if value.tzinfo is not None else value.replace(tzinfo=UTC)
    return timestamp.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def _plain_text(value: str | None) -> str:
    without_tags = re.sub(r"<[^>]*>", " ", value or "")
    return re.sub(r"\s+", " ", without_tags).strip()


def _brand_copy_length(brand: Brand, language: str) -> int:
    if language == "uk":
        description = _plain_text(brand.description_uk) or _plain_text(brand.description)
        history = _plain_text(brand.history_uk)
    else:
        description = (
            _plain_text(brand.description_en)
            or _plain_text(brand.description_uk)
            or _plain_text(brand.description)
        )
        history = _plain_text(brand.history_en) or _plain_text(brand.history_uk)
    return len(description) + len(history)


def _brand_is_indexable(brand: Brand) -> bool:
    return (
        brand.is_indexable
        and isinstance(brand.slug, str)
        and re.fullmatch(PAGE_SLUG, brand.slug) is not None
        and _brand_copy_length(brand, "uk") >= EDITORIAL_MINIMUM_COPY_LENGTH
    )


def _brand_has_english_translation(brand: Brand) -> bool:
    return len(_plain_text(brand.description_en)) + len(_plain_text(brand.history_en)) >= EDITORIAL_MINIMUM_COPY_LENGTH


def _page_has_english_translation(page: ShopEditorialPage) -> bool:
    return (
        bool(page.title_en and page.title_en.strip())
        and bool(page.intro_en and page.intro_en.strip())
        and bool(page.content_en and page.content_en.strip())
        and len(_plain_text(page.intro_en)) + len(_plain_text(page.content_en)) >= EDITORIAL_MINIMUM_COPY_LENGTH
    )


def _brand_editorial_response(brand: Brand) -> ShopEditorialBrandResponse:
    return ShopEditorialBrandResponse(
        **BrandResponse.model_validate(brand).model_dump(),
        seo_title_uk=brand.seo_title_uk,
        seo_title_en=brand.seo_title_en,
        seo_description_uk=brand.seo_description_uk,
        seo_description_en=brand.seo_description_en,
        is_indexable=brand.is_indexable,
        is_effectively_indexable=_brand_is_indexable(brand),
        content_updated_at=brand.updated_at,
    )


def _page_lifecycle(page: ShopEditorialPage, today: date) -> str:
    if page.publication_status == "draft":
        return "draft"
    if (page.publish_on and page.publish_on > today) or (page.starts_on and page.starts_on > today):
        return "scheduled"
    if page.ends_on and page.ends_on < today:
        return "evergreen" if page.keep_after_end else "expired"
    return "published"


def _page_is_public(page: ShopEditorialPage, today: date) -> bool:
    return _page_lifecycle(page, today) in {"published", "evergreen"}


def _page_has_meaningful_copy(page: ShopEditorialPage) -> bool:
    ukrainian_length = len(_plain_text(page.intro_uk)) + len(_plain_text(page.content_uk))
    english_length = len(_plain_text(page.intro_en or page.intro_uk)) + len(_plain_text(page.content_en or page.content_uk))
    return min(ukrainian_length, english_length) >= EDITORIAL_MINIMUM_COPY_LENGTH


def _page_is_indexable(page: ShopEditorialPage, today: date) -> bool:
    return page.is_indexable and _page_is_public(page, today) and _page_has_meaningful_copy(page)


def _page_content_updated_at(page: ShopEditorialPage, today: date) -> datetime:
    dates = [page.updated_at]
    if _page_is_public(page, today):
        dates.extend(datetime.combine(day, time.min, SHOP_TIMEZONE) for day in (page.publish_on, page.starts_on) if day)
        if page.ends_on and page.ends_on < today:
            dates.append(datetime.combine(page.ends_on + timedelta(days=1), time.min, SHOP_TIMEZONE))
    return max(dates).astimezone(UTC)


def _page_response(page: ShopEditorialPage, today: date, *, is_effectively_indexable: bool) -> ShopEditorialPageResponse:
    return ShopEditorialPageResponse(
        id=page.id,
        page_kind=page.page_kind,
        slug=page.slug,
        url_path=f"/editorial/{page.slug}",
        title_uk=page.title_uk,
        title_en=page.title_en,
        intro_uk=page.intro_uk,
        intro_en=page.intro_en,
        content_uk=page.content_uk,
        content_en=page.content_en,
        seo_title_uk=page.seo_title_uk,
        seo_title_en=page.seo_title_en,
        seo_description_uk=page.seo_description_uk,
        seo_description_en=page.seo_description_en,
        filters=ShopEditorialFilters.model_validate(page.filters_json or {}),
        publication_status=page.publication_status,
        lifecycle=_page_lifecycle(page, today),
        is_indexable=page.is_indexable,
        is_effectively_indexable=is_effectively_indexable,
        content_updated_at=_page_content_updated_at(page, today),
        publish_on=page.publish_on,
        starts_on=page.starts_on,
        ends_on=page.ends_on,
        keep_after_end=page.keep_after_end,
        created_at=page.created_at,
        updated_at=page.updated_at,
    )


def _generated_slug(title: str) -> str:
    normalized = slugify(title, lowercase=True, separator="-").strip("-")[:120].rstrip("-")
    if not normalized or not re.fullmatch(PAGE_SLUG, normalized):
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Add a Latin URL slug")
    return normalized


def _page_create_values(payload: ShopEditorialPageCreate, slug: str) -> dict[str, object]:
    values = payload.model_dump(exclude={"slug", "filters"})
    values["filters_json"] = payload.filters.model_dump(mode="json", exclude_none=True)
    values["slug"] = slug
    return values


async def _validate_filter_references(
    session: AsyncSession,
    filters: ShopEditorialFilters,
) -> None:
    if filters.attribute_value_ids:
        existing = await session.scalar(
            select(func.count(CatalogAttributeValue.id)).where(CatalogAttributeValue.id.in_(filters.attribute_value_ids))
        )
        if existing != len(filters.attribute_value_ids):
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Choose existing attribute values")
    if filters.brand_slug:
        brand_id = await session.scalar(
            select(Brand.id).where(Brand.slug == filters.brand_slug, Brand.is_active.is_(True))
        )
        if brand_id is None:
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Choose an active brand")
    if filters.category_slug:
        visibility = await CatalogVisibility.load(session)
        category_id = await session.scalar(
            select(Category.id).where(
                Category.slug == filters.category_slug,
                visibility.visible_category_clause(),
            )
        )
        if category_id is None:
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Choose a visible category")


def _attribute_facet_filters(page: ShopEditorialPage) -> ShopEditorialFilters | None:
    if page.page_kind == "facet" and (page.filters_json or {}).get("attribute_value_ids"):
        return ShopEditorialFilters.model_validate(page.filters_json)
    return None


async def _attribute_facet_has_products(
    session: AsyncSession,
    filters: ShopEditorialFilters,
    visibility: CatalogVisibility,
) -> bool:
    predicates = [visibility.visible_product_clause(), products_match_attribute_values(filters.attribute_value_ids)]
    if filters.category_slug:
        category_id = next((
            category_id for category_id in visibility.visible_category_ids()
            if visibility.categories_by_id[category_id].slug == filters.category_slug
        ), None)
        if category_id is None:
            return False
        predicates.append(Product.category_id.in_(visibility.descendant_ids(category_id)))
    if filters.brand_slug:
        predicates.append(Product.brand_id.in_(select(Brand.id).where(Brand.slug == filters.brand_slug)))
    if filters.is_top is not None:
        predicates.append(Product.is_top.is_(filters.is_top))
    if filters.in_stock is not None:
        stock = Product.stock_quantity - func.coalesce(Product.reserved_quantity, 0)
        predicates.append(stock > 0 if filters.in_stock else stock <= 0)
    if filters.price_min is None and filters.price_max is None:
        return bool(await session.scalar(select(select(Product.id).where(*predicates).exists())))

    rows = (await session.execute(select(
        Product.id, Product.category_id, Product.brand_id, func.coalesce(Product.shop_price, Product.price).label("base_price"),
    ).where(*predicates))).all()
    if not rows:
        return False
    prices = await shop_promotion_service.price_catalog(
        session,
        ((row.id, row.category_id, row.brand_id, row.base_price) for row in rows),
        category_parents=visibility.category_parents(),
    )
    return any(
        (filters.price_min is None or result.price >= filters.price_min)
        and (filters.price_max is None or result.price <= filters.price_max)
        for result in prices.values()
    )


async def _editorial_response(
    session: AsyncSession,
    page: ShopEditorialPage,
    today: date,
    visibility: CatalogVisibility | None = None,
) -> ShopEditorialPageResponse:
    is_indexable = _page_is_indexable(page, today)
    filters = _attribute_facet_filters(page) if is_indexable else None
    if filters is not None:
        visibility = visibility if visibility is not None else await CatalogVisibility.load(session)
        is_indexable = await _attribute_facet_has_products(session, filters, visibility)
    return _page_response(page, today, is_effectively_indexable=is_indexable)


async def _public_brand(session: AsyncSession, brand_slug: str) -> Brand | None:
    visibility = await CatalogVisibility.load(session)
    result = await session.execute(
        select(Brand).where(
            Brand.slug == brand_slug,
            Brand.is_active.is_(True),
            Brand.products.any(visibility.visible_product_clause()),
        )
    )
    return result.scalar_one_or_none()


async def _public_editorial_page(session: AsyncSession, slug: str, today: date) -> ShopEditorialPage | None:
    page = await session.scalar(select(ShopEditorialPage).where(ShopEditorialPage.slug == slug))
    if page is None or not _page_is_public(page, today):
        return None
    return page


@public_router.get("/brands", response_model=list[ShopEditorialBrandLink])
async def list_indexable_brand_pages(
    session: AsyncSession = Depends(get_db_session),
) -> list[ShopEditorialBrandLink]:
    visibility = await CatalogVisibility.load(session)
    result = await session.execute(
        select(Brand)
        .where(
            Brand.is_active.is_(True),
            Brand.products.any(visibility.visible_product_clause()),
        )
        .order_by(Brand.name.asc())
        .limit(1000)
    )
    brands = [brand for brand in result.scalars().all() if _brand_is_indexable(brand)]
    return [ShopEditorialBrandLink(slug=brand.slug, lastmod=_lastmod(brand.updated_at)) for brand in brands]


@public_router.get("/brands/{brand_slug}", response_model=ShopEditorialBrandResponse)
async def get_brand_page(
    brand_slug: Annotated[str, Path(min_length=2, max_length=255, pattern=PAGE_SLUG)],
    session: AsyncSession = Depends(get_db_session),
) -> ShopEditorialBrandResponse:
    brand = await _public_brand(session, brand_slug)
    if brand is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Brand page not found")
    return _brand_editorial_response(brand)


@public_router.get("/pages/{slug}", response_model=ShopEditorialPageResponse)
async def get_public_editorial_page(
    slug: Annotated[str, Path(min_length=2, max_length=120, pattern=PAGE_SLUG)],
    session: AsyncSession = Depends(get_db_session),
) -> ShopEditorialPageResponse:
    today = _shop_today()
    page = await _public_editorial_page(session, slug, today)
    if page is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Editorial page not found")
    return await _editorial_response(session, page, today)


@public_router.get("/sitemap", response_model=ShopEditorialSitemapResponse)
async def shop_editorial_sitemap(
    locale: Literal["uk", "en"] = Query("uk"),
    session: AsyncSession = Depends(get_db_session),
) -> ShopEditorialSitemapResponse:
    today = _shop_today()
    editorial_pages = await session.execute(
        select(ShopEditorialPage)
        .where(ShopEditorialPage.publication_status == "published", ShopEditorialPage.is_indexable.is_(True))
        .order_by(ShopEditorialPage.slug.asc())
        .limit(10_000)
    )
    pages = [
        page for page in editorial_pages.scalars().all()
        if _page_is_indexable(page, today)
        and (locale != "en" or _page_has_english_translation(page))
    ]
    visibility = await CatalogVisibility.load(session)
    brands_result = await session.execute(
        select(Brand)
        .where(
            Brand.is_active.is_(True),
            Brand.products.any(visibility.visible_product_clause()),
        )
        .order_by(Brand.slug.asc())
        .limit(1000)
    )
    brands = [
        brand for brand in brands_result.scalars().all()
        if _brand_is_indexable(brand)
        and (locale != "en" or _brand_has_english_translation(brand))
    ]
    items = [
        ShopEditorialSitemapItem(url_path=f"/brands/{brand.slug}", lastmod=_lastmod(brand.updated_at))
        for brand in brands
    ]
    for page in pages:
        filters = _attribute_facet_filters(page)
        if filters is None or await _attribute_facet_has_products(session, filters, visibility):
            items.append(ShopEditorialSitemapItem(
                url_path=f"/editorial/{page.slug}",
                lastmod=_lastmod(_page_content_updated_at(page, today)),
            ))
    items.sort(key=lambda item: item.url_path)
    top_products = select(Product.id).where(visibility.visible_product_clause(), Product.is_top.is_(True))
    return ShopEditorialSitemapResponse(
        items=items,
        has_top_products=bool(await session.scalar(select(top_products.exists()))),
    )


@backoffice_router.get("/brands/{brand_id}", response_model=ShopEditorialBrandResponse)
async def get_backoffice_brand_editorial(
    brand_id: int,
    _: object = Depends(get_catalog_manager),
    session: AsyncSession = Depends(get_db_session),
) -> ShopEditorialBrandResponse:
    brand = await session.get(Brand, brand_id)
    if brand is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Brand not found")
    return _brand_editorial_response(brand)


@backoffice_router.put("/brands/{brand_id}", response_model=ShopEditorialBrandResponse)
async def update_backoffice_brand_editorial(
    brand_id: int,
    payload: ShopEditorialBrandUpdate,
    _: object = Depends(get_catalog_manager),
    session: AsyncSession = Depends(get_db_session),
) -> ShopEditorialBrandResponse:
    brand = await session.get(Brand, brand_id)
    if brand is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Brand not found")
    changes = payload.model_dump(exclude_unset=True)
    if not changes:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Provide at least one change")
    for field, value in changes.items():
        if isinstance(value, str):
            value = value.strip() or None
        setattr(brand, field, value)
    try:
        await session.commit()
    except IntegrityError as error:
        await session.rollback()
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Brand search settings could not be saved") from error
    await session.refresh(brand)
    return _brand_editorial_response(brand)


@backoffice_router.get("/pages", response_model=PaginatedResponse[ShopEditorialPageResponse])
async def list_backoffice_editorial_pages(
    pagination: PaginationDep,
    search: str | None = Query(default=None, max_length=160),
    page_kind: str | None = Query(default=None, pattern=r"^(facet|campaign)$"),
    publication_status: str | None = Query(default=None, pattern=r"^(draft|published)$"),
    _: object = Depends(get_catalog_manager),
    session: AsyncSession = Depends(get_db_session),
) -> PaginatedResponse[ShopEditorialPageResponse]:
    stmt = select(ShopEditorialPage)
    if search:
        pattern = f"%{search.strip()}%"
        stmt = stmt.where(or_(
            ShopEditorialPage.slug.ilike(pattern),
            ShopEditorialPage.title_uk.ilike(pattern),
            ShopEditorialPage.title_en.ilike(pattern),
        ))
    if page_kind:
        stmt = stmt.where(ShopEditorialPage.page_kind == page_kind)
    if publication_status:
        stmt = stmt.where(ShopEditorialPage.publication_status == publication_status)
    total = await session.scalar(select(func.count()).select_from(stmt.order_by(None).subquery()))
    page_result = await session.execute(
        stmt.order_by(ShopEditorialPage.updated_at.desc(), ShopEditorialPage.id.desc())
        .offset((pagination.page - 1) * pagination.page_size)
        .limit(pagination.page_size)
    )
    today = _shop_today()
    pages = page_result.scalars().all()
    visibility = None
    if any(_page_is_indexable(page, today) and _attribute_facet_filters(page) is not None for page in pages):
        visibility = await CatalogVisibility.load(session)
    return PaginatedResponse[ShopEditorialPageResponse](
        total=int(total or 0),
        page=pagination.page,
        page_size=pagination.page_size,
        items=[await _editorial_response(session, page, today, visibility) for page in pages],
    )


@backoffice_router.post("/pages", response_model=ShopEditorialPageResponse, status_code=status.HTTP_201_CREATED)
async def create_editorial_page(
    payload: ShopEditorialPageCreate,
    _: object = Depends(get_catalog_manager),
    session: AsyncSession = Depends(get_db_session),
) -> ShopEditorialPageResponse:
    await _validate_filter_references(session, payload.filters)
    page = ShopEditorialPage(**_page_create_values(payload, payload.slug or _generated_slug(payload.title_uk)))
    session.add(page)
    try:
        await session.commit()
    except IntegrityError as error:
        await session.rollback()
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="That editorial URL is already in use") from error
    await session.refresh(page)
    return await _editorial_response(session, page, _shop_today())


@backoffice_router.get("/pages/{page_id}", response_model=ShopEditorialPageResponse)
async def get_backoffice_editorial_page(
    page_id: int,
    _: object = Depends(get_catalog_manager),
    session: AsyncSession = Depends(get_db_session),
) -> ShopEditorialPageResponse:
    page = await repo.get(session, page_id)
    if page is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Editorial page not found")
    return await _editorial_response(session, page, _shop_today())


@backoffice_router.put("/pages/{page_id}", response_model=ShopEditorialPageResponse)
async def update_editorial_page(
    page_id: int,
    payload: ShopEditorialPageUpdate,
    _: object = Depends(get_catalog_manager),
    session: AsyncSession = Depends(get_db_session),
) -> ShopEditorialPageResponse:
    page = await repo.get(session, page_id)
    if page is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Editorial page not found")

    today = _shop_today()
    was_public = _page_is_public(page, today)
    changes = payload.model_dump(exclude_unset=True)
    merged = {
        "page_kind": changes.get("page_kind", page.page_kind),
        "slug": changes.get("slug", page.slug),
        "title_uk": changes.get("title_uk", page.title_uk),
        "title_en": changes.get("title_en", page.title_en),
        "intro_uk": changes.get("intro_uk", page.intro_uk),
        "intro_en": changes.get("intro_en", page.intro_en),
        "content_uk": changes.get("content_uk", page.content_uk),
        "content_en": changes.get("content_en", page.content_en),
        "seo_title_uk": changes.get("seo_title_uk", page.seo_title_uk),
        "seo_title_en": changes.get("seo_title_en", page.seo_title_en),
        "seo_description_uk": changes.get("seo_description_uk", page.seo_description_uk),
        "seo_description_en": changes.get("seo_description_en", page.seo_description_en),
        "filters": changes.get("filters", page.filters_json),
        "publication_status": changes.get("publication_status", page.publication_status),
        "is_indexable": changes.get("is_indexable", page.is_indexable),
        "publish_on": changes.get("publish_on", page.publish_on),
        "starts_on": changes.get("starts_on", page.starts_on),
        "ends_on": changes.get("ends_on", page.ends_on),
        "keep_after_end": changes.get("keep_after_end", page.keep_after_end),
    }
    if not merged["slug"]:
        merged["slug"] = _generated_slug(str(merged["title_uk"]))
    validated = ShopEditorialPageCreate.model_validate(merged)
    await _validate_filter_references(session, validated.filters)
    previous_path = f"/shop/editorial/{page.slug}"
    previous_slug = page.slug
    for field, value in _page_create_values(validated, validated.slug or _generated_slug(validated.title_uk)).items():
        setattr(page, field, value)

    try:
        await session.flush()
        if previous_slug != page.slug and was_public and _page_is_public(page, today):
            await register_automatic_editorial_redirect(
                session,
                source_path=previous_path,
                target_path=f"/shop/editorial/{page.slug}",
            )
        await session.commit()
    except IntegrityError as error:
        await session.rollback()
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="That editorial URL is already in use") from error
    await session.refresh(page)
    return await _editorial_response(session, page, _shop_today())
