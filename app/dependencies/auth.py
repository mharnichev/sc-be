from __future__ import annotations

from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer, OAuth2PasswordBearer
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db_session
from app.core.security import JWTError, decode_token, get_token_scope, get_token_subject
from app.models.account_session import AccountSession
from app.models.admin_user import AdminUser
from app.models.booking import Master
from app.models.customer import Customer
from app.services.account_sessions import ADMIN_COOKIE, CUSTOMER_COOKIE, read_browser_session
from app.services.sales_access import deny_master, restricted_master
from app.utils.customer_sessions import customer_token_allowed, session_version

oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/api/v1/backoffice/auth/login", auto_error=False)
customer_bearer_scheme = HTTPBearer(auto_error=False)
optional_bearer_scheme = HTTPBearer(auto_error=False)
EXPECTED_PRINCIPAL_HEADER = "X-Expected-Principal"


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


async def get_current_admin_user(
    request: Request,
    token: str | None = Depends(oauth2_scheme),
    session: AsyncSession = Depends(get_db_session),
) -> AdminUser:
    user = await _resolve_admin(request, token, session)
    if user is None:
        raise _credentials_exception()
    return user


async def get_current_admin_browser_user(
    request: Request,
    session: AsyncSession = Depends(get_db_session),
) -> AdminUser:
    if ADMIN_COOKIE not in request.cookies:
        raise _credentials_exception()
    user = await _resolve_admin(request, None, session)
    if user is None:
        raise _credentials_exception()
    return user


async def get_current_admin_user_for_bootstrap(
    request: Request,
    token: str | None = Depends(oauth2_scheme),
    session: AsyncSession = Depends(get_db_session),
) -> AdminUser:
    user = await _resolve_admin(request, token, session, allow_missing_principal=True)
    if user is None:
        raise _credentials_exception()
    return user


async def get_optional_admin_user(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(optional_bearer_scheme),
    session: AsyncSession = Depends(get_db_session),
) -> AdminUser | None:
    user = await _resolve_admin(request, credentials.credentials if credentials else None, session)
    if ADMIN_COOKIE in request.cookies and user is None:
        raise _credentials_exception()
    return user


async def get_admin_browser_session(
    request: Request,
    session: AsyncSession = Depends(get_db_session),
) -> AccountSession | None:
    browser = await _read_admin_browser_session(request, session)
    if browser is None and request.headers.get(EXPECTED_PRINCIPAL_HEADER) is not None:
        raise _principal_context_exception()
    return browser


async def _read_admin_browser_session(
    request: Request,
    session: AsyncSession,
    *,
    allow_missing_principal: bool = False,
) -> AccountSession | None:
    if ADMIN_COOKIE not in request.cookies:
        return None
    browser = await read_browser_session(session, request, ADMIN_COOKIE)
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
) -> AdminUser | None:
    if ADMIN_COOKIE in request.cookies:
        browser = await _read_admin_browser_session(
            request, session, allow_missing_principal=allow_missing_principal,
        )
        if browser is None:
            return None
        user = await session.get(AdminUser, browser.admin_id)
        if not user or not user.is_active or browser.principal_version != session_version(user):
            return None
        return user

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
    if not user or not user.is_active or payload.get("sv", 0) != session_version(user):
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
    browser = await _read_customer_browser_session(request, session, ignore_invalid=True)
    if browser is None and request.headers.get(EXPECTED_PRINCIPAL_HEADER) is not None:
        raise _principal_context_exception()
    return browser


async def _read_customer_browser_session(
    request: Request,
    session: AsyncSession,
    *,
    allow_missing_principal: bool = False,
    ignore_invalid: bool = False,
) -> AccountSession | None:
    if CUSTOMER_COOKIE not in request.cookies:
        return None
    browser = await read_browser_session(session, request, CUSTOMER_COOKIE)
    if browser is None or browser.customer_id is None:
        if ignore_invalid:
            return None
        raise _credentials_exception()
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
    browser: AccountSession | None = Depends(get_customer_browser_session),
    session: AsyncSession = Depends(get_db_session),
) -> Customer:
    return await _get_required_customer(request, credentials, browser, session)


