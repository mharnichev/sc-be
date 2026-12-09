from __future__ import annotations

from datetime import UTC, datetime, timedelta

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db_session
from app.dependencies.auth import (
    get_current_admin_browser_user,
    get_admin_browser_session,
    get_current_admin_user_for_bootstrap,
)
from app.models.account_session import AccountSession
from app.models.admin_user import AdminUser
from app.models.booking import Master
from app.models.admin_mfa_reset_code import AdminMfaResetCode
from app.schemas.auth import (
    AdminUserResponse,
    AdminSessionLoginResponse,
    AdminTotpCode,
    AdminMfaEmailCode,
    AdminTotpResetResponse,
    BrowserSessionRenewRequest,
    BrowserSessionRenewResponse,
    BackofficeBrowserLogin,
)
from app.services.account_sessions import (
    ADMIN_COOKIE,
    clear_browser_cookies,
    end_browser_session,
    no_store,
    require_browser_origin,
    renew_browser_session,
    start_browser_session,
)
from app.services.browser_access_tokens import AdminPrincipal
from app.services.admin_mfa import (
    clear_admin_recovery_codes,
    clear_admin_reset_code,
    clear_mfa_challenge,
    consume_admin_recovery_code,
    decrypt_totp_secret,
    email_reset_code_digest,
    encrypt_totp_secret,
    new_email_reset_code,
    new_totp_secret,
    replace_admin_recovery_codes,
    require_mfa_challenge,
    set_mfa_challenge,
    store_admin_reset_code,
    totp_uri,
    verify_email_reset_code,
    verify_encrypted_totp_counter,
)
from app.services.auth import AuthService, login_failed
from app.services.email_notifications import email_notification_service
from app.services.shop_ingress_limits import (
    admit_backoffice_account,
    admit_backoffice_mfa_reset_email,
    admit_backoffice_totp,
)

backoffice_router = APIRouter()
auth_service = AuthService()


async def _send_admin_totp_reset_email(request: Request, session: AsyncSession, user: AdminUser) -> dict[str, str]:
    await admit_backoffice_mfa_reset_email(request, user.email)
    if not user.totp_enabled:
        raise login_failed()
    code = new_email_reset_code()
    code_digest = email_reset_code_digest(user.id, code)
    await store_admin_reset_code(
        session, admin_id=user.id, code_digest=code_digest,
        expires_at=datetime.now(UTC) + timedelta(minutes=10),
    )
    await session.commit()
    try:
        await email_notification_service.send_admin_mfa_reset_code(user.email, code)
    except Exception:
        await session.execute(delete(AdminMfaResetCode).where(
            AdminMfaResetCode.admin_id == user.id,
            AdminMfaResetCode.code_digest == code_digest,
        ))
        await session.commit()
        raise HTTPException(503, "Email recovery is unavailable", headers={"Cache-Control": "no-store, private"}) from None
    return {"message": "If email delivery is available, a recovery code has been sent."}


async def _consume_admin_totp_reset_email(
    request: Request,
    session: AsyncSession,
    user: AdminUser,
    code: str,
) -> int | None:
    await admit_backoffice_account(request, user.email.lower())
    await admit_backoffice_totp(user.email)
    reset = await session.scalar(
        select(AdminMfaResetCode).where(AdminMfaResetCode.admin_id == user.id).with_for_update()
    )
    now = datetime.now(UTC)
    if reset is None or reset.expires_at <= now or reset.attempts >= 5:
        raise login_failed()
    if not verify_email_reset_code(user.id, code, reset.code_digest):
        reset.attempts += 1
        await session.commit()
        raise login_failed()
    await session.delete(reset)
    return await session.scalar(select(Master.id).where(Master.admin_user_id == user.id))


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
    master_id = await session.scalar(select(Master.id).where(Master.admin_user_id == user.id))
    is_admin_role = master_id is None or user.is_superuser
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
        if matched_step is not None:
            user.totp_last_used_step = matched_step
        elif not is_admin_role or not await consume_admin_recovery_code(session, user.id, payload.totp_code):
            raise login_failed()
        mfa_verified = True
    elif (user.totp_required or user.totp_reenrollment_required) and is_admin_role:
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
    recovery_used = False
    if user.totp_enabled and matched_step is None:
        master_id = await session.scalar(select(Master.id).where(Master.admin_user_id == user.id))
        recovery_used = (master_id is None or user.is_superuser) and await consume_admin_recovery_code(
            session, user.id, payload.code,
        )
    if not user.totp_enabled or (matched_step is None and not recovery_used):
        raise login_failed()
    if matched_step is not None:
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
    user.totp_reenrollment_required = False
    user.session_version += 1
    master_id = await session.scalar(select(Master.id).where(Master.admin_user_id == user.id))
    recovery_codes = await replace_admin_recovery_codes(session, user.id) if master_id is None or user.is_superuser else None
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
        recovery_codes=recovery_codes,
    )


