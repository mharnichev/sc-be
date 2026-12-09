from __future__ import annotations

import base64
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
import hashlib
import hmac
import re
import secrets
from typing import Final
from uuid import uuid4

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from fastapi import HTTPException, Request, Response
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.account_session import AccountSession
from app.models.admin_user import AdminUser
from app.models.booking import Master
from app.models.customer import Customer
from app.services.browser_access_tokens import (
    issue_admin_access_token,
    issue_customer_access_token,
)
from app.utils.customer_sessions import session_version, token_hash

ADMIN_COOKIE: Final = "__Host-sc-backoffice"
CUSTOMER_COOKIE: Final = "__Host-sc-shop"
ADMIN_REFRESH_COOKIE: Final = "__Host-sc-backoffice-refresh"
CUSTOMER_REFRESH_COOKIE: Final = "__Host-sc-shop-refresh"
ADMIN_BROWSER: Final = "admin_browser"
CUSTOMER_BROWSER: Final = "customer_browser"
ADMIN_REFRESH: Final = "admin_refresh"
BROWSER_SESSION_KINDS = {ADMIN_COOKIE: ADMIN_BROWSER, CUSTOMER_COOKIE: CUSTOMER_BROWSER}
REFRESH_COOKIES = {ADMIN_COOKIE: ADMIN_REFRESH_COOKIE, CUSTOMER_COOKIE: CUSTOMER_REFRESH_COOKIE}
EXPECTED_PRINCIPAL_HEADER: Final = "X-Expected-Principal"
REFRESH_REQUEST_ID_HEADER: Final = "X-Refresh-Id"
_SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}
_REFRESH_TOKEN = re.compile(r"(?P<family>[a-f0-9]{32})\.(?P<secret>[A-Za-z0-9_-]{43})\.(?P<mac>[a-f0-9]{64})")
_REFRESH_REQUEST_ID = re.compile(r"[A-Za-z0-9_-]{16,64}")
_ACCESS_LIFETIMES = {ADMIN_COOKIE: timedelta(minutes=5), CUSTOMER_COOKIE: timedelta(minutes=15)}
_ACCESS_REFRESH_SKEW = timedelta(seconds=30)
_REFRESH_RETRY_GRACE = timedelta(seconds=60)
_REFRESH_AEAD_CONTEXT = b"soulcuts-browser-refresh-aesgcm-v1\0"
_REFRESH_MAC_CONTEXT = b"soulcuts-browser-refresh-mac-v1\0"
_SESSION_GENERATION_CONTEXT = b"soulcuts-browser-session-generation-v1\0"


@dataclass(frozen=True)
class BrowserSessionRenewal:
    server_time: datetime
    session_generation: str
    access_expires_at: datetime
    idle_expires_at: datetime
    absolute_expires_at: datetime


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


def clear_browser_cookies(response: Response, cookie: str) -> None:
    no_store(response)
    response.delete_cookie(cookie, path="/", secure=True, httponly=True, samesite="lax")
    response.delete_cookie(REFRESH_COOKIES[cookie], path="/", secure=True, httponly=True, samesite="lax")


def reissue_customer_access_after_auth_change(
    request: Request,
    response: Response,
    customer: Customer,
    browser_session: AccountSession | None,
) -> None:
    if browser_session is None:
        return
    claims = _read_access_claims(request.cookies.get(CUSTOMER_COOKIE))
    if (
        claims is None
        or claims.scope != "browser_customer"
        or claims.principal.id != customer.id
        or browser_session.customer_id != customer.id
    ):
        # The customer mutation has already committed. Keep that success
        # response intact and discard only the now-unusable browser session.
        clear_browser_cookies(response, CUSTOMER_COOKIE)
        return
    now = datetime.now(UTC).replace(microsecond=0)
    access_expires_at = min(
        now + _ACCESS_LIFETIMES[CUSTOMER_COOKIE],
        browser_session.expires_at,
        browser_session.absolute_expires_at,
    )
    if access_expires_at <= now:
        clear_browser_cookies(response, CUSTOMER_COOKIE)
        return
    token = issue_customer_access_token(
        customer,
        session_generation=_session_generation(browser_session.family_id),
        expires_at=access_expires_at,
        idle_expires_at=browser_session.expires_at,
        absolute_expires_at=browser_session.absolute_expires_at,
    )
    no_store(response)
    response.set_cookie(
        CUSTOMER_COOKIE,
        token,
        max_age=max(0, int((access_expires_at - now).total_seconds())),
        expires=access_expires_at,
        path="/",
        secure=True,
        httponly=True,
        samesite="lax",
    )


