from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import delete, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db_session
from app.dependencies.auth import get_superuser
from app.models.admin_user import AdminUser
from app.models.attention import Attention, AttentionRead, Feedback, FeedbackMail
from app.services.attention import Kind, queue_contact
from app.utils.shop_input import message_input


def private(response: Response):
    response.headers['Cache-Control'] = 'private, no-store'


router = APIRouter(dependencies=[Depends(private)])
Admin = Annotated[AdminUser, Depends(get_superuser)]
Session = Annotated[AsyncSession, Depends(get_db_session)]
State = Literal['new', 'in_work', 'resolved']
Priority = Literal['normal', 'high', 'critical']


def unread_for(admin_id):
    return ~select(AttentionRead).where(AttentionRead.admin_id == admin_id,
                                        AttentionRead.event_id == Attention.id).exists()


@router.get('/unread')
async def count(actor: Admin, session: Session):
    return {'unread_count': await session.scalar(select(func.count()).select_from(Attention)
                                                 .where(unread_for(actor.id)))}


@router.get('/events')
async def events(actor: Admin, session: Session, kind: Kind | None = None, state: State | None = None,
                 priority: Priority | None = None, unread: bool | None = None,
                 before: int | None = Query(None, gt=0), limit: int = Query(30, ge=1, le=100)):
    unseen = AttentionRead.read_at.is_(None)
    query = select(Attention, AttentionRead.read_at).outerjoin(
        AttentionRead, (AttentionRead.event_id == Attention.id) & (AttentionRead.admin_id == actor.id))
    for column, value in [(Attention.kind, kind), (Attention.state, state),
                          (Attention.priority, priority), (unseen, unread)]:
        if value is not None:
            query = query.where(column == value)
    if before:
        query = query.where(Attention.id < before)
    rows = (await session.execute(query.order_by(Attention.id.desc()).limit(limit + 1))).all()
    items = [dict(id=e.id, kind=e.kind, priority=e.priority, created_at=e.created_at, entity_id=e.entity_id,
                  target={'feedback': 'feedback', 'master_verified': 'master'}.get(e.kind, 'order'),
                  state=e.state, assigned_to=e.assigned_to, read_at=stamp, unread=stamp is None) for e, stamp in rows[:limit]]
    return {'items': items, 'next_before': items[-1]['id'] if len(rows) > limit else None}


class Change(BaseModel):
    state: State | None = None
    unread: bool | None = None


@router.patch('/events/{event_id}')
async def change(event_id: int, payload: Change, actor: Admin, session: Session):
    event = await session.get(Attention, event_id, with_for_update=True)
    if not event:
        raise HTTPException(404)
    if payload.state:
        event.state = payload.state
        event.assigned_to = None if event.state == 'new' else actor.id
    if payload.unread is True:
        await session.execute(delete(AttentionRead).where(AttentionRead.event_id == event_id,
                                                         AttentionRead.admin_id == actor.id))
    elif payload.unread is False:
        await session.execute(insert(AttentionRead).values(admin_id=actor.id, event_id=event_id)
                              .on_conflict_do_nothing())
    await session.commit()
    return {'ok': True}


@router.get('/feedback/{feedback_id}')
async def detail(feedback_id: int, actor: Admin, session: Session):
    row = await session.get(Feedback, feedback_id)
    if not row:
        raise HTTPException(404)
    deliveries = await session.scalars(select(FeedbackMail).where(FeedbackMail.feedback_id == row.id))
    return dict(id=row.id, name=row.name, email=row.email, phone=row.phone, topic=row.topic, text=row.text,
                order_id=row.order_id, reply=row.reply,
                deliveries=[dict(purpose=d.purpose, status=d.status, attempts=d.attempts) for d in deliveries])


class Reply(BaseModel):
    text: str = Field(min_length=1, max_length=480)

    @field_validator('text')
    @classmethod
    def validate_text(cls, value):
        return message_input(value, 480, 1)


@router.post('/feedback/{feedback_id}/reply', status_code=202)
async def reply(feedback_id: int, payload: Reply, actor: Admin, session: Session):
    item = await session.get(Feedback, feedback_id, with_for_update=True)
    if not item:
        raise HTTPException(404)
    if item.reply is None:
        item.reply = payload.text
        await queue_contact(session, item, reply=True)
    elif item.reply != payload.text:
        raise HTTPException(409, 'Already answered')
    await session.commit()
    return {'ok': True}
