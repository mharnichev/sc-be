from __future__ import annotations

from datetime import datetime, timezone
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Response, status
from pydantic import ValidationError
from sqlalchemy import and_, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db_session
from app.dependencies.auth import get_superuser
from app.models.booking import BaseService, Master
from app.models.local_editorial import LocalEditorialLocation, LocalEditorialSeoOverride
from app.schemas.local_editorial import (
    LocalEditorialLocationCreate,
    LocalEditorialLocationResponse,
    LocalEditorialLocationSitemapEntry,
    LocalEditorialLocationUpdate,
    LocalEditorialSeoOverrideResponse,
    LocalEditorialSeoOverrideUpdate,
    LocalEditorialSeoSitemapEntry,
)


public_router = APIRouter()
backoffice_router = APIRouter()
SITEMAP_LOCATION_LIMIT = 500
PUBLIC_LOCATION_LIMIT = 500
SEO_SITEMAP_TARGET_LIMIT = 1000
SeoTargetType = Literal["master", "base_service"]


@public_router.get("/locations/sitemap", response_model=list[LocalEditorialLocationSitemapEntry])
async def list_local_location_sitemap_entries(
    session: AsyncSession = Depends(get_db_session),
) -> list[LocalEditorialLocationSitemapEntry]:
    result = await session.execute(
        select(LocalEditorialLocation)
        .where(
            LocalEditorialLocation.is_published.is_(True),
            LocalEditorialLocation.is_indexable.is_(True),
        )
        .order_by(LocalEditorialLocation.public_path)
        .limit(SITEMAP_LOCATION_LIMIT)
    )
    locations = result.scalars().all()
    return [
        LocalEditorialLocationSitemapEntry(
            url_path=location.public_path,
            lastmod=location.content_updated_at.isoformat(),
        )
        for location in locations
    ]


@public_router.get("/locations", response_model=list[LocalEditorialLocationResponse])
async def list_public_local_locations(
    session: AsyncSession = Depends(get_db_session),
) -> list[LocalEditorialLocationResponse]:
    result = await session.execute(
        select(LocalEditorialLocation)
        .where(LocalEditorialLocation.is_published.is_(True))
        .order_by(LocalEditorialLocation.city_uk, LocalEditorialLocation.name_uk)
        .limit(PUBLIC_LOCATION_LIMIT)
    )
    return [LocalEditorialLocationResponse.model_validate(location) for location in result.scalars().all()]


@public_router.get("/locations/{slug}", response_model=LocalEditorialLocationResponse)
async def get_public_local_location(
    slug: str,
    session: AsyncSession = Depends(get_db_session),
) -> LocalEditorialLocationResponse:
    result = await session.execute(
        select(LocalEditorialLocation).where(
            LocalEditorialLocation.slug == slug,
            LocalEditorialLocation.is_published.is_(True),
        )
    )
    location = result.scalar_one_or_none()
    if location is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Location not found")
    return LocalEditorialLocationResponse.model_validate(location)


@backoffice_router.get("/locations", response_model=list[LocalEditorialLocationResponse])
async def list_backoffice_local_locations(
    _: object = Depends(get_superuser),
    session: AsyncSession = Depends(get_db_session),
) -> list[LocalEditorialLocationResponse]:
    result = await session.execute(
        select(LocalEditorialLocation)
        .order_by(LocalEditorialLocation.updated_at.desc(), LocalEditorialLocation.id.desc())
        .limit(PUBLIC_LOCATION_LIMIT)
    )
    return [LocalEditorialLocationResponse.model_validate(location) for location in result.scalars().all()]


