from __future__ import annotations

import re
import secrets
from datetime import UTC, datetime, timedelta
from typing import Final

from fastapi import HTTPException, Request, Response
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.account_session import AccountSession
from app.models.admin_user import AdminUser
from app.models.customer import Customer
from app.utils.customer_sessions import session_version, token_hash

ADMIN_COOKIE: Final = "__Host-sc-backoffice"
CUSTOMER_COOKIE: Final = "__Host-sc-shop"
ADMIN_BROWSER: Final = "admin_browser"
CUSTOMER_BROWSER: Final = "customer_browser"
ADMIN_REFRESH: Final = "admin_refresh"
BROWSER_SESSION_KINDS = {ADMIN_COOKIE: ADMIN_BROWSER, CUSTOMER_COOKIE: CUSTOMER_BROWSER}
_COOKIE_TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")
_SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}


def require_browser_origin(request: Request) -> None:
    origin = request.headers.get("origin")
    expected = f"{request.url.scheme}://{request.url.netloc}"
    if origin != expected or origin not in settings.cors_origins:
        raise HTTPException(status_code=403, detail="Invalid request origin")


def no_store(response: Response) -> None:
    response.headers["Cache-Control"] = "no-store, private"


def clear_browser_cookie(response: Response, cookie: str) -> None:
    response.delete_cookie(cookie, path="/", secure=True, httponly=True, samesite="lax")
    no_store(response)


async def start_browser_session(
    session: AsyncSession, request: Request, response: Response, *, cookie: str, user: AdminUser | Customer,
) -> None:
    now = datetime.now(UTC)
    if isinstance(user, AdminUser):
        lifespan = timedelta(days=settings.backoffice_refresh_token_expire_days)
        principal = {"admin_id": user.id, "principal_version": session_version(user)}
    else:
        lifespan = timedelta(days=settings.customer_access_token_expire_days)
        principal = {"customer_id": user.id, "principal_version": session_version(user)}
    await session.execute(delete(AccountSession).where(AccountSession.expires_at <= now))
    await remove_browser_session(session, request, cookie)
    token = secrets.token_urlsafe(32)
    session.add(AccountSession(
        token_hash=token_hash(token), kind=BROWSER_SESSION_KINDS[cookie],
        expires_at=now + lifespan, **principal,
    ))
    await session.commit()
    response.set_cookie(
        cookie, token, max_age=int(lifespan.total_seconds()), path="/", secure=True, httponly=True, samesite="lax",
    )
    no_store(response)


async def read_browser_session(session: AsyncSession, request: Request, cookie: str) -> AccountSession | None:
    token = request.cookies.get(cookie)
    if token is None:
        return None
    if request.method not in _SAFE_METHODS:
        require_browser_origin(request)
    if not _COOKIE_TOKEN.fullmatch(token):
        return None
    return await session.scalar(select(AccountSession).where(
        AccountSession.token_hash == token_hash(token),
        AccountSession.kind == BROWSER_SESSION_KINDS[cookie],
        AccountSession.expires_at > datetime.now(UTC),
    ))


async def remove_browser_session(session: AsyncSession, request: Request, cookie: str) -> None:
    token = request.cookies.get(cookie)
    if token and _COOKIE_TOKEN.fullmatch(token):
        await session.execute(delete(AccountSession).where(
            AccountSession.token_hash == token_hash(token), AccountSession.kind == BROWSER_SESSION_KINDS[cookie],
        ))


async def end_browser_session(
    session: AsyncSession,
    request: Request,
    response: Response,
    cookie: str,
    browser_session: AccountSession | None,
) -> None:
    no_store(response)
    token = request.cookies.get(cookie)
    kind = BROWSER_SESSION_KINDS[cookie]
    if (
        browser_session is None
        or token is None
        or not _COOKIE_TOKEN.fullmatch(token)
        or browser_session.kind != kind
        or browser_session.token_hash != token_hash(token)
    ):
        return

    deleted_token = await session.scalar(
        delete(AccountSession).where(
            AccountSession.token_hash == browser_session.token_hash,
            AccountSession.kind == kind,
            AccountSession.expires_at > datetime.now(UTC),
        ).returning(AccountSession.token_hash)
    )
    if deleted_token is None:
        await session.rollback()
        return
    await session.commit()
    clear_browser_cookie(response, cookie)
