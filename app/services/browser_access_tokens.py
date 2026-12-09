from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
import re
import secrets
from typing import TypeAlias

import jwt
from jwt.exceptions import InvalidTokenError

from app.core.config import settings
from app.models.admin_user import AdminUser
from app.models.customer import Customer
from app.utils.customer_sessions import session_version

BROWSER_ACCESS_ISSUER = "soulcuts-api"
BROWSER_ACCESS_AUDIENCE = "soulcuts-browser"
BROWSER_ACCESS_TYPE = "browser_access"
ADMIN_BROWSER_SCOPE = "browser_admin"
CUSTOMER_BROWSER_SCOPE = "browser_customer"


@dataclass(frozen=True)
class AdminPrincipal:
    id: int
    session_version: int
    is_active: bool
    is_locked: bool
    mfa_verified: bool
    totp_required: bool
    is_superuser: bool
    can_manage_admin_users: bool
    can_post_inventory: bool
    can_accept_qr_payments: bool
    can_record_sales: bool
    can_manage_shipments: bool
    can_fiscalize_returns: bool
    can_fiscalize_sales: bool
    can_manage_fiscal_settings: bool
    master_id: int | None
    email: str | None


@dataclass(frozen=True)
class CustomerPrincipal:
    id: int
    session_version: int
    is_active: bool
    is_verified: bool


BrowserPrincipal: TypeAlias = AdminPrincipal | CustomerPrincipal


@dataclass(frozen=True)
class BrowserAccessClaims:
    principal: BrowserPrincipal
    scope: str
    session_generation: str
    issued_at: datetime
    expires_at: datetime
    idle_expires_at: datetime
    absolute_expires_at: datetime


def issue_admin_access_token(
    user: AdminUser,
    *,
    master_id: int | None,
    session_generation: str,
    expires_at: datetime,
    idle_expires_at: datetime,
    absolute_expires_at: datetime,
    mfa_verified: bool,
) -> str:
    return _encode(
        subject=user.id,
        scope=ADMIN_BROWSER_SCOPE,
        session_generation=session_generation,
        session_version=session_version(user),
        expires_at=expires_at,
        idle_expires_at=idle_expires_at,
        absolute_expires_at=absolute_expires_at,
        principal_claims={
            "email": user.email,
            "is_active": user.is_active,
            "is_locked": user.is_locked,
            "mfa_verified": mfa_verified,
            "totp_required": (user.totp_required or user.totp_reenrollment_required)
            and (master_id is None or user.is_superuser),
            "is_superuser": user.is_superuser,
            "can_manage_admin_users": user.can_manage_admin_users,
            "permissions": {
                "can_post_inventory": user.can_post_inventory,
                "can_accept_qr_payments": user.can_accept_qr_payments,
                "can_record_sales": user.can_record_sales,
                "can_manage_shipments": user.can_manage_shipments,
                "can_fiscalize_returns": user.can_fiscalize_returns,
                "can_fiscalize_sales": user.can_fiscalize_sales,
                "can_manage_fiscal_settings": user.can_manage_fiscal_settings,
            },
            "master_id": master_id,
        },
    )


def issue_customer_access_token(
    customer: Customer,
    *,
    session_generation: str,
    expires_at: datetime,
    idle_expires_at: datetime,
    absolute_expires_at: datetime,
) -> str:
    return _encode(
        subject=customer.id,
        scope=CUSTOMER_BROWSER_SCOPE,
        session_generation=session_generation,
        session_version=session_version(customer),
        expires_at=expires_at,
        idle_expires_at=idle_expires_at,
        absolute_expires_at=absolute_expires_at,
        principal_claims={
            "is_active": customer.is_active,
            "is_verified": customer.phone_verified_at is not None,
        },
    )


