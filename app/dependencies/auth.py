from __future__ import annotations

from datetime import UTC, datetime

from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db_session
from app.core.security import JWTError, decode_token, get_token_scope, get_token_subject
from app.models.account_session import AccountSession
from app.models.admin_user import AdminUser
from app.models.booking import Master
from app.models.customer import Customer
from app.services.account_sessions import (
    ADMIN_COOKIE,
    ADMIN_REFRESH_COOKIE,
    CUSTOMER_COOKIE,
    CUSTOMER_REFRESH_COOKIE,
    EXPECTED_PRINCIPAL_HEADER,
    read_browser_session,
    require_browser_origin,
)
from app.services.browser_access_tokens import (
    AdminPrincipal,
    BrowserPrincipal,
    CustomerPrincipal,
    decode_browser_access_token,
)
from app.services.sales_access import deny_master, restricted_master
from app.utils.customer_sessions import customer_token_allowed, session_version

admin_bearer_scheme = HTTPBearer(auto_error=False)
customer_bearer_scheme = HTTPBearer(auto_error=False)
optional_bearer_scheme = HTTPBearer(auto_error=False)
_SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}


def _credentials_exception() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Could not validate credentials",
        headers={"WWW-Authenticate": "Bearer", "Cache-Control": "no-store"},
    )


def _principal_context_exception() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail="principal_context_changed",
        headers={"Cache-Control": "no-store"},
    )


def _require_expected_principal(
    request: Request,
    expected: str,
    *,
    allow_missing: bool = False,
) -> None:
    actual = request.headers.get(EXPECTED_PRINCIPAL_HEADER)
    if actual is None and allow_missing:
        return
    if actual != expected:
        raise _principal_context_exception()


def _browser_principal(request: Request, *, cookie: str, allow_missing: bool) -> BrowserPrincipal | None:
    token = request.cookies.get(cookie)
    if token is None:
        return None
    try:
        claims = decode_browser_access_token(token, allow_expired=True)
    except (JWTError, TypeError, ValueError):
        refresh_cookie = ADMIN_REFRESH_COOKIE if cookie == ADMIN_COOKIE else CUSTOMER_REFRESH_COOKIE
        if request.cookies.get(refresh_cookie):
            raise _access_expired_exception()
        return None
    expected_scope = "browser_admin" if cookie == ADMIN_COOKIE else "browser_customer"
    if claims.scope != expected_scope:
        refresh_cookie = ADMIN_REFRESH_COOKIE if cookie == ADMIN_COOKIE else CUSTOMER_REFRESH_COOKIE
        if request.cookies.get(refresh_cookie):
            raise _access_expired_exception()
        return None
    expected = f"admin:{claims.principal.id}" if expected_scope == "browser_admin" else f"customer:{claims.principal.id}"
    _require_expected_principal(request, expected, allow_missing=allow_missing)
    if claims.expires_at <= datetime.now(UTC):
        refresh_cookie = ADMIN_REFRESH_COOKIE if cookie == ADMIN_COOKIE else CUSTOMER_REFRESH_COOKIE
        if request.cookies.get(refresh_cookie):
            raise _access_expired_exception()
        raise _credentials_exception()
    state_key = "admin_session_generation" if expected_scope == "browser_admin" else "customer_session_generation"
    setattr(request.state, state_key, claims.session_generation)
    return claims.principal


def _validate_logout_cookie_identity(request: Request, *, cookie: str, scope: str) -> bool:
    token = request.cookies.get(cookie)
    if token is None:
        return False
    try:
        claims = decode_browser_access_token(token, allow_expired=True)
    except (JWTError, TypeError, ValueError):
        return False
    if claims.scope != scope:
        return False
    principal_kind = "admin" if scope == "browser_admin" else "customer"
    _require_expected_principal(request, f"{principal_kind}:{claims.principal.id}")
    return True


def _validate_logout_access_matches_session(
    request: Request,
    *,
    cookie: str,
    scope: str,
    principal_id: int,
) -> None:
    token = request.cookies.get(cookie)
    if token is None:
        return
    try:
        claims = decode_browser_access_token(token, allow_expired=True)
    except (JWTError, TypeError, ValueError):
        return
    if claims.scope != scope or claims.principal.id != principal_id:
        raise _principal_context_exception()