async def get_current_customer_browser_user(
    request: Request,
    session: AsyncSession = Depends(get_db_session),
) -> Customer:
    if CUSTOMER_COOKIE not in request.cookies:
        raise _credentials_exception()
    browser = await _read_customer_browser_session(request, session)
    if browser is None or browser.customer_id is None:
        raise _credentials_exception()
    customer = await session.get(Customer, browser.customer_id)
    if (
        customer is None
        or not customer.is_active
        or browser.principal_version != session_version(customer)
    ):
        raise _credentials_exception()
    return customer


async def get_current_customer_for_bootstrap(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(customer_bearer_scheme),
    browser: AccountSession | None = Depends(get_customer_browser_session_for_bootstrap),
    session: AsyncSession = Depends(get_db_session),
) -> Customer:
    return await _get_required_customer(request, credentials, browser, session)


async def _get_required_customer(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None,
    browser: AccountSession | None,
    session: AsyncSession,
) -> Customer:
    customer = await _resolve_customer(request, credentials, browser, session)
    if customer is None:
        raise _credentials_exception()
    return customer


async def get_optional_current_customer(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(optional_bearer_scheme),
    session: AsyncSession = Depends(get_db_session),
) -> Customer | None:
    if CUSTOMER_COOKIE in request.cookies:
        # An invalid cookie must not make an otherwise optional shop request
        # fail, and must never fall through to a Bearer identity from another
        # tab. Preserve cookie precedence without clearing it: a late response
        # must not delete a newer session cookie issued in another tab.
        browser = await read_browser_session(session, request, CUSTOMER_COOKIE)
        if browser is None:
            if request.headers.get(EXPECTED_PRINCIPAL_HEADER) is not None:
                raise _principal_context_exception()
            return None
        if browser.customer_id is None:
            if request.headers.get(EXPECTED_PRINCIPAL_HEADER) is not None:
                raise _principal_context_exception()
            return None
        customer = await session.get(Customer, browser.customer_id)
        if (
            customer is None
            or not customer.is_active
            or browser.principal_version != session_version(customer)
        ):
            if request.headers.get(EXPECTED_PRINCIPAL_HEADER) is not None:
                raise _principal_context_exception()
            return None
        _require_expected_principal(request, f"customer:{browser.customer_id}")
        return customer

    browser = None
    customer = await _resolve_customer(request, credentials, browser, session)
    return customer


async def _resolve_customer(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None,
    browser: AccountSession | None,
    session: AsyncSession,
) -> Customer | None:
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
    current_user: AdminUser = Depends(get_current_admin_user),
    session: AsyncSession = Depends(get_db_session),
) -> Master:
    master = (
        await session.execute(select(Master).where(Master.admin_user_id == current_user.id))
    ).scalar_one_or_none()
    if not master:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Current user is not linked to a master")
    return master


async def get_inventory_poster(
    current_user: AdminUser = Depends(get_current_admin_user),
    session: AsyncSession = Depends(get_db_session),
) -> AdminUser:
    if not (current_user.is_superuser or current_user.can_post_inventory):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Inventory posting permission is required")
    await deny_master(session, current_user)
    return current_user


async def get_catalog_manager(
    current_user: AdminUser = Depends(get_current_admin_user),
    session: AsyncSession = Depends(get_db_session),
) -> AdminUser:
    """Catalog writes belong to administrators, regardless of master sales flags."""
    if await restricted_master(session, current_user):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Masters cannot modify the product catalog")
    return current_user


async def get_backoffice_staff(
    current_user: AdminUser = Depends(get_current_admin_user),
    session: AsyncSession = Depends(get_db_session),
) -> AdminUser:
    if await restricted_master(session, current_user):
        raise HTTPException(status_code=403, detail="Backoffice staff access required")
    return current_user


async def get_superuser(
    current_user: AdminUser = Depends(get_current_admin_user),
) -> AdminUser:
    if not current_user.is_superuser:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Superuser access required")
    return current_user
