from __future__ import annotations

import re
from urllib.parse import parse_qsl

from fastapi import APIRouter, Depends, Request, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db_session
from app.dependencies.auth import (
    get_admin_browser_session,
    get_current_admin_user_for_bootstrap,
)
from app.models.account_session import AccountSession
from app.models.admin_user import AdminUser
from app.models.booking import Master
from app.schemas.auth import (
    AdminUserResponse,
    BrowserSessionRenewRequest,
    BrowserSessionRenewResponse,
    BackofficeBrowserLogin,
    BackofficeTokenResponse,
    RefreshTokenRequest,
)
from app.services.account_sessions import (
    ADMIN_COOKIE,
    end_browser_session,
    no_store,
    require_browser_origin,
    renew_browser_session,
    start_browser_session,
)
from app.services.auth import AuthService, login_failed
from app.services.shop_ingress_limits import admit_backoffice_account

backoffice_router = APIRouter()
auth_service = AuthService()


@backoffice_router.post("/login", response_model=BackofficeTokenResponse, openapi_extra={
    "requestBody": {"required": True, "content": {"application/x-www-form-urlencoded": {"schema": {
        "type": "object", "required": ["username", "password"],
        "properties": {"username": {"type": "string"}, "password": {"type": "string", "format": "password"}},
    }}}},
})
async def login(
    request: Request,
    response: Response,
    session: AsyncSession = Depends(get_db_session),
) -> BackofficeTokenResponse:
    if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/x-www-form-urlencoded":
        raise login_failed()
    try:
        body = (await request.body()).decode("ascii")
        if re.search(r"%(?![0-9a-fA-F]{2})", body):
            raise ValueError("Invalid form encoding")
        form = parse_qsl(body, keep_blank_values=True, strict_parsing=True, errors="strict", max_num_fields=16)
    except ValueError:
        raise login_failed() from None
    names = [value for key, value in form if key == "username"]
    passwords = [value for key, value in form if key == "password"]
    grant_type = [value for key, value in form if key == "grant_type"]
    if len(names) != 1 or len(passwords) != 1 or grant_type not in ([], ["password"]):
        raise login_failed()
    email = names[0].strip()
    if not email or len(email) > 255 or "\x00" in email:
        raise login_failed()
    await admit_backoffice_account(request, email.lower())
    user = await auth_service.authenticate(session, email=email, password=passwords[0])
    tokens = await auth_service.open_api_session(session, user)
    no_store(response)
    return BackofficeTokenResponse(access_token=tokens.access_token, refresh_token=tokens.refresh_token)


@backoffice_router.post("/refresh", response_model=BackofficeTokenResponse)
async def refresh(
    payload: RefreshTokenRequest,
    response: Response,
    session: AsyncSession = Depends(get_db_session),
) -> BackofficeTokenResponse:
    tokens = await auth_service.refresh_token_pair(session, payload.refresh_token)
    no_store(response)
    return BackofficeTokenResponse(access_token=tokens.access_token, refresh_token=tokens.refresh_token)


@backoffice_router.post(
    "/session",
    response_model=BrowserSessionRenewResponse,
    dependencies=[Depends(require_browser_origin)],
)
async def open_browser_session(
    payload: BackofficeBrowserLogin,
    request: Request,
    response: Response,
    session: AsyncSession = Depends(get_db_session),
) -> BrowserSessionRenewResponse:
    email = payload.username.strip()
    if not email or len(email) > 255 or "\x00" in email:
        raise login_failed()
    await admit_backoffice_account(request, email.lower())
    user = await auth_service.authenticate(session, email=email, password=payload.password)
    renewal = await start_browser_session(session, request, response, cookie=ADMIN_COOKIE, user=user)
    return BrowserSessionRenewResponse(
        server_time=renewal.server_time,
        session_generation=renewal.session_generation,
        access_expires_at=renewal.access_expires_at,
        idle_expires_at=renewal.idle_expires_at,
        absolute_expires_at=renewal.absolute_expires_at,
    )


@backoffice_router.delete("/session", status_code=204, dependencies=[Depends(require_browser_origin)])
async def close_browser_session(
    request: Request,
    response: Response,
    session: AsyncSession = Depends(get_db_session),
    _browser: AccountSession | None = Depends(get_admin_browser_session),
) -> None:
    await end_browser_session(session, request, response, ADMIN_COOKIE, _browser)


@backoffice_router.post(
    "/session/renew",
    response_model=BrowserSessionRenewResponse,
    dependencies=[Depends(require_browser_origin)],
)
async def renew_admin_browser_session(
    payload: BrowserSessionRenewRequest,
    request: Request,
    response: Response,
    session: AsyncSession = Depends(get_db_session),
) -> BrowserSessionRenewResponse:
    renewal = await renew_browser_session(
        session,
        request,
        response,
        ADMIN_COOKIE,
        recent_user_activity=payload.recent_user_activity,
    )
    return BrowserSessionRenewResponse(
        server_time=renewal.server_time,
        session_generation=renewal.session_generation,
        access_expires_at=renewal.access_expires_at,
        idle_expires_at=renewal.idle_expires_at,
        absolute_expires_at=renewal.absolute_expires_at,
    )


@backoffice_router.get("/me", response_model=AdminUserResponse)
async def me(
    request: Request,
    response: Response,
    current_user: AdminUser = Depends(get_current_admin_user_for_bootstrap),
    session: AsyncSession = Depends(get_db_session),
) -> AdminUserResponse:
    no_store(response)
    session_generation = getattr(request.state, "admin_session_generation", None)
    if session_generation is not None:
        response.headers["X-Session-Generation"] = session_generation
    result = AdminUserResponse.model_validate(current_user)
    result.can_fiscalize_returns = current_user.is_superuser or current_user.can_fiscalize_returns
    result.can_fiscalize_sales = current_user.is_superuser or current_user.can_fiscalize_sales
    result.can_manage_fiscal_settings = current_user.is_superuser or current_user.can_manage_fiscal_settings
    result.can_manage_shipments = current_user.is_superuser or current_user.can_manage_shipments
    result.can_accept_qr_payments = current_user.is_superuser or getattr(current_user, "can_accept_qr_payments", False)
    result.can_record_sales = current_user.is_superuser or current_user.can_record_sales
    result.can_post_inventory = current_user.is_superuser or current_user.can_post_inventory
    if current_user.is_superuser:
        return result.model_copy(update={"role": "admin"})
    master = (
        await session.execute(select(Master).where(Master.admin_user_id == current_user.id))
    ).scalar_one_or_none()
    if master:
        return result.model_copy(update={"role": "barber", "master_id": master.id})
    return result