def _access_expired_exception() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail={"code": "access_token_expired"},
        headers={"WWW-Authenticate": "Bearer", "Cache-Control": "no-store, private"},
    )


def _browser_credentials_missing(request: Request, *, cookie: str) -> None:
    refresh_cookie = ADMIN_REFRESH_COOKIE if cookie == ADMIN_COOKIE else CUSTOMER_REFRESH_COOKIE
    if request.cookies.get(refresh_cookie):
        raise _access_expired_exception()
    raise _credentials_exception()


async def get_current_admin_user(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(admin_bearer_scheme),
    session: AsyncSession = Depends(get_db_session),
) -> AdminUser | AdminPrincipal:
    user = await _resolve_admin(request, credentials.credentials if credentials else None, session)
    if user is None:
        raise _credentials_exception()
    return user


async def get_current_admin_browser_user(
    request: Request,
    session: AsyncSession = Depends(get_db_session),
) -> AdminPrincipal:
    if ADMIN_COOKIE not in request.cookies and ADMIN_REFRESH_COOKIE not in request.cookies:
        raise _credentials_exception()
    user = await _resolve_admin(request, None, session)
    if not isinstance(user, AdminPrincipal):
        raise _credentials_exception()
    return user


async def get_current_admin_user_for_bootstrap(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(admin_bearer_scheme),
    session: AsyncSession = Depends(get_db_session),
) -> AdminUser:
    user = await _resolve_admin(request, credentials.credentials if credentials else None, session, allow_missing_principal=True)
    if user is None:
        raise _credentials_exception()
    if isinstance(user, AdminPrincipal):
        account = await session.get(AdminUser, user.id)
        if (
            account is None
            or not account.is_active
            or account.is_locked
            or session_version(account) != user.session_version
        ):
            raise _credentials_exception()
        return account
    return user


async def get_optional_admin_user(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(optional_bearer_scheme),
    session: AsyncSession = Depends(get_db_session),
) -> AdminUser | AdminPrincipal | None:
    user = await _resolve_admin(request, credentials.credentials if credentials else None, session)
    if ADMIN_COOKIE in request.cookies and user is None:
        raise _credentials_exception()
    return user


async def get_admin_browser_session(
    request: Request,
    session: AsyncSession = Depends(get_db_session),
) -> AccountSession | None:
    if ADMIN_COOKIE not in request.cookies and ADMIN_REFRESH_COOKIE not in request.cookies:
        return None
    browser = await _read_admin_browser_session(request, session, allow_stale_for_logout=True)
    if browser is not None and browser.admin_id is not None:
        _validate_logout_access_matches_session(
            request, cookie=ADMIN_COOKIE, scope="browser_admin", principal_id=browser.admin_id,
        )
    if browser is None and request.headers.get(EXPECTED_PRINCIPAL_HEADER) is not None:
        if not _validate_logout_cookie_identity(request, cookie=ADMIN_COOKIE, scope="browser_admin"):
            raise _principal_context_exception()
    return browser


async def _read_admin_browser_session(
    request: Request,
    session: AsyncSession,
    *,
    allow_missing_principal: bool = False,
    allow_stale_for_logout: bool = False,
) -> AccountSession | None:
    if ADMIN_COOKIE not in request.cookies and ADMIN_REFRESH_COOKIE not in request.cookies:
        return None
    browser = await read_browser_session(
        session,
        request,
        ADMIN_COOKIE,
        allow_stale_for_logout=allow_stale_for_logout,
    )
    if browser is None or browser.admin_id is None:
        return None
    _require_expected_principal(
        request,
        f"admin:{browser.admin_id}",
        allow_missing=allow_missing_principal,
    )
    return browser