@backoffice_router.post("/session/totp/reset-email", dependencies=[Depends(require_browser_origin)])
async def send_admin_totp_reset_email(
    request: Request,
    response: Response,
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, str]:
    no_store(response)
    user = await require_mfa_challenge(request, session)
    return await _send_admin_totp_reset_email(request, session, user)


@backoffice_router.post("/totp/reset-email", dependencies=[Depends(require_browser_origin)])
async def send_own_admin_totp_reset_email(
    request: Request,
    response: Response,
    actor: AdminPrincipal = Depends(get_current_admin_browser_user),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, str]:
    no_store(response)
    user = await session.scalar(select(AdminUser).where(AdminUser.id == actor.id).with_for_update())
    if user is None or user.is_locked or not user.is_active:
        raise login_failed()
    return await _send_admin_totp_reset_email(request, session, user)


@backoffice_router.post("/session/totp/reset-email/confirm", response_model=AdminSessionLoginResponse, dependencies=[Depends(require_browser_origin)])
async def confirm_admin_totp_reset_email(
    payload: AdminMfaEmailCode,
    request: Request,
    response: Response,
    session: AsyncSession = Depends(get_db_session),
) -> AdminSessionLoginResponse:
    no_store(response)
    user = await require_mfa_challenge(request, session)
    master_id = await _consume_admin_totp_reset_email(request, session, user, payload.code)
    was_enabled = user.totp_enabled
    is_admin_role = master_id is None or user.is_superuser
    user.totp_secret_encrypted = None
    user.totp_pending_secret_encrypted = None
    user.totp_enabled_at = None
    user.totp_last_used_step = None
    if is_admin_role and was_enabled:
        user.totp_reenrollment_required = True
    elif not is_admin_role:
        user.totp_required = False
        user.totp_reenrollment_required = False
    user.session_version += 1
    await clear_admin_recovery_codes(session, user.id)
    await session.flush()
    await session.refresh(user)
    await session.execute(delete(AccountSession).where(AccountSession.admin_id == user.id))
    if (user.totp_required or user.totp_reenrollment_required) and is_admin_role:
        await session.commit()
        set_mfa_challenge(response, user)
        return AdminSessionLoginResponse(
            next_step="totp_setup", challenge_expires_at=datetime.now(UTC) + timedelta(minutes=5),
        )
    renewal = await start_browser_session(
        session, request, response, cookie=ADMIN_COOKIE, user=user, mfa_verified=False,
    )
    clear_mfa_challenge(response)
    return AdminSessionLoginResponse(
        next_step="authenticated", server_time=renewal.server_time,
        session_generation=renewal.session_generation, access_expires_at=renewal.access_expires_at,
        idle_expires_at=renewal.idle_expires_at, absolute_expires_at=renewal.absolute_expires_at,
    )


