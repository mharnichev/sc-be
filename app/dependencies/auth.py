from __future__ import annotations

from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer, OAuth2PasswordBearer
from jose import JWTError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db_session
from app.core.security import decode_token, get_token_scope, get_token_subject
from app.models.admin_user import AdminUser
from app.models.booking import Master
from app.models.customer import Customer
from app.utils.customer_sessions import customer_token_allowed

oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/api/v1/backoffice/auth/login")
customer_bearer_scheme = HTTPBearer(auto_error=False)
optional_bearer_scheme = HTTPBearer(auto_error=False)


def _credentials_exception() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Could not validate credentials",
        headers={"WWW-Authenticate": "Bearer"},
    )


async def get_current_admin_user(
    token: str = Depends(oauth2_scheme),
    session: AsyncSession = Depends(get_db_session),
) -> AdminUser:
    user = await _resolve_admin(token, session)
    if user is None:
        raise _credentials_exception()
    return user


async def get_optional_admin_user(
    credentials: HTTPAuthorizationCredentials | None = Depends(optional_bearer_scheme),
    session: AsyncSession = Depends(get_db_session),
) -> AdminUser | None:
    if credentials is None:
        return None

    return await _resolve_admin(credentials.credentials, session)


async def _resolve_admin(token: str, session: AsyncSession) -> AdminUser | None:
    try:
        payload = decode_token(token)
        user_id = int(payload["sub"])
    except (JWTError, TypeError, ValueError, KeyError):
        return None
    if payload.get("scope") not in (None, "admin"):
        return None
    user = await session.get(AdminUser, user_id)
    if not user or not user.is_active or payload.get("sv", 0) != (user.session_version or 0):
        return None
    return user


async def get_current_customer(
    credentials: HTTPAuthorizationCredentials | None = Depends(customer_bearer_scheme),
    session: AsyncSession = Depends(get_db_session),
) -> Customer:
    if credentials is None:
        raise _credentials_exception()

    token = credentials.credentials
    subject = get_token_subject(token)
    scope = get_token_scope(token)
    if not subject or scope != "customer":
        raise _credentials_exception()

    try:
        customer_id = int(subject)
    except (TypeError, ValueError):
        raise _credentials_exception()

    customer = await session.get(Customer, customer_id)
    if not customer or not customer_token_allowed(customer, token):
        raise _credentials_exception()
    return customer


async def get_optional_current_customer(
    credentials: HTTPAuthorizationCredentials | None = Depends(optional_bearer_scheme),
    session: AsyncSession = Depends(get_db_session),
) -> Customer | None:
    if credentials is None:
        return None

    token = credentials.credentials
    subject = get_token_subject(token)
    scope = get_token_scope(token)
    if not subject or scope != "customer":
        return None

    try:
        customer_id = int(subject)
    except (TypeError, ValueError):
        return None

    customer = await session.get(Customer, customer_id)
    if not customer or not customer_token_allowed(customer, token):
        return None
    return customer


async def get_current_master(
    current_user: AdminUser = Depends(get_current_admin_user),
    session: AsyncSession = Depends(get_db_session),
) -> Master:
    master = (
        await session.execute(
            select(Master).where(Master.admin_user_id == current_user.id)
        )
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
    from app.services.sales_access import deny_master
    await deny_master(session, current_user)
    return current_user


async def get_catalog_manager(
    current_user: AdminUser = Depends(get_current_admin_user),
    session: AsyncSession = Depends(get_db_session),
) -> AdminUser:
    """Catalog writes belong to administrators, regardless of master sales flags."""
    from app.services.sales_access import restricted_master
    if await restricted_master(session, current_user):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Masters cannot modify the product catalog")
    return current_user


async def get_backoffice_staff(
    current_user: AdminUser = Depends(get_current_admin_user),
    session: AsyncSession = Depends(get_db_session),
) -> AdminUser:
    from app.services.sales_access import restricted_master
    if await restricted_master(session, current_user):
        raise HTTPException(403, "Backoffice staff access required")
    return current_user


async def get_superuser(current_user: AdminUser = Depends(get_current_admin_user)) -> AdminUser:
    if not current_user.is_superuser:
        raise HTTPException(403, "Superuser access required")
    return current_user
