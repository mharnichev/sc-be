from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.routes.attention import private
from app.api.v1.routes.bookings import booking_owner_filter
from app.core.database import get_db_session
from app.dependencies.auth import get_current_master
from app.models.booking import Booking, Master
from app.models.master_notice import MasterNotice

router = APIRouter(dependencies=[Depends(private)])
Actor = Annotated[Master, Depends(get_current_master)]
Session = Annotated[AsyncSession, Depends(get_db_session)]


def inbox(actor):
    if not actor.is_active or not actor.admin_user_id:
        raise HTTPException(403)
    return select(MasterNotice).join(Booking, MasterNotice.booking_id == Booking.id).where(
        MasterNotice.recipient_id == actor.admin_user_id, booking_owner_filter(actor))


@router.get("/unread")
async def count(actor: Actor, session: Session):
    rows = inbox(actor).where(MasterNotice.read_at.is_(None)).subquery()
    return {"unread_count": await session.scalar(select(func.count()).select_from(rows))}


@router.get("/events")
async def events(actor: Actor, session: Session, unread: bool | None = None,
                 before: int | None = None, limit: int = Query(30, ge=1, le=100)):
    query = inbox(actor)
    if unread is not None:
        query = query.where(MasterNotice.read_at.is_(None) if unread else MasterNotice.read_at.is_not(None))
    if before is not None:
        query = query.where(MasterNotice.id < before)
    rows = (await session.scalars(query.order_by(MasterNotice.id.desc()).limit(limit + 1))).all()
    return {"items": [dict(id=row.id, kind=row.kind, target="booking", entity_id=row.booking_id,
                            created_at=row.created_at, unread=row.read_at is None, read_at=row.read_at) for row in rows[:limit]],
            "next_before": rows[limit - 1].id if len(rows) > limit else None}


class ReadFlag(BaseModel):
    model_config = ConfigDict(extra="forbid")
    unread: bool


@router.patch("/events/{event_id}")
async def change(event_id: int, payload: ReadFlag, actor: Actor, session: Session):
    event = await session.scalar(inbox(actor).where(MasterNotice.id == event_id).with_for_update())
    if not event:
        raise HTTPException(404)
    if payload.unread:
        event.read_at = None
    elif event.read_at is None:
        event.read_at = func.now()
    await session.commit()
    return {"ok": True}