async def start_browser_session(
    session: AsyncSession,
    request: Request,
    response: Response,
    *,
    cookie: str,
    user: AdminUser | Customer,
    mfa_verified: bool = False,
) -> BrowserSessionRenewal:
    require_browser_origin(request)
    now = datetime.now(UTC).replace(microsecond=0)
    session_kind = BROWSER_SESSION_KINDS[cookie]
    if isinstance(user, AdminUser):
        master_id = await session.scalar(select(Master.id).where(Master.admin_user_id == user.id))
        if (
            not user.is_active
            or user.is_locked
            or (user.totp_enabled and not mfa_verified)
            or ((user.totp_required or user.totp_reenrollment_required) and (master_id is None or user.is_superuser) and not mfa_verified)
        ):
            raise _browser_session_credentials_exception()
        idle_lifespan = timedelta(days=settings.backoffice_browser_session_idle_ttl_days)
        absolute_lifespan = timedelta(days=settings.backoffice_browser_session_absolute_ttl_days)
        principal = {"admin_id": user.id, "principal_version": session_version(user)}
    else:
        idle_lifespan = timedelta(days=settings.customer_browser_session_idle_ttl_days)
        absolute_lifespan = timedelta(days=settings.customer_browser_session_absolute_ttl_days)
        principal = {"customer_id": user.id, "principal_version": session_version(user)}
        master_id = None

    absolute_expires_at = now + absolute_lifespan
    idle_expires_at = min(now + idle_lifespan, absolute_expires_at)
    await session.execute(delete(AccountSession).where(AccountSession.expires_at <= now))
    await remove_browser_session(session, request, cookie)
    family_id = uuid4().hex
    refresh_token = _new_refresh_token(family_id)
    account_session = AccountSession(
        token_hash=token_hash(refresh_token),
        kind=session_kind,
        expires_at=idle_expires_at,
        absolute_expires_at=absolute_expires_at,
        mfa_verified=mfa_verified,
        family_id=family_id,
        refresh_ciphertext=_encrypt_refresh_token(family_id, refresh_token),
        **principal,
    )
    session.add(account_session)
    access_expires_at = min(now + _ACCESS_LIFETIMES[cookie], idle_expires_at, absolute_expires_at)
    access_token = _issue_access_token(
        user,
        cookie=cookie,
        master_id=master_id,
        session_generation=_session_generation(family_id),
        access_expires_at=access_expires_at,
        idle_expires_at=idle_expires_at,
        absolute_expires_at=absolute_expires_at,
        mfa_verified=mfa_verified,
    )
    await session.commit()
    _set_browser_cookies(
        response,
        cookie=cookie,
        access_token=access_token,
        refresh_token=refresh_token,
        access_expires_at=access_expires_at,
        idle_expires_at=idle_expires_at,
    )
    return BrowserSessionRenewal(
        server_time=datetime.now(UTC).replace(microsecond=0),
        session_generation=_session_generation(family_id),
        access_expires_at=access_expires_at,
        idle_expires_at=idle_expires_at,
        absolute_expires_at=absolute_expires_at,
    )