async def _resolve_admin(
    request: Request,
    token: str | None,
    session: AsyncSession,
    *,
    allow_missing_principal: bool = False,
) -> AdminUser | AdminPrincipal | None:
    has_browser_session = ADMIN_COOKIE in request.cookies or ADMIN_REFRESH_COOKIE in request.cookies
    if has_browser_session:
        if request.method not in _SAFE_METHODS:
            require_browser_origin(request)
        principal = _browser_principal(request, cookie=ADMIN_COOKIE, allow_missing=allow_missing_principal)
        if principal is not None:
            if not isinstance(principal, AdminPrincipal):
                raise _credentials_exception()
            return principal
        if ADMIN_COOKIE not in request.cookies:
            _browser_credentials_missing(request, cookie=ADMIN_COOKIE)
        if request.headers.get(EXPECTED_PRINCIPAL_HEADER) is not None:
            raise _principal_context_exception()
        raise _credentials_exception()

    if token is None and request.headers.get(EXPECTED_PRINCIPAL_HEADER) is not None:
        raise _principal_context_exception()

    try:
        payload = decode_token(token or "")
        user_id = int(payload["sub"])
    except (JWTError, TypeError, ValueError, KeyError):
        return None
    if payload.get("scope") != "admin":
        return None
    user = await session.get(AdminUser, user_id)
    master_id = await session.scalar(select(Master.id).where(Master.admin_user_id == user_id)) if user else None
    if (
        not user
        or not user.is_active
        or user.is_locked
        or ((user.totp_required or user.totp_reenrollment_required) and (master_id is None or user.is_superuser))
        or user.totp_enabled
        or payload.get("sv", 0) != session_version(user)
    ):
        return None
    return user


async def get_customer_browser_session(
    request: Request,
    session: AsyncSession = Depends(get_db_session),
) -> AccountSession | None:
    return await _read_customer_browser_session(request, session)


async def get_customer_browser_session_for_bootstrap(
    request: Request,
    session: AsyncSession = Depends(get_db_session),
) -> AccountSession | None:
    return await _read_customer_browser_session(request, session, allow_missing_principal=True)


async def get_customer_browser_session_for_logout(
    request: Request,
    session: AsyncSession = Depends(get_db_session),
) -> AccountSession | None:
    if CUSTOMER_COOKIE not in request.cookies and CUSTOMER_REFRESH_COOKIE not in request.cookies:
        return None
    browser = await _read_customer_browser_session(request, session, ignore_invalid=True)
    if browser is not None and browser.customer_id is not None:
        _validate_logout_access_matches_session(
            request, cookie=CUSTOMER_COOKIE, scope="browser_customer", principal_id=browser.customer_id,
        )
    if browser is None and request.headers.get(EXPECTED_PRINCIPAL_HEADER) is not None:
        if not _validate_logout_cookie_identity(request, cookie=CUSTOMER_COOKIE, scope="browser_customer"):
            raise _principal_context_exception()
    return browser


async def _read_customer_browser_session(
    request: Request,
    session: AsyncSession,
    *,
    allow_missing_principal: bool = False,
    ignore_invalid: bool = False,
) -> AccountSession | None:
    if CUSTOMER_COOKIE not in request.cookies and CUSTOMER_REFRESH_COOKIE not in request.cookies:
        return None
    browser = await read_browser_session(
        session,
        request,
        CUSTOMER_COOKIE,
        allow_stale_for_logout=ignore_invalid,
    )
    if browser is None or browser.customer_id is None:
        if ignore_invalid:
            return None
        raise _credentials_exception()
    if ignore_invalid:
        _require_expected_principal(request, f"customer:{browser.customer_id}")
        return browser
    customer = await session.get(Customer, browser.customer_id)
    if (
        customer is None
        or not customer.is_active
        or browser.principal_version != session_version(customer)
    ):
        if ignore_invalid:
            return None
        raise _credentials_exception()
    _require_expected_principal(
        request,
        f"customer:{browser.customer_id}",
        allow_missing=allow_missing_principal,
    )
    return browser


async def get_current_customer(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(customer_bearer_scheme),
    session: AsyncSession = Depends(get_db_session),
) -> Customer | CustomerPrincipal:
    return await _get_required_customer(request, credentials, None, session)