@backoffice_router.post(
    "/locations",
    response_model=LocalEditorialLocationResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_local_location(
    payload: LocalEditorialLocationCreate,
    _: object = Depends(get_superuser),
    session: AsyncSession = Depends(get_db_session),
) -> LocalEditorialLocationResponse:
    values = payload.model_dump(exclude={"slug"})
    location = LocalEditorialLocation(
        **values,
        slug=payload.slug,
        public_path=f"/locations/{payload.slug}",
    )
    session.add(location)
    try:
        await session.commit()
    except IntegrityError as error:
        await session.rollback()
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Location slug or URL is already in use") from error
    await session.refresh(location)
    return LocalEditorialLocationResponse.model_validate(location)


@backoffice_router.get("/locations/{location_id}", response_model=LocalEditorialLocationResponse)
async def get_backoffice_local_location(
    location_id: int,
    _: object = Depends(get_superuser),
    session: AsyncSession = Depends(get_db_session),
) -> LocalEditorialLocationResponse:
    location = await session.get(LocalEditorialLocation, location_id)
    if location is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Location not found")
    return LocalEditorialLocationResponse.model_validate(location)


@backoffice_router.patch("/locations/{location_id}", response_model=LocalEditorialLocationResponse)
async def update_local_location(
    location_id: int,
    payload: LocalEditorialLocationUpdate,
    _: object = Depends(get_superuser),
    session: AsyncSession = Depends(get_db_session),
) -> LocalEditorialLocationResponse:
    location = await session.get(LocalEditorialLocation, location_id)
    if location is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Location not found")

    values = payload.model_dump(exclude_unset=True)
    non_nullable_fields = {
        "name_uk", "name_en", "city_uk", "city_en", "address_uk", "address_en",
        "phone", "opening_hours", "map_url",
    }
    if any(field in values and values[field] is None for field in non_nullable_fields):
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Required location details cannot be empty")
    is_published = values.get("is_published", location.is_published)
    photo_url = values.get("photo_url", location.photo_url)
    if is_published and not photo_url:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Published location pages require a photo")

    for field, value in values.items():
        setattr(location, field, value)
    location.content_updated_at = datetime.now(timezone.utc)
    try:
        await session.commit()
    except IntegrityError as error:
        await session.rollback()
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Location update conflicts with an existing URL") from error
    await session.refresh(location)
    return LocalEditorialLocationResponse.model_validate(location)


@backoffice_router.delete("/locations/{location_id}", status_code=status.HTTP_204_NO_CONTENT)
async def unpublish_local_location(
    location_id: int,
    _: object = Depends(get_superuser),
    session: AsyncSession = Depends(get_db_session),
) -> Response:
    location = await session.get(LocalEditorialLocation, location_id)
    if location is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Location not found")
    location.is_published = False
    location.content_updated_at = datetime.now(timezone.utc)
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


async def _seo_target_owner(
    session: AsyncSession,
    target_type: SeoTargetType,
    target_id: int,
    *,
    require_active: bool,
) -> Master | BaseService | None:
    owner_model = Master if target_type == "master" else BaseService
    owner = await session.get(owner_model, target_id)
    if owner is None or (require_active and not owner.is_active):
        return None
    return owner


def _serialize_seo_override(override: LocalEditorialSeoOverride) -> LocalEditorialSeoOverrideResponse:
    try:
        return LocalEditorialSeoOverrideResponse.model_validate(override)
    except ValidationError as error:
        raise HTTPException(status_code=500, detail="Invalid stored SEO settings") from error


async def _seo_override_response(
    session: AsyncSession,
    target_type: SeoTargetType,
    target_id: int,
    *,
    public: bool,
) -> LocalEditorialSeoOverrideResponse:
    owner = await _seo_target_owner(session, target_type, target_id, require_active=public)
    if owner is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="SEO target not found")
    result = await session.execute(
        select(LocalEditorialSeoOverride).where(
            LocalEditorialSeoOverride.target_type == target_type,
            LocalEditorialSeoOverride.target_id == target_id,
        )
    )
    override = result.scalar_one_or_none()
    if override is not None:
        return _serialize_seo_override(override)

    updated_at = getattr(owner, "public_content_updated_at", None) or owner.updated_at
    return LocalEditorialSeoOverrideResponse(
        target_type=target_type,
        target_id=target_id,
        is_indexable=True,
        content_updated_at=updated_at,
    )


@public_router.get(
    "/seo/{target_type}/{target_id}",
    response_model=LocalEditorialSeoOverrideResponse,
)
async def get_public_seo_override(
    target_type: SeoTargetType,
    target_id: int,
    session: AsyncSession = Depends(get_db_session),
) -> LocalEditorialSeoOverrideResponse:
    return await _seo_override_response(session, target_type, target_id, public=True)


