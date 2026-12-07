from __future__ import annotations

import re
import secrets
from dataclasses import dataclass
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
_RENEWAL_INTERVAL = timedelta(hours=1)


@dataclass(frozen=True)
class BrowserSessionRenewal:
    expires_at: datetime
    absolute_expires_at: datetime
    renew_after: datetime | None


def require_browser_origin(request: Request) -> None:
    origin = request.headers.get("origin")
    expected = f"{request.url.scheme}://{request.url.netloc}"
    if origin != expected or origin not in settings.cors_origins:
        raise HTTPException(
            status_code=403,
            detail="Invalid request origin",
            headers={"Cache-Control": "no-store, private"},
        )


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
        idle_lifespan = timedelta(days=settings.backoffice_browser_session_idle_ttl_days)
        absolute_lifespan = timedelta(days=settings.backoffice_browser_session_absolute_ttl_days)
        principal = {"admin_id": user.id, "principal_version": session_version(user)}
    else:
        idle_lifespan = timedelta(days=settings.customer_browser_session_idle_ttl_days)
        absolute_lifespan = timedelta(days=settings.customer_browser_session_absolute_ttl_days)
        principal = {"customer_id": user.id, "principal_version": session_version(user)}
    absolute_expires_at = now + absolute_lifespan
    await session.execute(delete(AccountSession).where(AccountSession.expires_at <= now))
    await remove_browser_session(session, request, cookie)
    token = secrets.token_urlsafe(32)
    session.add(AccountSession(
        token_hash=token_hash(token), kind=BROWSER_SESSION_KINDS[cookie],
        expires_at=min(now + idle_lifespan, absolute_expires_at),
        absolute_expires_at=absolute_expires_at,
        **principal,
    ))
    await session.commit()
    response.set_cookie(
        cookie, token, max_age=int(absolute_lifespan.total_seconds()), path="/", secure=True, httponly=True,
        samesite="lax",
    )
    no_store(response)


async def renew_browser_session(
    session: AsyncSession,
    request: Request,
    cookie: str,
    principal: AdminUser | Customer,
    *,
    recent_user_activity: bool,
) -> BrowserSessionRenewal:
    token = request.cookies.get(cookie)
    if token is None or not _COOKIE_TOKEN.fullmatch(token):
        await session.rollback()
        raise _browser_session_credentials_exception()

    expected_principal_version = session_version(principal)
    if isinstance(principal, AdminUser):
        locked_principal = await session.scalar(
            select(AdminUser)
            .where(AdminUser.id == principal.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        idle_lifespan = timedelta(days=settings.backoffice_browser_session_idle_ttl_days)
        session_kind = ADMIN_BROWSER
        admin_id = principal.id
        customer_id = None
    else:
        locked_principal = await session.scalar(
            select(Customer)
            .where(Customer.id == principal.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        idle_lifespan = timedelta(days=settings.customer_browser_session_idle_ttl_days)
        session_kind = CUSTOMER_BROWSER
        admin_id = None
        customer_id = principal.id

    if (
        locked_principal is None
        or not locked_principal.is_active
        or session_version(locked_principal) != expected_principal_version
    ):
        await session.rollback()
        raise _browser_session_credentials_exception()

    account_session = await session.scalar(
        select(AccountSession)
        .where(
            AccountSession.token_hash == token_hash(token),
            AccountSession.kind == session_kind,
            AccountSession.admin_id == admin_id,
            AccountSession.customer_id == customer_id,
            AccountSession.principal_version == expected_principal_version,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if account_session is None:
        await session.rollback()
        raise _browser_session_credentials_exception()

    now = datetime.now(UTC)
    if account_session.expires_at <= now or account_session.absolute_expires_at <= now:
        await session.rollback()
        raise _browser_session_credentials_exception()

    renewal_threshold = now + idle_lifespan - _RENEWAL_INTERVAL
    if (
        recent_user_activity
        and account_session.expires_at <= renewal_threshold
        and account_session.expires_at < account_session.absolute_expires_at
    ):
        account_session.expires_at = min(now + idle_lifespan, account_session.absolute_expires_at)

    await session.commit()
    if account_session.expires_at >= account_session.absolute_expires_at:
        renew_after = None
    else:
        next_renewal = account_session.expires_at - idle_lifespan + _RENEWAL_INTERVAL
        renew_after = max(next_renewal, now)
    return BrowserSessionRenewal(
        expires_at=account_session.expires_at,
        absolute_expires_at=account_session.absolute_expires_at,
        renew_after=renew_after,
    )


def _browser_session_credentials_exception() -> HTTPException:
    return HTTPException(
        status_code=401,
        detail="Could not validate credentials",
        headers={"WWW-Authenticate": "Bearer", "Cache-Control": "no-store, private"},
    )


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
