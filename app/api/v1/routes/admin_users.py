from __future__ import annotations

from datetime import UTC, datetime

from fastapi import APIRouter, Depends, HTTPException, Response
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db_session
from app.core.security import get_password_hash
from app.dependencies.auth import get_current_admin_browser_user
from app.models.account_session import AccountSession
from app.models.admin_user import AdminUser
from app.schemas.auth import AdminAccountCreate, AdminAccountPasswordReset, AdminUserResponse
from app.services.browser_access_tokens import AdminPrincipal
from app.services.sales_access import current_admin_actor

backoffice_router = APIRouter()

_DELEGABLE_PERMISSIONS = (
    "can_post_inventory",
    "can_accept_qr_payments",
    "can_record_sales",
    "can_manage_shipments",
    "can_fiscalize_returns",
    "can_fiscalize_sales",
    "can_manage_fiscal_settings",
)


@backoffice_router.get("", response_model=list[AdminUserResponse])
async def list_admin_accounts(
    actor: AdminPrincipal = Depends(get_current_admin_browser_user),
    session: AsyncSession = Depends(get_db_session),
) -> list[AdminUserResponse]:
    await _require_manager(session, actor)
    users = (await session.scalars(select(AdminUser).order_by(AdminUser.id))).all()
    return [AdminUserResponse.model_validate(user) for user in users]


@backoffice_router.post("", response_model=AdminUserResponse, status_code=201)
async def create_admin_account(
    payload: AdminAccountCreate,
    actor: AdminPrincipal = Depends(get_current_admin_browser_user),
    session: AsyncSession = Depends(get_db_session),
) -> AdminUserResponse:
    current = await _require_manager(session, actor)
    if not current.is_superuser and (payload.is_superuser or payload.can_manage_admin_users):
        raise HTTPException(403, "Only a superuser can grant administrator-management access")
    if not current.is_superuser and any(
        getattr(payload, permission) and not getattr(current, permission)
        for permission in _DELEGABLE_PERMISSIONS
    ):
        raise HTTPException(403, "An administrator cannot grant permissions they do not have")
    email = str(payload.email).strip()
    exists = await session.scalar(select(AdminUser.id).where(func.lower(AdminUser.email) == email.lower()))
    if exists is not None:
        raise HTTPException(409, "An administrator with this email already exists")
    user = AdminUser(
        email=email,
        hashed_password=get_password_hash(payload.password),
        is_active=True,
        is_superuser=payload.is_superuser,
        can_manage_admin_users=payload.can_manage_admin_users,
        can_post_inventory=payload.can_post_inventory,
        can_accept_qr_payments=payload.can_accept_qr_payments,
        can_record_sales=payload.can_record_sales,
        can_manage_shipments=payload.can_manage_shipments,
        can_fiscalize_returns=payload.can_fiscalize_returns,
        can_fiscalize_sales=payload.can_fiscalize_sales,
        can_manage_fiscal_settings=payload.can_manage_fiscal_settings,
    )
    session.add(user)
    await session.commit()
    await session.refresh(user)
    return AdminUserResponse.model_validate(user)


@backoffice_router.post("/{admin_id}/password-reset", status_code=204)
async def reset_admin_password(
    admin_id: int,
    payload: AdminAccountPasswordReset,
    actor: AdminPrincipal = Depends(get_current_admin_browser_user),
    session: AsyncSession = Depends(get_db_session),
) -> Response:
    current = await _require_manager(session, actor)
    target = await _get_managed_target(session, current, admin_id)
    target.hashed_password = get_password_hash(payload.password)
    await session.execute(delete(AccountSession).where(AccountSession.admin_id == target.id))
    await session.commit()
    return Response(status_code=204)


@backoffice_router.post("/{admin_id}/lock", response_model=AdminUserResponse)
async def lock_admin_account(
    admin_id: int,
    actor: AdminPrincipal = Depends(get_current_admin_browser_user),
    session: AsyncSession = Depends(get_db_session),
) -> AdminUserResponse:
    current = await _require_manager(session, actor)
    target = await _get_managed_target(session, current, admin_id)
    target.security_locked_at = datetime.now(UTC)
    await session.execute(delete(AccountSession).where(AccountSession.admin_id == target.id))
    await session.commit()
    await session.refresh(target)
    return AdminUserResponse.model_validate(target)


@backoffice_router.post("/{admin_id}/unlock", response_model=AdminUserResponse)
async def unlock_admin_account(
    admin_id: int,
    actor: AdminPrincipal = Depends(get_current_admin_browser_user),
    session: AsyncSession = Depends(get_db_session),
) -> AdminUserResponse:
    current = await _require_manager(session, actor)
    target = await _get_managed_target(session, current, admin_id)
    target.security_locked_at = None
    await session.commit()
    await session.refresh(target)
    return AdminUserResponse.model_validate(target)


@backoffice_router.post("/{admin_id}/totp-reset", response_model=AdminUserResponse)
async def reset_admin_totp(
    admin_id: int,
    actor: AdminPrincipal = Depends(get_current_admin_browser_user),
    session: AsyncSession = Depends(get_db_session),
) -> AdminUserResponse:
    current = await _require_manager(session, actor)
    target = await _get_managed_target(session, current, admin_id)
    was_totp_enabled = target.totp_enabled
    target.totp_secret_encrypted = None
    target.totp_pending_secret_encrypted = None
    target.totp_enabled_at = None
    target.totp_last_used_step = None
    if was_totp_enabled:
        target.totp_required = True
    await session.execute(delete(AccountSession).where(AccountSession.admin_id == target.id))
    await session.commit()
    await session.refresh(target)
    return AdminUserResponse.model_validate(target)


async def _require_manager(session: AsyncSession, actor: AdminPrincipal) -> AdminUser:
    current = await current_admin_actor(session, actor)
    if not (current.is_superuser or current.can_manage_admin_users):
        raise HTTPException(403, "Administrator-management permission required")
    return current


async def _get_managed_target(session: AsyncSession, actor: AdminUser, admin_id: int) -> AdminUser:
    if actor.id == admin_id:
        raise HTTPException(400, "Use another administrator to change your own account security")
    target = await session.scalar(select(AdminUser).where(AdminUser.id == admin_id).with_for_update())
    if target is None:
        raise HTTPException(404, "Administrator not found")
    if not actor.is_superuser and (target.is_superuser or target.can_manage_admin_users):
        raise HTTPException(403, "Only a superuser can manage this administrator")
    return target