async def get_current_customer_browser_user(
    request: Request,
    session: AsyncSession = Depends(get_db_session),
) -> CustomerPrincipal:
    if request.method not in _SAFE_METHODS:
        require_browser_origin(request)
    principal = _browser_principal(request, cookie=CUSTOMER_COOKIE, allow_missing=False)
    if isinstance(principal, CustomerPrincipal):
        return principal
    if CUSTOMER_COOKIE not in request.cookies:
        _browser_credentials_missing(request, cookie=CUSTOMER_COOKIE)
    if request.headers.get(EXPECTED_PRINCIPAL_HEADER) is not None:
        raise _principal_context_exception()
    raise _credentials_exception()


async def get_current_customer_for_bootstrap(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(customer_bearer_scheme),
    session: AsyncSession = Depends(get_db_session),
) -> Customer:
    principal = await _resolve_customer(request, credentials, None, session, allow_missing_principal=True)
    if isinstance(principal, CustomerPrincipal):
        customer = await session.get(Customer, principal.id)
        if (
            customer is None
            or not customer.is_active
            or session_version(customer) != principal.session_version
        ):
            raise _credentials_exception()
        return customer
    if isinstance(principal, Customer):
        return principal
    raise _credentials_exception()


async def _get_required_customer(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None,
    browser: AccountSession | None,
    session: AsyncSession,
) -> Customer | CustomerPrincipal:
    customer = await _resolve_customer(request, credentials, browser, session)
    if customer is None:
        raise _credentials_exception()
    return customer


async def load_customer_record(
    session: AsyncSession,
    principal: Customer | CustomerPrincipal,
) -> Customer:
    return await load_live_customer_record(session, principal)


async def load_live_customer_record(
    session: AsyncSession,
    principal: Customer | CustomerPrincipal,
    *,
    lock: bool = False,
) -> Customer:
    expected_version = session_version(principal)
    statement = select(Customer).where(
        Customer.id == principal.id,
        Customer.is_active.is_(True),
        Customer.session_version == expected_version,
    ).execution_options(populate_existing=True)
    if lock:
        statement = statement.with_for_update()
    customer = await session.scalar(
        statement
    )
    if customer is None:
        raise _credentials_exception()
    return customer


async def load_admin_record(
    session: AsyncSession,
    principal: AdminUser | AdminPrincipal,
) -> AdminUser:
    if isinstance(principal, AdminUser):
        return principal
    user = await session.scalar(
        select(AdminUser).where(
            AdminUser.id == principal.id,
            AdminUser.is_active.is_(True),
            AdminUser.session_version == principal.session_version,
        )
    )
    if user is None:
        raise _credentials_exception()
    return user


async def get_optional_current_customer(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(optional_bearer_scheme),
    session: AsyncSession = Depends(get_db_session),
) -> Customer | CustomerPrincipal | None:
    if CUSTOMER_COOKIE in request.cookies or CUSTOMER_REFRESH_COOKIE in request.cookies:
        # An invalid cookie must not make an otherwise optional shop request
        # fail, and must never fall through to a Bearer identity from another
        # tab. Preserve cookie precedence without clearing it: a late response
        # must not delete a newer session cookie issued in another tab.
        if request.method not in _SAFE_METHODS:
            require_browser_origin(request)
        principal = _browser_principal(request, cookie=CUSTOMER_COOKIE, allow_missing=False)
        if principal is None:
            if CUSTOMER_COOKIE not in request.cookies and CUSTOMER_REFRESH_COOKIE in request.cookies:
                _browser_credentials_missing(request, cookie=CUSTOMER_COOKIE)
            if request.headers.get(EXPECTED_PRINCIPAL_HEADER) is not None:
                raise _principal_context_exception()
            if CUSTOMER_COOKIE not in request.cookies:
                return None
            return None
        if not isinstance(principal, CustomerPrincipal):
            raise _credentials_exception()
        return principal

    browser = None
    customer = await _resolve_customer(request, credentials, browser, session)
    return customer


