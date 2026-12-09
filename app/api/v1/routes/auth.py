from __future__ import annotations

from datetime import UTC, datetime, timedelta

from fastapi import APIRouter, Depends, HTTPException, Request, Response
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
    AdminSessionLoginResponse,
    AdminTotpCode,
    BrowserSessionRenewRequest,
    BrowserSessionRenewResponse,
    BackofficeBrowserLogin,
)
from app.services.account_sessions import (
    ADMIN_COOKIE,
    end_browser_session,
    no_store,
    require_browser_origin,
    renew_browser_session,
    start_browser_session,
)
from app.services.admin_mfa import (
    clear_mfa_challenge,
    decrypt_totp_secret,
    encrypt_totp_secret,
    new_totp_secret,
    require_mfa_challenge,
    set_mfa_challenge,
    totp_uri,
    verify_encrypted_totp_counter,
)
from app.services.auth import AuthService, login_failed
from app.services.shop_ingress_limits import admit_backoffice_account, admit_backoffice_totp

backoffice_router = APIRouter()
auth_service = AuthService()


@backoffice_router.post(
    "/session",
    response_model=AdminSessionLoginResponse,
    dependencies=[Depends(require_browser_origin)],
)
async def open_browser_session(
    payload: BackofficeBrowserLogin,
    request: Request,
    response: Response,
    session: AsyncSession = Depends(get_db_session),
) -> AdminSessionLoginResponse:
    no_store(response)
    email = payload.username.strip()
    if not email or len(email) > 255 or "\x00" in email:
        raise login_failed()
    await admit_backoffice_account(request, email.lower())
    user = await auth_service.authenticate(session, email=email, password=payload.password)
    verified_password_hash = user.hashed_password
    user = await session.scalar(
        select(AdminUser)
        .where(AdminUser.id == user.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if user is None or user.hashed_password != verified_password_hash or not user.is_active or user.is_locked:
        raise login_failed()
    mfa_verified = False
    if user.totp_enabled:
        if payload.totp_code is None:
            set_mfa_challenge(response, user)
            return AdminSessionLoginResponse(
                next_step="totp_code",
                challenge_expires_at=datetime.now(UTC) + timedelta(minutes=5),
            )
        await admit_backoffice_totp(user.email)
        matched_step = verify_encrypted_totp_counter(
            user.totp_secret_encrypted or "", payload.totp_code,
            last_used_step=user.totp_last_used_step,
        )
        if matched_step is None:
            raise login_failed()
        user.totp_last_used_step = matched_step
        mfa_verified = True
    elif user.totp_required:
        set_mfa_challenge(response, user)
        return AdminSessionLoginResponse(
            next_step="totp_setup",
            challenge_expires_at=datetime.now(UTC) + timedelta(minutes=5),
        )
    elif payload.totp_code is not None:
        raise login_failed()
    renewal = await start_browser_session(
        session, request, response, cookie=ADMIN_COOKIE, user=user, mfa_verified=mfa_verified,
    )
    clear_mfa_challenge(response)
    return AdminSessionLoginResponse(
        next_step="authenticated",
        server_time=renewal.server_time,
        session_generation=renewal.session_generation,
        access_expires_at=renewal.access_expires_at,
        idle_expires_at=renewal.idle_expires_at,
        absolute_expires_at=renewal.absolute_expires_at,
    )


@backoffice_router.post("/session/verify-totp", response_model=AdminSessionLoginResponse, dependencies=[Depends(require_browser_origin)])
async def verify_admin_login_totp(
    payload: AdminTotpCode,
    request: Request,
    response: Response,
    session: AsyncSession = Depends(get_db_session),
) -> AdminSessionLoginResponse:
    no_store(response)
    user = await require_mfa_challenge(request, session)
    await admit_backoffice_account(request, user.email.lower())
    await admit_backoffice_totp(user.email)
    matched_step = verify_encrypted_totp_counter(
        user.totp_secret_encrypted or "", payload.code,
        last_used_step=user.totp_last_used_step,
    )
    if not user.totp_enabled or matched_step is None:
        raise login_failed()
    user.totp_last_used_step = matched_step
    clear_mfa_challenge(response)
    renewal = await start_browser_session(
        session, request, response, cookie=ADMIN_COOKIE, user=user, mfa_verified=True,
    )
    return AdminSessionLoginResponse(
        next_step="authenticated",
        server_time=renewal.server_time,
        session_generation=renewal.session_generation,
        access_expires_at=renewal.access_expires_at,
        idle_expires_at=renewal.idle_expires_at,
        absolute_expires_at=renewal.absolute_expires_at,
    )


@backoffice_router.post("/session/totp/setup", dependencies=[Depends(require_browser_origin)])
async def begin_admin_totp_setup(
    request: Request,
    response: Response,
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, str]:
    no_store(response)
    user = await require_mfa_challenge(request, session)
    if user.totp_enabled:
        raise HTTPException(
            status_code=409,
            detail="Authenticator is already enabled",
            headers={"Cache-Control": "no-store, private"},
        )
    if user.totp_pending_secret_encrypted is None:
        secret = new_totp_secret()
        user.totp_pending_secret_encrypted = encrypt_totp_secret(secret)
        await session.commit()
    else:
        secret = decrypt_totp_secret(user.totp_pending_secret_encrypted)
    return {"secret": secret, "otpauth_uri": totp_uri(secret, user.email)}


@backoffice_router.post("/session/totp/setup/confirm", response_model=AdminSessionLoginResponse, dependencies=[Depends(require_browser_origin)])
async def confirm_admin_totp_setup(
    payload: AdminTotpCode,
    request: Request,
    response: Response,
    session: AsyncSession = Depends(get_db_session),
) -> AdminSessionLoginResponse:
    no_store(response)
    user = await require_mfa_challenge(request, session)
    await admit_backoffice_account(request, user.email.lower())
    await admit_backoffice_totp(user.email)
    encrypted_secret = user.totp_pending_secret_encrypted
    if encrypted_secret is None:
        raise HTTPException(
            status_code=409,
            detail="Start authenticator setup first",
            headers={"Cache-Control": "no-store, private"},
        )
    matched_step = verify_encrypted_totp_counter(
        encrypted_secret, payload.code,
        last_used_step=user.totp_last_used_step,
    )
    if matched_step is None:
        raise login_failed()
    user.totp_secret_encrypted = encrypted_secret
    user.totp_pending_secret_encrypted = None
    user.totp_enabled_at = datetime.now(UTC)
    user.totp_last_used_step = matched_step
    await session.flush()
    await session.refresh(user)
    clear_mfa_challenge(response)
    renewal = await start_browser_session(
        session, request, response, cookie=ADMIN_COOKIE, user=user, mfa_verified=True,
    )
    return AdminSessionLoginResponse(
        next_step="authenticated",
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
    result.can_manage_admin_users = current_user.is_superuser or current_user.can_manage_admin_users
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
