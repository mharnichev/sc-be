"""Server-owned scope for the simple master POS workflow."""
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
)


async def current_admin_actor(session, actor):
    principal_id = actor.id
    principal_version = session_version(actor)
    principal_is_superuser = actor.is_superuser
    principal_permissions = {
        field: getattr(actor, field, False) for field in ADMIN_PERMISSION_FIELDS
    }
    current = await session.scalar(
        select(AdminUser)
        .where(AdminUser.id == principal_id)
        .with_for_update(read=True)
        .execution_options(populate_existing=True)
    )
    if (
        current is None
        or not current.is_active
        or session_version(current) != principal_version
        or current.is_superuser != principal_is_superuser
        or any(getattr(current, field, False) != value for field, value in principal_permissions.items())
    ):
        raise HTTPException(401, "Could not validate credentials", headers={"WWW-Authenticate": "Bearer"})
    return current


async def restricted_master(session, actor):
    current = await current_admin_actor(session, actor)
    if current.is_superuser:
        return False
    linked = await session.scalar(
        select(Master.id).where(Master.admin_user_id == current.id).limit(1)
    )
    return linked is not None


async def deny_master(session, actor):
    if await restricted_master(session, actor):
        raise HTTPException(403, "Masters may only use their own QR sales workflow")


async def own_sale(session, actor, order):
    restricted = await restricted_master(session, actor)
    if restricted:
        if not (actor.is_active and actor.can_record_sales and actor.can_accept_qr_payments):
            raise HTTPException(403, "Sales and QR payment permissions required")
        if (order.created_by_user_id != actor.id or order.channel != "backoffice_pos"):
            raise HTTPException(404, "Order not found")
    return restricted