async def renew_browser_session(
    session: AsyncSession,
    request: Request,
    response: Response,
    cookie: str,
    *,
    recent_user_activity: bool,
) -> BrowserSessionRenewal:
    require_browser_origin(request)
    no_store(response)
    now = datetime.now(UTC).replace(microsecond=0)
    access_claims = _read_access_claims(request.cookies.get(cookie))
    if access_claims is not None:
        principal_id = _principal_id(access_claims.scope, access_claims.principal.id)
        _require_expected_principal(request, principal_id)
        if access_claims.expires_at > now + _ACCESS_REFRESH_SKEW:
            return BrowserSessionRenewal(
                server_time=now,
                session_generation=access_claims.session_generation,
                access_expires_at=access_claims.expires_at,
                idle_expires_at=access_claims.idle_expires_at,
                absolute_expires_at=access_claims.absolute_expires_at,
            )

    request_id = request.headers.get(REFRESH_REQUEST_ID_HEADER)
    if request_id is None or not _REFRESH_REQUEST_ID.fullmatch(request_id):
        raise HTTPException(
            status_code=400,
            detail={"code": "refresh_request_id_required"},
            headers={"Cache-Control": "no-store, private"},
        )
    refresh_cookie = REFRESH_COOKIES[cookie]
    refresh_token = request.cookies.get(refresh_cookie)
    parsed_refresh = _parse_refresh_token(refresh_token)
    if parsed_refresh is None:
        await session.rollback()
        raise _browser_session_credentials_exception()
    family_id = parsed_refresh[0]
    incoming_hash = token_hash(refresh_token)
    session_kind = BROWSER_SESSION_KINDS[cookie]
    initial = await session.scalar(select(AccountSession).where(
        AccountSession.family_id == family_id,
        AccountSession.kind == session_kind,
    ))
    if initial is None:
        await session.rollback()
        raise _browser_session_credentials_exception()

    principal_id = _row_principal_id(initial)
    _require_expected_principal(request, principal_id)
    if access_claims is not None and _principal_id(access_claims.scope, access_claims.principal.id) != principal_id:
        await session.rollback()
        raise _principal_context_exception()

    locked_principal = await _lock_browser_principal(session, initial)
    account_session = await session.scalar(
        select(AccountSession)
        .where(
            AccountSession.family_id == family_id,
            AccountSession.kind == session_kind,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if account_session is None:
        await session.rollback()
        raise _browser_session_credentials_exception()

    now = datetime.now(UTC).replace(microsecond=0)
    master_id = None
    requires_totp = False
    if isinstance(locked_principal, AdminUser):
        master_id = await session.scalar(select(Master.id).where(Master.admin_user_id == locked_principal.id))
        requires_totp = locked_principal.totp_enabled or (
            (locked_principal.totp_required or locked_principal.totp_reenrollment_required)
            and (master_id is None or locked_principal.is_superuser)
        )
    if (
        locked_principal is None
        or not locked_principal.is_active
        or (isinstance(locked_principal, AdminUser) and locked_principal.is_locked)
        or session_version(locked_principal) != account_session.principal_version
        or (requires_totp and not account_session.mfa_verified)
        or account_session.expires_at <= now
        or account_session.absolute_expires_at <= now
    ):
        await session.rollback()
        raise _browser_session_credentials_exception()

    is_current = hmac.compare_digest(account_session.token_hash, incoming_hash)
    request_matches = account_session.refresh_request_id == request_id
    previous_within_grace = (
        account_session.previous_token_hash is not None
        and hmac.compare_digest(account_session.previous_token_hash, incoming_hash)
        and request_matches
        and account_session.rotated_at is not None
        and now - account_session.rotated_at <= _REFRESH_RETRY_GRACE
    )

    if not is_current and not previous_within_grace:
        await session.delete(account_session)
        await session.commit()
        raise _refresh_reuse_exception()

    if is_current and not request_matches:
        account_session.previous_token_hash = account_session.token_hash
        refresh_token = _new_refresh_token(family_id)
        account_session.token_hash = token_hash(refresh_token)
        account_session.refresh_request_id = request_id
        account_session.rotated_at = now
        account_session.refresh_ciphertext = _encrypt_refresh_token(family_id, refresh_token)
        if recent_user_activity:
            idle_lifespan = timedelta(
                days=(
                    settings.backoffice_browser_session_idle_ttl_days
                    if cookie == ADMIN_COOKIE
                    else settings.customer_browser_session_idle_ttl_days
                )
            )
            account_session.expires_at = min(now + idle_lifespan, account_session.absolute_expires_at)
    else:
        try:
            refresh_token = _decrypt_refresh_token(family_id, account_session.refresh_ciphertext or "")
        except (InvalidTag, ValueError):
            await session.rollback()
            raise _browser_session_credentials_exception() from None

    access_expires_at = min(
        now + _ACCESS_LIFETIMES[cookie],
        account_session.expires_at,
        account_session.absolute_expires_at,
    )
    access_token = _issue_access_token(
        locked_principal,
        cookie=cookie,
        master_id=master_id,
        session_generation=_session_generation(account_session.family_id),
        access_expires_at=access_expires_at,
        idle_expires_at=account_session.expires_at,
        absolute_expires_at=account_session.absolute_expires_at,
        mfa_verified=account_session.mfa_verified,
    )
    await session.commit()
    _set_browser_cookies(
        response,
        cookie=cookie,
        access_token=access_token,
        refresh_token=refresh_token,
        access_expires_at=access_expires_at,
        idle_expires_at=account_session.expires_at,
    )
    return BrowserSessionRenewal(
        server_time=datetime.now(UTC).replace(microsecond=0),
        session_generation=_session_generation(account_session.family_id),
        access_expires_at=access_expires_at,
        idle_expires_at=account_session.expires_at,
        absolute_expires_at=account_session.absolute_expires_at,
    )


async def read_browser_session(
    session: AsyncSession,
    request: Request,
    cookie: str,
    *,
    allow_stale_for_logout: bool = False,
) -> AccountSession | None:
    if request.method not in _SAFE_METHODS:
        require_browser_origin(request)
    refresh_token = request.cookies.get(REFRESH_COOKIES[cookie])
    parsed = _parse_refresh_token(refresh_token)
    if parsed is None:
        return None
    row = await session.scalar(select(AccountSession).where(
        AccountSession.family_id == parsed[0],
        AccountSession.kind == BROWSER_SESSION_KINDS[cookie],
        AccountSession.expires_at > datetime.now(UTC),
        AccountSession.absolute_expires_at > datetime.now(UTC),
    ))
    if row is None:
        return None
    # A MAC-valid token proves membership in this family. Allow stale family
    # tokens only for logout, where revoking the family is the safe outcome.
    current_hash = hmac.compare_digest(row.token_hash, token_hash(refresh_token))
    return row if current_hash or allow_stale_for_logout else None


async def remove_browser_session(session: AsyncSession, request: Request, cookie: str) -> None:
    refresh_token = request.cookies.get(REFRESH_COOKIES[cookie])
    parsed = _parse_refresh_token(refresh_token)
    if parsed is not None:
        await session.execute(delete(AccountSession).where(
            AccountSession.family_id == parsed[0],
            AccountSession.kind == BROWSER_SESSION_KINDS[cookie],
        ))


async def end_browser_session(
    session: AsyncSession,
    request: Request,
    response: Response,
    cookie: str,
    browser_session: AccountSession | None,
) -> None:
    require_browser_origin(request)
    no_store(response)
    has_browser_cookies = cookie in request.cookies or REFRESH_COOKIES[cookie] in request.cookies
    if browser_session is not None and browser_session.family_id is not None:
        await session.execute(delete(AccountSession).where(
            AccountSession.family_id == browser_session.family_id,
            AccountSession.kind == BROWSER_SESSION_KINDS[cookie],
        ))
        await session.commit()
    if browser_session is not None or has_browser_cookies:
        clear_browser_cookies(response, cookie)


async def _lock_browser_principal(
    session: AsyncSession,
    account_session: AccountSession,
) -> AdminUser | Customer | None:
    if account_session.admin_id is not None:
        return await session.scalar(
            select(AdminUser)
            .where(AdminUser.id == account_session.admin_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    if account_session.customer_id is not None:
        return await session.scalar(
            select(Customer)
            .where(Customer.id == account_session.customer_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    return None


def _issue_access_token(
    user: AdminUser | Customer,
    *,
    cookie: str,
    master_id: int | None,
    session_generation: str,
    access_expires_at: datetime,
    idle_expires_at: datetime,
    absolute_expires_at: datetime,
    mfa_verified: bool,
) -> str:
    if cookie == ADMIN_COOKIE and isinstance(user, AdminUser):
        return issue_admin_access_token(
            user,
            master_id=master_id,
            session_generation=session_generation,
            expires_at=access_expires_at,
            idle_expires_at=idle_expires_at,
            absolute_expires_at=absolute_expires_at,
            mfa_verified=mfa_verified,
        )
    if cookie == CUSTOMER_COOKIE and isinstance(user, Customer):
        return issue_customer_access_token(
            user,
            session_generation=session_generation,
            expires_at=access_expires_at,
            idle_expires_at=idle_expires_at,
            absolute_expires_at=absolute_expires_at,
        )
    raise ValueError("Browser session principal and cookie do not match")


def _set_browser_cookies(
    response: Response,
    *,
    cookie: str,
    access_token: str,
    refresh_token: str,
    access_expires_at: datetime,
    idle_expires_at: datetime,
) -> None:
    no_store(response)
    now = datetime.now(UTC)
    response.set_cookie(
        cookie,
        access_token,
        max_age=max(0, int((access_expires_at - now).total_seconds())),
        expires=access_expires_at,
        path="/",
        secure=True,
        httponly=True,
        samesite="lax",
    )
    response.set_cookie(
        REFRESH_COOKIES[cookie],
        refresh_token,
        max_age=max(0, int((idle_expires_at - now).total_seconds())),
        expires=idle_expires_at,
        path="/",
        secure=True,
        httponly=True,
        samesite="lax",
    )


def _new_refresh_token(family_id: str) -> str:
    secret = secrets.token_urlsafe(32)
    message = f"{family_id}.{secret}".encode("ascii")
    mac = hmac.new(_refresh_mac_key(), message, hashlib.sha256).hexdigest()
    return f"{family_id}.{secret}.{mac}"


def _parse_refresh_token(token: str | None) -> tuple[str, str] | None:
    if token is None or len(token) > 160:
        return None
    match = _REFRESH_TOKEN.fullmatch(token)
    if match is None:
        return None
    family_id = match.group("family")
    secret = match.group("secret")
    message = f"{family_id}.{secret}".encode("ascii")
    expected_mac = hmac.new(_refresh_mac_key(), message, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(match.group("mac"), expected_mac):
        return None
    return family_id, secret


def _encrypt_refresh_token(family_id: str, token: str) -> str:
    nonce = secrets.token_bytes(12)
    ciphertext = AESGCM(_refresh_encryption_key()).encrypt(nonce, token.encode("ascii"), _refresh_aad(family_id))
    return _b64url_encode(nonce + ciphertext)


def _decrypt_refresh_token(family_id: str, encrypted: str) -> str:
    payload = _b64url_decode(encrypted)
    if len(payload) < 29:
        raise ValueError("Invalid refresh ciphertext")
    plaintext = AESGCM(_refresh_encryption_key()).decrypt(payload[:12], payload[12:], _refresh_aad(family_id))
    token = plaintext.decode("ascii")
    if _parse_refresh_token(token) is None:
        raise ValueError("Invalid refresh token ciphertext")
    return token


def _refresh_mac_key() -> bytes:
    return hmac.new(
        settings.secret_key.encode("utf-8"),
        _REFRESH_MAC_CONTEXT,
        hashlib.sha256,
    ).digest()


def _refresh_encryption_key() -> bytes:
    return hashlib.sha256(_REFRESH_AEAD_CONTEXT + settings.secret_key.encode("utf-8")).digest()


def _session_generation(family_id: str) -> str:
    return hmac.new(
        settings.secret_key.encode("utf-8"),
        _SESSION_GENERATION_CONTEXT + family_id.encode("ascii"),
        hashlib.sha256,
    ).hexdigest()[:32]


def _refresh_aad(family_id: str) -> bytes:
    return _REFRESH_AEAD_CONTEXT + family_id.encode("ascii")


def _b64url_encode(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


def _b64url_decode(value: str) -> bytes:
    if not value or len(value) > 1024:
        raise ValueError("Invalid encoded refresh token")
    padding = "=" * (-len(value) % 4)
    return base64.urlsafe_b64decode(value + padding)


def _row_principal_id(account_session: AccountSession) -> str:
    if account_session.admin_id is not None and account_session.customer_id is None:
        return f"admin:{account_session.admin_id}"
    if account_session.customer_id is not None and account_session.admin_id is None:
        return f"customer:{account_session.customer_id}"
    raise _browser_session_credentials_exception()


def _principal_id(scope: str, principal_id: int) -> str:
    if scope == "browser_admin":
        return f"admin:{principal_id}"
    if scope == "browser_customer":
        return f"customer:{principal_id}"
    raise _browser_session_credentials_exception()


def _read_access_claims(token: str | None):
    if token is None:
        return None
    from app.services.browser_access_tokens import decode_browser_access_token
    from jwt.exceptions import InvalidTokenError

    try:
        return decode_browser_access_token(token, allow_expired=True)
    except (InvalidTokenError, TypeError, ValueError):
        return None


def _require_expected_principal(request: Request, expected: str) -> None:
    actual = request.headers.get(EXPECTED_PRINCIPAL_HEADER)
    if actual is not None and actual != expected:
        raise _principal_context_exception()


def _principal_context_exception() -> HTTPException:
    return HTTPException(
        status_code=409,
        detail="principal_context_changed",
        headers={"Cache-Control": "no-store, private"},
    )


def _browser_session_credentials_exception() -> HTTPException:
    return HTTPException(
        status_code=401,
        detail={"code": "session_expired"},
        headers={"WWW-Authenticate": "Bearer", "Cache-Control": "no-store, private"},
    )


def _refresh_reuse_exception() -> HTTPException:
    return HTTPException(
        status_code=401,
        detail={"code": "refresh_reuse_detected"},
        headers={"WWW-Authenticate": "Bearer", "Cache-Control": "no-store, private"},
    )