def decode_browser_access_token(
    token: str,
    *,
    allow_expired: bool = False,
) -> BrowserAccessClaims:
    if not token or len(token) > 4096:
        raise InvalidTokenError("Invalid browser access token")
    payload = jwt.decode(
        token,
        settings.secret_key,
        algorithms=["HS256"],
        issuer=BROWSER_ACCESS_ISSUER,
        audience=BROWSER_ACCESS_AUDIENCE,
        options={
            "require": [
                "aud", "exp", "iat", "iss", "jti", "scope", "sub", "typ", "sv",
                "idle_exp", "absolute_exp", "is_active", "session_generation",
            ],
            "verify_exp": not allow_expired,
        },
    )
    if payload.get("typ") != BROWSER_ACCESS_TYPE or payload.get("is_active") is not True or payload.get("is_locked") is True:
        raise InvalidTokenError("Invalid browser access token")
    try:
        subject_id = int(payload["sub"])
        principal_version = payload["sv"]
        if subject_id < 1 or type(principal_version) is not int or principal_version < 0:
            raise ValueError
        issued_at = datetime.fromtimestamp(_numeric_date(payload["iat"]), UTC)
        expires_at = datetime.fromtimestamp(_numeric_date(payload["exp"]), UTC)
        idle_expires_at = datetime.fromtimestamp(_numeric_date(payload["idle_exp"]), UTC)
        absolute_expires_at = datetime.fromtimestamp(_numeric_date(payload["absolute_exp"]), UTC)
        session_generation = payload["session_generation"]
        if not isinstance(session_generation, str) or not re.fullmatch(r"[a-f0-9]{32}", session_generation):
            raise ValueError
        if not issued_at < expires_at <= idle_expires_at <= absolute_expires_at:
            raise ValueError
        scope = payload["scope"]
        if scope == ADMIN_BROWSER_SCOPE:
            permission_claims = payload["permissions"]
            required_permissions = {
                "can_post_inventory", "can_accept_qr_payments", "can_record_sales",
                "can_manage_shipments", "can_fiscalize_returns", "can_fiscalize_sales",
                "can_manage_fiscal_settings",
            }
            if not isinstance(permission_claims, dict) or set(permission_claims) != required_permissions:
                raise ValueError
            if any(type(value) is not bool for value in permission_claims.values()):
                raise ValueError
            is_superuser = payload["is_superuser"]
            is_locked = payload["is_locked"]
            mfa_verified = payload["mfa_verified"]
            totp_required = payload["totp_required"]
            can_manage_admin_users = payload["can_manage_admin_users"]
            master_id = payload["master_id"]
            email = payload.get("email")
            if (
                type(is_superuser) is not bool
                or type(is_locked) is not bool
                or type(mfa_verified) is not bool
                or type(totp_required) is not bool
                or type(can_manage_admin_users) is not bool
                or is_locked
                or (totp_required and not mfa_verified)
                or (master_id is not None and type(master_id) is not int)
                or (email is not None and (not isinstance(email, str) or not email.strip() or len(email) > 255))
            ):
                raise ValueError
            principal: BrowserPrincipal = AdminPrincipal(
                id=subject_id,
                session_version=principal_version,
                is_active=True,
                is_locked=is_locked,
                mfa_verified=mfa_verified,
                totp_required=totp_required,
                is_superuser=is_superuser,
                can_manage_admin_users=can_manage_admin_users,
                master_id=master_id,
                email=email,
                **permission_claims,
            )
        elif scope == CUSTOMER_BROWSER_SCOPE:
            verified = payload["is_verified"]
            if type(verified) is not bool:
                raise ValueError
            principal = CustomerPrincipal(
                id=subject_id,
                session_version=principal_version,
                is_active=True,
                is_verified=verified,
            )
        else:
            raise ValueError
    except (KeyError, TypeError, ValueError, OverflowError) as exc:
        raise InvalidTokenError("Invalid browser access token") from exc
    return BrowserAccessClaims(
        principal=principal,
        scope=scope,
        session_generation=session_generation,
        issued_at=issued_at,
        expires_at=expires_at,
        idle_expires_at=idle_expires_at,
        absolute_expires_at=absolute_expires_at,
    )


def _encode(
    *,
    subject: int,
    scope: str,
    session_version: int,
    session_generation: str,
    expires_at: datetime,
    idle_expires_at: datetime,
    absolute_expires_at: datetime,
    principal_claims: dict[str, object],
) -> str:
    now = datetime.now(UTC)
    payload = {
        "iss": BROWSER_ACCESS_ISSUER,
        "aud": BROWSER_ACCESS_AUDIENCE,
        "typ": BROWSER_ACCESS_TYPE,
        "scope": scope,
        "sub": str(subject),
        "sv": session_version,
        "session_generation": session_generation,
        "iat": int(now.timestamp()),
        "exp": int(expires_at.timestamp()),
        "idle_exp": int(idle_expires_at.timestamp()),
        "absolute_exp": int(absolute_expires_at.timestamp()),
        "jti": secrets.token_urlsafe(16),
        **principal_claims,
    }
    if expires_at <= now or expires_at > idle_expires_at or idle_expires_at > absolute_expires_at:
        raise ValueError("Invalid browser access token expiry")
    return jwt.encode(payload, settings.secret_key, algorithm="HS256")


def _numeric_date(value: object) -> float:
    if type(value) not in (int, float):
        raise ValueError
    return float(value)