async def _resolve_customer(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None,
    browser: AccountSession | None,
    session: AsyncSession,
    *,
    allow_missing_principal: bool = False,
) -> Customer | CustomerPrincipal | None:
    if CUSTOMER_COOKIE in request.cookies or CUSTOMER_REFRESH_COOKIE in request.cookies:
        if request.method not in _SAFE_METHODS:
            require_browser_origin(request)
        principal = _browser_principal(
            request,
            cookie=CUSTOMER_COOKIE,
            allow_missing=allow_missing_principal,
        )
        if principal is not None:
            if not isinstance(principal, CustomerPrincipal):
                raise _credentials_exception()
            return principal
        if CUSTOMER_COOKIE not in request.cookies:
            _browser_credentials_missing(request, cookie=CUSTOMER_COOKIE)
        if request.headers.get(EXPECTED_PRINCIPAL_HEADER) is not None:
            raise _principal_context_exception()
        raise _credentials_exception()

    token = credentials.credentials if credentials else None
    if browser is None and token is None and request.headers.get(EXPECTED_PRINCIPAL_HEADER) is not None:
        raise _principal_context_exception()
    customer_id = browser.customer_id if browser else _subject_in_scope(token, "customer")
    if customer_id is None:
        return None

    customer = await session.get(Customer, customer_id)
    if not customer or not customer.is_active:
        return None
    if browser:
        return customer if browser.principal_version == session_version(customer) else None
    return customer if token and customer_token_allowed(customer, token) else None


def _subject_in_scope(token: str | None, scope: str) -> int | None:
    if not token or get_token_scope(token) != scope:
        return None
    try:
        return int(get_token_subject(token))
    except (TypeError, ValueError):
        return None


async def get_current_master(
    current_user: AdminUser | AdminPrincipal = Depends(get_current_admin_user),
    session: AsyncSession = Depends(get_db_session),
) -> Master:
    current_user = await load_live_admin_record(session, current_user)
    master = (
        await session.execute(select(Master).where(Master.admin_user_id == current_user.id))
    ).scalar_one_or_none()
    if not master:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Current user is not linked to a master")
    return master


async def get_inventory_poster(
    current_user: AdminUser | AdminPrincipal = Depends(get_current_admin_user),
    session: AsyncSession = Depends(get_db_session),
) -> AdminUser:
    current_user = await load_live_admin_record(session, current_user)
    if not (current_user.is_superuser or current_user.can_post_inventory):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Inventory posting permission is required")
    await deny_master(session, current_user)
    return current_user


async def get_catalog_manager(
    current_user: AdminUser | AdminPrincipal = Depends(get_current_admin_user),
    session: AsyncSession = Depends(get_db_session),
) -> AdminUser:
    """Catalog writes belong to administrators, regardless of master sales flags."""
    current_user = await load_live_admin_record(session, current_user)
    if await restricted_master(session, current_user):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Masters cannot modify the product catalog")
    return current_user


async def get_backoffice_staff(
    current_user: AdminUser | AdminPrincipal = Depends(get_current_admin_user),
    session: AsyncSession = Depends(get_db_session),
) -> AdminUser:
    current_user = await load_live_admin_record(session, current_user)
    if await restricted_master(session, current_user):
        raise HTTPException(status_code=403, detail="Backoffice staff access required")
    return current_user


async def get_superuser(
    current_user: AdminUser | AdminPrincipal = Depends(get_current_admin_user),
    session: AsyncSession = Depends(get_db_session),
) -> AdminUser:
    return await require_live_superuser(session, current_user)


async def require_live_superuser(
    session: AsyncSession,
    principal: AdminUser | AdminPrincipal,
) -> AdminUser:
    user = await load_live_admin_record(session, principal)
    if not user.is_superuser:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Superuser access required")
    return user


async def load_live_admin_record(
    session: AsyncSession,
    principal: AdminUser | AdminPrincipal,
) -> AdminUser:
    user = await session.scalar(
        select(AdminUser).where(
            AdminUser.id == principal.id,
            AdminUser.is_active.is_(True),
            AdminUser.session_version == session_version(principal),
        ).with_for_update(read=True).execution_options(populate_existing=True)
    )
    if user is None:
        raise _credentials_exception()
    return user


async def get_live_admin_user(
    principal: AdminUser | AdminPrincipal = Depends(get_current_admin_user),
    session: AsyncSession = Depends(get_db_session),
) -> AdminUser:
    return await load_live_admin_record(session, principal)
