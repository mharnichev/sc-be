from datetime import UTC, datetime, timedelta
import hmac
import secrets
from typing import Annotated, Literal
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.routes.admin_users import _require_manager
from app.core.config import settings
from app.core.database import get_db_session
from app.core.rate_limit import SlidingWindowRateLimiter
from app.dependencies.auth import get_current_admin_browser_user
from app.services import admin_telegram as tg
from app.services.account_sessions import ADMIN_COOKIE
from app.services.browser_access_tokens import AdminPrincipal, decode_browser_access_token
from app.services.sales_access import current_admin_actor


def private(response: Response):
    response.headers.update({"Cache-Control": "private, no-store", "Referrer-Policy": "no-referrer"})


router = APIRouter(dependencies=[Depends(private)])
Actor = Annotated[AdminPrincipal, Depends(get_current_admin_browser_user)]
Session = Annotated[AsyncSession, Depends(get_db_session)]
limiter = SlidingWindowRateLimiter()


class State(BaseModel):
    available: bool
    eligible: bool
    connected: bool
    new_orders: bool
    pending: Literal["start", "confirm"] | None
    expires_at: datetime | None


class Link(BaseModel):
    connect_link: str
    expires_at: datetime


class Summary(BaseModel):
    admin_id: int
    connected: bool
    new_orders: bool


class Preference(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    new_orders: bool


class Confirmation(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    code: str = Field(pattern=r"^[0-9]{8}$")


def browser(request):
    claims = decode_browser_access_token(request.cookies[ADMIN_COOKIE])
    return tg.digest("browser", claims.session_generation)


async def require_scope(session, actor):
    await current_admin_actor(session, actor)
    if not await tg.eligible(session, actor.id):
        raise HTTPException(403, "Order operations required")
    if not tg.enabled():
        raise HTTPException(503, "Unavailable")


@router.get("/users")
async def users(actor: Actor, session: Session) -> list[Summary]:
    await _require_manager(session, actor)
    rows = await session.execute(text("""SELECT a.id AS admin_id, t.chat IS NOT NULL AS connected,
        coalesce(t.new_orders,false) AS new_orders FROM admin_users a
        LEFT JOIN admin_telegram t ON t.admin_id=a.id ORDER BY a.id"""))
    return [Summary(**row) for row in rows.mappings()]


@router.get("/me")
async def status(actor: Actor, session: Session) -> State:
    await current_admin_actor(session, actor)
    row = (await session.execute(text("SELECT * FROM admin_telegram WHERE admin_id=:uid"),
                                 {"uid": actor.id})).first()
    active = row and row.expires_at and row.expires_at > datetime.now(UTC)
    return State(available=tg.enabled(), eligible=await tg.eligible(session, actor.id),
        connected=bool(row and row.chat), new_orders=bool(row and row.new_orders),
        pending=("start" if row.nonce else "confirm") if active else None,
        expires_at=row.expires_at if active else None)


@router.post("/me/link")
async def link(request: Request, actor: Actor, session: Session) -> Link:
    await require_scope(session, actor)
    limiter.check(f"link:{actor.id}", limit=5)
    token = "a_" + secrets.token_urlsafe(24)
    expires = datetime.now(UTC) + timedelta(minutes=5)
    created = await session.scalar(text("""INSERT INTO admin_telegram(admin_id,generation,issued_version,nonce,browser,expires_at)
        VALUES(:uid,:generation,:version,:nonce,:browser,:expires) ON CONFLICT(admin_id) DO UPDATE SET
        generation=excluded.generation, issued_version=excluded.issued_version, nonce=excluded.nonce, browser=excluded.browser,
        expires_at=excluded.expires_at, candidate=NULL, challenge=NULL, failures=0
        WHERE admin_telegram.chat IS NULL RETURNING admin_id"""),
        dict(uid=actor.id, version=actor.session_version, generation=uuid4(),
             nonce=tg.digest("start", token), browser=browser(request), expires=expires))
    if not created:
        raise HTTPException(409, "Disconnect first")
    await session.commit()
    bot = settings.telegram_bot_username.removeprefix("@")
    return Link(connect_link=f"https://t.me/{bot}?start={token}", expires_at=expires)


@router.post("/me/confirm")
async def confirm(request: Request, actor: Actor, session: Session) -> State:
    await require_scope(session, actor)
    limiter.check(f"confirm:{actor.id}", limit=12)
    invalid = HTTPException(400, "Invalid or expired confirmation")
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw)+len(chunk) > 128:
            raise invalid
        raw.extend(chunk)
    try:
        code = Confirmation.model_validate_json(bytes(raw)).code
    except ValidationError:
        raise invalid from None
    params = {"uid": actor.id, "version": actor.session_version, "browser": browser(request)}
    row = (await session.execute(text("""SELECT challenge FROM admin_telegram WHERE admin_id=:uid
        AND issued_version=:version AND browser=:browser AND candidate IS NOT NULL AND expires_at>now() FOR UPDATE"""), params)).first()
    if not row:
        raise invalid
    if not hmac.compare_digest(row.challenge, tg.digest("challenge", code)):
        await session.execute(text("UPDATE admin_telegram SET failures=failures+1 WHERE admin_id=:uid"), params)
        await session.execute(text("DELETE FROM admin_telegram WHERE admin_id=:uid AND failures>=5"), params)
        await session.commit()
        raise invalid
    await session.execute(text("""UPDATE admin_telegram SET chat=candidate, candidate=NULL,
        challenge=NULL, browser=NULL, expires_at=NULL, failures=0 WHERE admin_id=:uid"""), params)
    result = await status(actor, session)
    await session.commit()
    return result


@router.patch("/me")
async def preferences(payload: Preference, actor: Actor, session: Session) -> State:
    if payload.new_orders:
        await require_scope(session, actor)
    else:
        await current_admin_actor(session, actor)
    changed = await session.scalar(text("""UPDATE admin_telegram SET
        generation=CASE WHEN new_orders<>:value THEN :version ELSE generation END,
        new_orders=:value WHERE admin_id=:uid AND chat IS NOT NULL RETURNING admin_id"""),
        dict(uid=actor.id, value=payload.new_orders, version=uuid4()))
    if not changed:
        raise HTTPException(409, "Connect first")
    result = await status(actor, session)
    await session.commit()
    return result


@router.delete("/me")
async def disconnect(actor: Actor, session: Session) -> State:
    await current_admin_actor(session, actor)
    await session.execute(text("DELETE FROM admin_telegram WHERE admin_id=:uid"), {"uid": actor.id})
    result = await status(actor, session)
    await session.commit()
    return result
