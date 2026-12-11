from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.database import get_db_session
from app.dependencies.auth import get_catalog_manager
from app.models.catalog_attribute import CatalogAttribute, CatalogAttributeValue
from app.schemas.catalog_attribute import (
    CatalogAttributeCreate,
    CatalogAttributeResponse,
    CatalogAttributeUpdate,
    CatalogAttributeValueCreate,
    CatalogAttributeValueResponse,
    CatalogAttributeValueUpdate,
)
from app.utils.catalog_attribute_normalization import (
    PUBLIC_RESERVED_FACET_SLUGS,
    SIZE_FILTER_GROUP_SLUGS,
    canonical_attribute_value,
    catalog_slug,
)


backoffice_router = APIRouter()


def _attribute_response(attribute: CatalogAttribute) -> CatalogAttributeResponse:
    return CatalogAttributeResponse(
        id=attribute.id,
        slug=attribute.slug,
        name=attribute.name,
        is_filterable=attribute.is_filterable,
        values=[
            CatalogAttributeValueResponse(
                id=value.id,
                attribute_id=value.attribute_id,
                slug=value.slug,
                name=value.name,
            )
            for value in sorted(attribute.values, key=lambda item: (item.name.casefold(), item.id))
        ],
    )


def _value_response(value: CatalogAttributeValue) -> CatalogAttributeValueResponse:
    return CatalogAttributeValueResponse(
        id=value.id,
        attribute_id=value.attribute_id,
        slug=value.slug,
        name=value.name,
    )


def _safe_slug(value: str) -> str:
    try:
        return catalog_slug(value)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


def _canonical_value(attribute_slug: str, name: str) -> tuple[str, str]:
    try:
        return canonical_attribute_value(attribute_slug, name)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


def _new_attribute_value(attribute_slug: str, payload: CatalogAttributeValueCreate) -> CatalogAttributeValue:
    canonical_slug, name = _canonical_value(attribute_slug, payload.name)
    if attribute_slug in SIZE_FILTER_GROUP_SLUGS:
        if payload.slug is not None and _safe_slug(payload.slug) != canonical_slug:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Measurement value slugs use normalized units")
        return CatalogAttributeValue(name=name, slug=canonical_slug)
    return CatalogAttributeValue(
        name=name,
        slug=_safe_slug(payload.slug if payload.slug is not None else payload.name),
    )


def _reject_reserved_attribute_slug(slug: str) -> None:
    if slug in PUBLIC_RESERVED_FACET_SLUGS:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This slug is reserved for catalog controls",
        )


async def _attribute_name_or_slug_exists(
    session: AsyncSession,
    *,
    name: str,
    slug: str,
    exclude_id: int | None = None,
) -> bool:
    statement = select(CatalogAttribute.id).where(
        or_(func.lower(CatalogAttribute.name) == name.lower(), func.lower(CatalogAttribute.slug) == slug.lower())
    )
    if exclude_id is not None:
        statement = statement.where(CatalogAttribute.id != exclude_id)
    return await session.scalar(statement.limit(1)) is not None


async def _value_name_or_slug_exists(
    session: AsyncSession,
    *,
    attribute_id: int,
    name: str,
    slug: str,
    exclude_id: int | None = None,
) -> bool:
    statement = select(CatalogAttributeValue.id).where(
        CatalogAttributeValue.attribute_id == attribute_id,
        or_(
            func.lower(CatalogAttributeValue.name) == name.lower(),
            func.lower(CatalogAttributeValue.slug) == slug.lower(),
        ),
    )
    if exclude_id is not None:
        statement = statement.where(CatalogAttributeValue.id != exclude_id)
    return await session.scalar(statement.limit(1)) is not None


async def _commit_or_conflict(session: AsyncSession, detail: str) -> None:
    try:
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=detail) from exc


async def _flush_or_conflict(session: AsyncSession, detail: str) -> None:
    try:
        await session.flush()
    except IntegrityError as exc:
        await session.rollback()
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=detail) from exc


async def _load_attribute(session: AsyncSession, attribute_id: int) -> CatalogAttribute:
    attribute = await session.scalar(
        select(CatalogAttribute)
        .options(selectinload(CatalogAttribute.values))
        .where(CatalogAttribute.id == attribute_id)
    )
    if attribute is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Catalog attribute not found")
    return attribute