@backoffice_router.get(
    "/seo/{target_type}/{target_id}",
    response_model=LocalEditorialSeoOverrideResponse,
)
async def get_backoffice_seo_override(
    target_type: SeoTargetType,
    target_id: int,
    _: object = Depends(get_superuser),
    session: AsyncSession = Depends(get_db_session),
) -> LocalEditorialSeoOverrideResponse:
    return await _seo_override_response(session, target_type, target_id, public=False)


@backoffice_router.patch(
    "/seo/{target_type}/{target_id}",
    response_model=LocalEditorialSeoOverrideResponse,
)
async def update_seo_override(
    target_type: SeoTargetType,
    target_id: int,
    payload: LocalEditorialSeoOverrideUpdate,
    _: object = Depends(get_superuser),
    session: AsyncSession = Depends(get_db_session),
) -> LocalEditorialSeoOverrideResponse:
    owner = await _seo_target_owner(session, target_type, target_id, require_active=False)
    if owner is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="SEO target not found")
    values = payload.model_dump(exclude_unset=True)
    if values.get("is_indexable", True) is None:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Indexability must be true or false")

    result = await session.execute(
        select(LocalEditorialSeoOverride).where(
            LocalEditorialSeoOverride.target_type == target_type,
            LocalEditorialSeoOverride.target_id == target_id,
        )
    )
    override = result.scalar_one_or_none()
    if override is None:
        override = LocalEditorialSeoOverride(
            target_type=target_type,
            target_id=target_id,
            is_indexable=True,
        )
        session.add(override)

    for field, value in values.items():
        setattr(override, field, value)
    override.content_updated_at = datetime.now(timezone.utc)
    try:
        await session.commit()
    except IntegrityError as error:
        await session.rollback()
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="SEO override changed concurrently") from error
    await session.refresh(override)
    return _serialize_seo_override(override)


@public_router.get(
    "/seo/sitemap",
    response_model=list[LocalEditorialSeoSitemapEntry],
)
async def list_indexable_seo_targets(
    session: AsyncSession = Depends(get_db_session),
) -> list[LocalEditorialSeoSitemapEntry]:
    master_override = LocalEditorialSeoOverride
    master_rows = (
        await session.execute(
            select(
                Master.id,
                func.greatest(
                    master_override.content_updated_at,
                    func.coalesce(Master.public_content_updated_at, Master.updated_at),
                ).label("lastmod"),
            )
            .outerjoin(
                master_override,
                and_(
                    master_override.target_type == "master",
                    master_override.target_id == Master.id,
                ),
            )
            .where(
                Master.is_active.is_(True),
                or_(master_override.id.is_(None), master_override.is_indexable.is_(True)),
            )
            .order_by(Master.id)
            .limit(SEO_SITEMAP_TARGET_LIMIT)
        )
    ).all()
    service_rows = (
        await session.execute(
            select(
                BaseService.id,
                func.greatest(LocalEditorialSeoOverride.content_updated_at, BaseService.updated_at).label("lastmod"),
            )
            .outerjoin(
                LocalEditorialSeoOverride,
                and_(
                    LocalEditorialSeoOverride.target_type == "base_service",
                    LocalEditorialSeoOverride.target_id == BaseService.id,
                ),
            )
            .where(
                BaseService.is_active.is_(True),
                or_(LocalEditorialSeoOverride.id.is_(None), LocalEditorialSeoOverride.is_indexable.is_(True)),
            )
            .order_by(BaseService.id)
            .limit(SEO_SITEMAP_TARGET_LIMIT)
        )
    ).all()
    return [
        *(
            LocalEditorialSeoSitemapEntry(target_type="master", target_id=row.id, lastmod=row.lastmod)
            for row in master_rows
        ),
        *(
            LocalEditorialSeoSitemapEntry(target_type="base_service", target_id=row.id, lastmod=row.lastmod)
            for row in service_rows
        ),
    ]
