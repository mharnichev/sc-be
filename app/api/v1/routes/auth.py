from __future__ import annotations

import re
from urllib.parse import parse_qsl

from fastapi import APIRouter, Depends, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db_session
from app.dependencies.auth import get_current_admin_user
from app.models.admin_user import AdminUser
from app.models.booking import Master
from app.schemas.auth import AdminUserResponse, BackofficeTokenResponse, RefreshTokenRequest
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
    session: AsyncSession = Depends(get_db_session),
) -> BackofficeTokenResponse:
    if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/x-www-form-urlencoded":
        raise login_failed()
    try:
        body = (await request.body()).decode("ascii")
        if re.search(r"%(?![0-9a-fA-F]{2})", body):
            raise ValueError("Invalid form encoding")
        form = parse_qsl(body, keep_blank_values=True,
                         strict_parsing=True, errors="strict", max_num_fields=16)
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
    tokens = auth_service.issue_token_pair(user)
    return BackofficeTokenResponse(access_token=tokens.access_token, refresh_token=tokens.refresh_token)


@backoffice_router.post("/refresh", response_model=BackofficeTokenResponse)
async def refresh(
    payload: RefreshTokenRequest,
    session: AsyncSession = Depends(get_db_session),
) -> BackofficeTokenResponse:
    tokens = await auth_service.refresh_token_pair(session, payload.refresh_token)
    return BackofficeTokenResponse(access_token=tokens.access_token, refresh_token=tokens.refresh_token)


@backoffice_router.get("/me", response_model=AdminUserResponse)
async def me(
    current_user: AdminUser = Depends(get_current_admin_user),
    session: AsyncSession = Depends(get_db_session),
) -> AdminUserResponse:
    response = AdminUserResponse.model_validate(current_user)
    response.can_fiscalize_returns = current_user.is_superuser or current_user.can_fiscalize_returns
    response.can_fiscalize_sales = current_user.is_superuser or current_user.can_fiscalize_sales
    response.can_manage_fiscal_settings = current_user.is_superuser or current_user.can_manage_fiscal_settings
    response.can_manage_shipments = current_user.is_superuser or current_user.can_manage_shipments
    response.can_accept_qr_payments = current_user.is_superuser or getattr(current_user, "can_accept_qr_payments", False)
    response.can_record_sales = current_user.is_superuser or current_user.can_record_sales
    response.can_post_inventory = current_user.is_superuser or current_user.can_post_inventory
    if current_user.is_superuser:
        return response.model_copy(update={"role": "admin"})
    master = (
        await session.execute(select(Master).where(Master.admin_user_id == current_user.id))
    ).scalar_one_or_none()
    if master:
        return response.model_copy(update={"role": "barber", "master_id": master.id})
    return response