@backoffice_router.get("", response_model=list[CatalogAttributeResponse])
async def list_catalog_attributes(
    _: object = Depends(get_catalog_manager),
    session: AsyncSession = Depends(get_db_session),
) -> list[CatalogAttributeResponse]:
    attributes = (
        await session.scalars(
            select(CatalogAttribute)
            .options(selectinload(CatalogAttribute.values))
            .order_by(func.lower(CatalogAttribute.name), CatalogAttribute.id)
        )
    ).all()
    return [_attribute_response(attribute) for attribute in attributes]


@backoffice_router.post("", response_model=CatalogAttributeResponse, status_code=status.HTTP_201_CREATED)
async def create_catalog_attribute(
    payload: CatalogAttributeCreate,
    _: object = Depends(get_catalog_manager),
    session: AsyncSession = Depends(get_db_session),
) -> CatalogAttributeResponse:
    slug = _safe_slug(payload.slug if payload.slug is not None else payload.name)
    _reject_reserved_attribute_slug(slug)
    if await _attribute_name_or_slug_exists(session, name=payload.name, slug=slug):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Catalog attribute name or slug already exists")

    attribute = CatalogAttribute(name=payload.name, slug=slug, is_filterable=payload.is_filterable)
    if payload.initial_value is not None:
        attribute.values.append(_new_attribute_value(slug, payload.initial_value))
    session.add(attribute)
    await _flush_or_conflict(session, "Catalog attribute name or slug already exists")
    attribute_id = attribute.id
    await _commit_or_conflict(session, "Catalog attribute name or slug already exists")
    return _attribute_response(await _load_attribute(session, attribute_id))


@backoffice_router.put("/{attribute_id}", response_model=CatalogAttributeResponse)
async def update_catalog_attribute(
    attribute_id: int,
    payload: CatalogAttributeUpdate,
    _: object = Depends(get_catalog_manager),
    session: AsyncSession = Depends(get_db_session),
) -> CatalogAttributeResponse:
    attribute = await _load_attribute(session, attribute_id)
    if payload.slug is not None and _safe_slug(payload.slug) != attribute.slug:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Catalog attribute slugs are stable after creation")
    if await _attribute_name_or_slug_exists(
        session,
        name=payload.name,
        slug=attribute.slug,
        exclude_id=attribute.id,
    ):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Catalog attribute name already exists")

    attribute.name = payload.name
    attribute.is_filterable = payload.is_filterable
    await _commit_or_conflict(session, "Catalog attribute name already exists")
    return _attribute_response(await _load_attribute(session, attribute_id))


@backoffice_router.post(
    "/{attribute_id}/values",
    response_model=CatalogAttributeValueResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_catalog_attribute_value(
    attribute_id: int,
    payload: CatalogAttributeValueCreate,
    _: object = Depends(get_catalog_manager),
    session: AsyncSession = Depends(get_db_session),
) -> CatalogAttributeValueResponse:
    attribute = await session.get(CatalogAttribute, attribute_id)
    if attribute is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Catalog attribute not found")
    value = _new_attribute_value(attribute.slug, payload)
    if await _value_name_or_slug_exists(session, attribute_id=attribute_id, name=value.name, slug=value.slug):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Catalog attribute value name or slug already exists")

    value.attribute_id = attribute_id
    session.add(value)
    await _commit_or_conflict(session, "Catalog attribute value name or slug already exists")
    await session.refresh(value)
    return _value_response(value)


@backoffice_router.put(
    "/{attribute_id}/values/{value_id}",
    response_model=CatalogAttributeValueResponse,
)
async def update_catalog_attribute_value(
    attribute_id: int,
    value_id: int,
    payload: CatalogAttributeValueUpdate,
    _: object = Depends(get_catalog_manager),
    session: AsyncSession = Depends(get_db_session),
) -> CatalogAttributeValueResponse:
    value = await session.get(CatalogAttributeValue, value_id)
    if value is None or value.attribute_id != attribute_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Catalog attribute value not found")
    attribute = await session.get(CatalogAttribute, attribute_id)
    if attribute is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Catalog attribute not found")
    canonical_slug, name = _canonical_value(attribute.slug, payload.name)
    if attribute.slug in SIZE_FILTER_GROUP_SLUGS and canonical_slug != value.slug:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Measurement value slugs are stable after creation")
    if payload.slug is not None and _safe_slug(payload.slug) != value.slug:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Catalog attribute value slugs are stable after creation")
    if await _value_name_or_slug_exists(
        session,
        attribute_id=attribute_id,
        name=name,
        slug=value.slug,
        exclude_id=value.id,
    ):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Catalog attribute value name already exists")

    value.name = name
    await _commit_or_conflict(session, "Catalog attribute value name already exists")
    await session.refresh(value)
    return _value_response(value)