@backoffice_router.post("/totp/reset-email/confirm", response_model=AdminTotpResetResponse, dependencies=[Depends(require_browser_origin)])
async def confirm_own_admin_totp_reset_email(
    payload: AdminMfaEmailCode,
    request: Request,
    response: Response,
    actor: AdminPrincipal = Depends(get_current_admin_browser_user),
    session: AsyncSession = Depends(get_db_session),
) -> AdminTotpResetResponse:
    no_store(response)
    user = await session.scalar(select(AdminUser).where(AdminUser.id == actor.id).with_for_update())
    if user is None or user.is_locked or not user.is_active:
        raise login_failed()
    master_id = await _consume_admin_totp_reset_email(request, session, user, payload.code)
    is_admin_role = master_id is None or user.is_superuser
    user.totp_secret_encrypted = None
    user.totp_pending_secret_encrypted = None
    user.totp_enabled_at = None
    user.totp_last_used_step = None
    user.totp_reenrollment_required = is_admin_role
    setup_secret = new_totp_secret() if is_admin_role else None
    if not is_admin_role:
        user.totp_required = False
        user.totp_reenrollment_required = False
    if setup_secret is not None:
        user.totp_pending_secret_encrypted = encrypt_totp_secret(setup_secret)
    user.session_version += 1
    await clear_admin_recovery_codes(session, user.id)
    await session.flush()
    await session.refresh(user)
    await session.execute(delete(AccountSession).where(AccountSession.admin_id == user.id))
    if is_admin_role:
        await session.commit()
        set_mfa_challenge(response, user)
        clear_browser_cookies(response, ADMIN_COOKIE)
        return AdminTotpResetResponse(next_step="totp_setup", requires_setup=True)

    renewal = await start_browser_session(
        session, request, response, cookie=ADMIN_COOKIE, user=user, mfa_verified=False,
    )
    clear_mfa_challenge(response)
    return AdminTotpResetResponse(
        next_step="authenticated", server_time=renewal.server_time,
        session_generation=renewal.session_generation, access_expires_at=renewal.access_expires_at,
        idle_expires_at=renewal.idle_expires_at, absolute_expires_at=renewal.absolute_expires_at,
        requires_setup=False,
    )


@backoffice_router.post("/totp/setup", dependencies=[Depends(require_browser_origin)])
async def begin_own_admin_totp_setup(
    response: Response,
    actor: AdminPrincipal = Depends(get_current_admin_browser_user),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, str]:
    no_store(response)
    user = await session.scalar(select(AdminUser).where(AdminUser.id == actor.id).with_for_update())
    if user is None or user.is_locked or not user.is_active:
        raise login_failed()
    if user.totp_enabled:
        raise HTTPException(409, "Authenticator is already enabled", headers={"Cache-Control": "no-store, private"})
    if user.totp_pending_secret_encrypted is None:
        secret = new_totp_secret()
        user.totp_pending_secret_encrypted = encrypt_totp_secret(secret)
        await session.commit()
    else:
        secret = decrypt_totp_secret(user.totp_pending_secret_encrypted)
    return {"secret": secret, "otpauth_uri": totp_uri(secret, user.email)}


@backoffice_router.post("/totp/setup/confirm", response_model=AdminSessionLoginResponse, dependencies=[Depends(require_browser_origin)])
async def confirm_own_admin_totp_setup(
    payload: AdminTotpCode,
    request: Request,
    response: Response,
    actor: AdminPrincipal = Depends(get_current_admin_browser_user),
    session: AsyncSession = Depends(get_db_session),
) -> AdminSessionLoginResponse:
    no_store(response)
    user = await session.scalar(select(AdminUser).where(AdminUser.id == actor.id).with_for_update())
    if user is None or user.is_locked or not user.is_active or user.totp_enabled:
        raise login_failed()
    await admit_backoffice_totp(user.email)
    encrypted_secret = user.totp_pending_secret_encrypted
    matched_step = verify_encrypted_totp_counter(encrypted_secret or "", payload.code, last_used_step=user.totp_last_used_step)
    if encrypted_secret is None or matched_step is None:
        raise login_failed()
    user.totp_secret_encrypted = encrypted_secret
    user.totp_pending_secret_encrypted = None
    user.totp_enabled_at = datetime.now(UTC)
    user.totp_last_used_step = matched_step
    user.totp_reenrollment_required = False
    user.session_version += 1
    master_id = await session.scalar(select(Master.id).where(Master.admin_user_id == user.id))
    recovery_codes = await replace_admin_recovery_codes(session, user.id) if master_id is None or user.is_superuser else None
    await session.flush()
    await session.refresh(user)
    await session.execute(delete(AccountSession).where(AccountSession.admin_id == user.id))
    renewal = await start_browser_session(session, request, response, cookie=ADMIN_COOKIE, user=user, mfa_verified=True)
    return AdminSessionLoginResponse(
        next_step="authenticated", server_time=renewal.server_time, session_generation=renewal.session_generation,
        access_expires_at=renewal.access_expires_at, idle_expires_at=renewal.idle_expires_at,
        absolute_expires_at=renewal.absolute_expires_at, recovery_codes=recovery_codes,
    )


