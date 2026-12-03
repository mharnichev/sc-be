"""Server-owned scope for the simple master POS workflow."""
from fastapi import HTTPException
from sqlalchemy import case, select

from app.models.admin_user import AdminUser
from app.models.booking import Master


async def restricted_master(session, actor):
    if actor.is_superuser:
        return False
    account_valid = select(AdminUser.id).where(
        AdminUser.id == actor.id,
        AdminUser.is_active.is_(True),
        AdminUser.session_version == (getattr(actor, "session_version", None) or 0),
    ).exists()
    linked = select(Master.id).where(Master.admin_user_id == actor.id).exists()
    # Resolve the account and its link in one snapshot. An unlink can commit
    # after authentication and must never make the stale actor ordinary staff.
    restricted = await session.scalar(select(case((account_valid, linked), else_=None)))
    if restricted is None:
        raise HTTPException(401, "Could not validate credentials", headers={"WWW-Authenticate": "Bearer"})
    return restricted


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
