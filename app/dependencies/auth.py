from __future__ import annotations

from fastapi import Depends, HTTPException, Request, Response, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer, OAuth2PasswordBearer
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db_session
from app.core.security import JWTError, decode_token, get_token_scope, get_token_subject
from app.models.account_session import AccountSession
from app.models.admin_user import AdminUser
from app.models.booking import Master
from app.models.customer import Customer
from app.services.account_sessions import ADMIN_COOKIE, CUSTOMER_COOKIE, clear_browser_cookie, read_browser_session
from app.services.sales_access import deny_master, restricted_master
from app.utils.customer_sessions import customer_token_allowed, session_version

oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/api/v1/backoffice/auth/login", auto_error=False)
customer_bearer_scheme = HTTPBearer(auto_error=False)
optional_bearer_scheme = HTTPBearer(auto_error=False)


def _credentials_exception(cookie: str | None = None) -> HTTPException:
    headers = {"WWW-Authenticate": "Bearer"}
    if cookie:
        response = Response()
        clear_browser_cookie(response, cookie)
        headers["Set-Cookie"] = response.headers["Set-Cookie"]
        headers["Cache-Control"] = response.headers["Cache-Control"]
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Could not validate credentials",
        headers=headers,
    )


async def get_current_admin_user(
    request: Request,
    token: str | None = Depends(oauth2_scheme),
    session: AsyncSession = Depends(get_db_session),
) -> AdminUser:
    user = await _resolve_admin(request, token, session)
    if user is None:
        raise _credentials_exception(ADMIN_COOKIE if ADMIN_COOKIE in request.cookies else None)
    return user


async def get_optional_admin_user(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(optional_bearer_scheme),
    session: AsyncSession = Depends(get_db_session),
) -> AdminUser | None:
    return await _resolve_admin(request, credentials.credentials if credentials else None, session)


async def _resolve_admin(request: Request, token: str | None, session: AsyncSession) -> AdminUser | None:
    if ADMIN_COOKIE in request.cookies:
        browser = await read_browser_session(session, request, ADMIN_COOKIE)
        if browser is None or browser.admin_id is None:
            return None
        user = await session.get(AdminUser, browser.admin_id)
        if not user or not user.is_active or browser.principal_version != session_version(user):
            return None
        return user

    try:
        payload = decode_token(token or "")
        user_id = int(payload["sub"])
    except (JWTError, TypeError, ValueError, KeyError):
        return None
    if payload.get("scope") not in (None, "admin"):
        return None
    user = await session.get(AdminUser, user_id)
    if not user or not user.is_active or payload.get("sv", 0) != session_version(user):
        return None
    return user


async def get_customer_browser_session(
    request: Request,
    session: AsyncSession = Depends(get_db_session),
) -> AccountSession | None:
    if CUSTOMER_COOKIE not in request.cookies:
        return None
    browser = await read_browser_session(session, request, CUSTOMER_COOKIE)
    if browser is None:
        raise _credentials_exception(CUSTOMER_COOKIE)
    return browser


async def get_current_customer(
    credentials: HTTPAuthorizationCredentials | None = Depends(customer_bearer_scheme),
    browser: AccountSession | None = Depends(get_customer_browser_session),
    session: AsyncSession = Depends(get_db_session),
) -> Customer:
    customer = await _resolve_customer(credentials, browser, session)
    if customer is None:
        raise _credentials_exception(CUSTOMER_COOKIE if browser is not None else None)
    return customer


async def get_optional_current_customer(
    credentials: HTTPAuthorizationCredentials | None = Depends(optional_bearer_scheme),
    browser: AccountSession | None = Depends(get_customer_browser_session),
    session: AsyncSession = Depends(get_db_session),
) -> Customer | None:
    customer = await _resolve_customer(credentials, browser, session)
    if browser is not None and customer is None:
        raise _credentials_exception(CUSTOMER_COOKIE)
    return customer


async def _resolve_customer(
    credentials: HTTPAuthorizationCredentials | None,
    browser: AccountSession | None,
    session: AsyncSession,
) -> Customer | None:
    token = credentials.credentials if credentials else None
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
