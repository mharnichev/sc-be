from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db_session
from app.dependencies.auth import get_catalog_manager
from app.schemas.shop_redirect import (
    ShopRedirectCreate,
    ShopRedirectListResponse,
    ShopRedirectResolution,
    ShopRedirectResponse,
    ShopRedirectUpdate,
)
from app.services import shop_redirects


public_router = APIRouter(prefix="/seo/redirects")
backoffice_router = APIRouter(prefix="/shop-redirects", dependencies=[Depends(get_catalog_manager)])


@public_router.get("/resolve", response_model=ShopRedirectResolution)
async def resolve_redirect(
    response: Response,
    path: str = Query(min_length=1, max_length=2500),
    session: AsyncSession = Depends(get_db_session),
) -> ShopRedirectResolution:
    location = await shop_redirects.resolve_shop_redirect(session, path)
    if location is None:
        raise HTTPException(404, "Redirect not found", headers={"Cache-Control": "no-store"})
    response.headers["Cache-Control"] = "no-store"
    return ShopRedirectResolution(location=location)


@backoffice_router.get("", response_model=ShopRedirectListResponse)
async def list_redirects(
    search: str | None = Query(default=None, max_length=160),
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0, le=2_147_483_647),
    session: AsyncSession = Depends(get_db_session),
) -> ShopRedirectListResponse:
    return await shop_redirects.list_shop_redirects(session, search=search, limit=limit, offset=offset)


@backoffice_router.post("", response_model=ShopRedirectResponse, status_code=status.HTTP_201_CREATED)
async def create_redirect(
    payload: ShopRedirectCreate,
    session: AsyncSession = Depends(get_db_session),
) -> ShopRedirectResponse:
    return await shop_redirects.create_shop_redirect(session, payload)


@backoffice_router.put("/{redirect_id}", response_model=ShopRedirectResponse)
async def update_redirect(
    redirect_id: int,
    payload: ShopRedirectUpdate,
    session: AsyncSession = Depends(get_db_session),
) -> ShopRedirectResponse:
    return await shop_redirects.update_shop_redirect(session, redirect_id, payload)
