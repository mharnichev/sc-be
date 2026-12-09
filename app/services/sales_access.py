"""Server-owned scope for the simple master POS workflow."""
from dataclasses import dataclass

from fastapi import HTTPException
from sqlalchemy import select

from app.models.admin_user import AdminUser
from app.models.booking import Master
from app.utils.customer_sessions import session_version

ADMIN_PERMISSION_FIELDS = (
    "can_post_inventory",
    "can_accept_qr_payments",
    "can_record_sales",
    "can_manage_shipments",
    "can_fiscalize_returns",
    "can_fiscalize_sales",
    "can_manage_fiscal_settings",
    "can_manage_admin_users",
)


@dataclass(frozen=True)
class AdminActorSnapshot:
    id: int
    session_version: int
    is_active: bool
    is_locked: bool
    totp_required: bool
    is_superuser: bool
    can_manage_admin_users: bool
    can_post_inventory: bool
    can_accept_qr_payments: bool
    can_record_sales: bool
    can_manage_shipments: bool
    can_fiscalize_returns: bool
    can_fiscalize_sales: bool
    can_manage_fiscal_settings: bool


def _totp_policy_required(actor, master_id: int | None) -> bool:
    required = actor.totp_required
    if isinstance(actor, AdminUser):
        required = required or actor.totp_reenrollment_required
    return bool(required and (master_id is None or actor.is_superuser))


def snapshot_admin_actor(actor):
    """Copy the authenticated actor's authorization state before transaction boundaries."""
    master_id = getattr(actor, "master_id", None)
    return AdminActorSnapshot(
        id=actor.id,
        session_version=actor.session_version,
        is_active=actor.is_active,
        is_locked=actor.is_locked,
        totp_required=_totp_policy_required(actor, master_id),
        is_superuser=actor.is_superuser,
        can_manage_admin_users=actor.can_manage_admin_users,
        can_post_inventory=actor.can_post_inventory,
        can_accept_qr_payments=actor.can_accept_qr_payments,
        can_record_sales=actor.can_record_sales,
        can_manage_shipments=actor.can_manage_shipments,
        can_fiscalize_returns=actor.can_fiscalize_returns,
        can_fiscalize_sales=actor.can_fiscalize_sales,
        can_manage_fiscal_settings=actor.can_manage_fiscal_settings,
    )


async def current_admin_actor(session, actor, *, lock=True):
    principal_id = actor.id
    principal_version = actor.session_version
    principal_is_active = actor.is_active
    principal_is_locked = actor.is_locked
    principal_master_id = getattr(actor, "master_id", None)
    if principal_master_id is None and not hasattr(actor, "master_id"):
        principal_master_id = await session.scalar(select(Master.id).where(Master.admin_user_id == principal_id))
    principal_totp_required = _totp_policy_required(actor, principal_master_id)
    principal_is_superuser = actor.is_superuser
    principal_permissions = {
        field: getattr(actor, field) for field in ADMIN_PERMISSION_FIELDS
    }
    statement = (
        select(AdminUser)
        .where(AdminUser.id == principal_id)
        .execution_options(populate_existing=True)
    )
    if lock:
        statement = statement.with_for_update(read=True)
    current = await session.scalar(statement)
    current_master_id = await session.scalar(select(Master.id).where(Master.admin_user_id == principal_id))
    if (
        current is None
        or not current.is_active
        or current.is_locked
        or current.is_active != principal_is_active
        or current.is_locked != principal_is_locked
        or _totp_policy_required(current, current_master_id) != principal_totp_required
        or session_version(current) != principal_version
        or current.is_superuser != principal_is_superuser
        or any(getattr(current, field, False) != value for field, value in principal_permissions.items())
    ):
        raise HTTPException(401, "Could not validate credentials", headers={"WWW-Authenticate": "Bearer"})
    return current


async def load_active_poller_operator(session, operator_id):
    """Snapshot current permissions for trusted polling of a persisted work item only."""
    current = await session.scalar(
        select(AdminUser)
        .where(AdminUser.id == operator_id)
        .execution_options(populate_existing=True)
    )
    if current is None or not current.is_active:
        raise HTTPException(401, "Could not validate credentials", headers={"WWW-Authenticate": "Bearer"})
    return snapshot_admin_actor(current)


async def restricted_master(session, actor, *, lock=True):
    current = await current_admin_actor(session, actor, lock=lock)
    if current.is_superuser:
        return False
    linked = await session.scalar(
        select(Master.id).where(Master.admin_user_id == current.id).limit(1)
    )
    return linked is not None


async def deny_master(session, actor, *, lock=True):
    if await restricted_master(session, actor, lock=lock):
        raise HTTPException(403, "Masters may only use their own QR sales workflow")


async def own_sale(session, actor, order):
    restricted = await restricted_master(session, actor)
    if restricted:
        if not (actor.is_active and actor.can_record_sales and actor.can_accept_qr_payments):
            raise HTTPException(403, "Sales and QR payment permissions required")
        if (order.created_by_user_id != actor.id or order.channel != "backoffice_pos"):
            raise HTTPException(404, "Order not found")
    return restricted