@backoffice_router.post("/totp/disable", response_model=AdminSessionLoginResponse, dependencies=[Depends(require_browser_origin)])
async def disable_own_admin_totp(
    payload: AdminTotpCode,
    request: Request,
    response: Response,
    actor: AdminPrincipal = Depends(get_current_admin_browser_user),
    session: AsyncSession = Depends(get_db_session),
) -> AdminSessionLoginResponse:
    no_store(response)
    user = await session.scalar(select(AdminUser).where(AdminUser.id == actor.id).with_for_update())
    if user is None or user.is_locked or not user.is_active or not user.totp_enabled:
        raise login_failed()
    master_id = await session.scalar(select(Master.id).where(Master.admin_user_id == user.id))
    is_admin_role = master_id is None or user.is_superuser
    if (user.totp_required or user.totp_reenrollment_required) and is_admin_role:
        raise HTTPException(409, "An administrator requires two-factor authentication", headers={"Cache-Control": "no-store, private"})
    await admit_backoffice_totp(user.email)
    matched_step = verify_encrypted_totp_counter(user.totp_secret_encrypted or "", payload.code, last_used_step=user.totp_last_used_step)
    if matched_step is None:
        raise login_failed()
    user.totp_secret_encrypted = None
    user.totp_pending_secret_encrypted = None
    user.totp_enabled_at = None
    user.totp_last_used_step = None
    if not is_admin_role:
        user.totp_required = False
        user.totp_reenrollment_required = False
    user.session_version += 1
    await clear_admin_recovery_codes(session, user.id)
    await clear_admin_reset_code(session, user.id)
    await session.flush()
    await session.refresh(user)
    await session.execute(delete(AccountSession).where(AccountSession.admin_id == user.id))
    renewal = await start_browser_session(session, request, response, cookie=ADMIN_COOKIE, user=user, mfa_verified=False)
    return AdminSessionLoginResponse(
        next_step="authenticated", server_time=renewal.server_time, session_generation=renewal.session_generation,
        access_expires_at=renewal.access_expires_at, idle_expires_at=renewal.idle_expires_at,
        absolute_expires_at=renewal.absolute_expires_at,
    )


@backoffice_router.post("/totp/recovery-codes", response_model=AdminSessionLoginResponse, dependencies=[Depends(require_browser_origin)])
async def regenerate_own_admin_recovery_codes(
    payload: AdminTotpCode,
    request: Request,
    response: Response,
    actor: AdminPrincipal = Depends(get_current_admin_browser_user),
    session: AsyncSession = Depends(get_db_session),
) -> AdminSessionLoginResponse:
    no_store(response)
    user = await session.scalar(select(AdminUser).where(AdminUser.id == actor.id).with_for_update())
    if user is None or user.is_locked or not user.is_active or not user.totp_enabled:
        raise login_failed()
    master_id = await session.scalar(select(Master.id).where(Master.admin_user_id == user.id))
    if master_id is not None and not user.is_superuser:
        raise login_failed()
    await admit_backoffice_totp(user.email)
    matched_step = verify_encrypted_totp_counter(user.totp_secret_encrypted or "", payload.code, last_used_step=user.totp_last_used_step)
    if matched_step is None:
        raise login_failed()
    user.totp_last_used_step = matched_step
    codes = await replace_admin_recovery_codes(session, user.id)
    user.session_version += 1
    await session.flush()
    await session.refresh(user)
    await session.execute(delete(AccountSession).where(AccountSession.admin_id == user.id))
    renewal = await start_browser_session(session, request, response, cookie=ADMIN_COOKIE, user=user, mfa_verified=True)
    return AdminSessionLoginResponse(
        next_step="authenticated", server_time=renewal.server_time, session_generation=renewal.session_generation,
        access_expires_at=renewal.access_expires_at, idle_expires_at=renewal.idle_expires_at,
        absolute_expires_at=renewal.absolute_expires_at, recovery_codes=codes,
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
        return result.model_copy(update={
            "role": "barber", "master_id": master.id,
            "totp_required": False, "totp_reenrollment_required": False,
        })
    return result
