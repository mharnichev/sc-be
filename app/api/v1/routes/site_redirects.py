from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db_session
from app.dependencies.auth import get_backoffice_staff
from app.schemas.site_redirect import (
    RedirectSectionFilter,
    SiteRedirectCreate,
    SiteRedirectListResponse,
    SiteRedirectResolution,
    SiteRedirectResponse,
    SiteRedirectUpdate,
)
from app.services import site_redirects


public_router = APIRouter(prefix="/seo/redirects")
backoffice_router = APIRouter(prefix="/seo/redirects", dependencies=[Depends(get_backoffice_staff)])


@public_router.get("/resolve", response_model=SiteRedirectResolution)
async def resolve_redirect(
    response: Response,
    path: str = Query(min_length=1, max_length=2500),
    session: AsyncSession = Depends(get_db_session),
) -> SiteRedirectResolution:
    location = await site_redirects.resolve_site_redirect(session, path)
    if location is None:
        raise HTTPException(404, "Redirect not found", headers={"Cache-Control": "no-store"})
    response.headers["Cache-Control"] = "no-store"
    return SiteRedirectResolution(location=location)


@backoffice_router.get("", response_model=SiteRedirectListResponse)
async def list_redirects(
    search: str | None = Query(default=None, max_length=160),
    section: RedirectSectionFilter = Query(default=None),
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0, le=2_147_483_647),
    session: AsyncSession = Depends(get_db_session),
) -> SiteRedirectListResponse:
    return await site_redirects.list_site_redirects(
        session, search=search, section=section, limit=limit, offset=offset
    )


@backoffice_router.post("", response_model=SiteRedirectResponse, status_code=status.HTTP_201_CREATED)
async def create_redirect(
    payload: SiteRedirectCreate,
    session: AsyncSession = Depends(get_db_session),
) -> SiteRedirectResponse:
    return await site_redirects.create_site_redirect(session, payload)


@backoffice_router.put("/{redirect_id}", response_model=SiteRedirectResponse)
async def update_redirect(
    redirect_id: int,
    payload: SiteRedirectUpdate,
    session: AsyncSession = Depends(get_db_session),
) -> SiteRedirectResponse:
    return await site_redirects.update_site_redirect(session, redirect_id, payload)
