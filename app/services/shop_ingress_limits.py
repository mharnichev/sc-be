from __future__ import annotations

import hashlib
import hmac
import math
from secrets import randbelow
from datetime import timedelta
from ipaddress import IPv6Address, ip_address, ip_network
from typing import Literal

from fastapi import HTTPException, Request
from sqlalchemy import delete, func, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.config import settings
from app.core.tracing import TracedPool
from app.models.shop_ingress_limits import ShopIngressAdmission

# Admission commits independently even while authentication holds a business
# connection. A separate bounded pool avoids circular waits under saturation.
ingress_engine = create_async_engine(settings.sqlalchemy_database_uri, pool_size=2,
                                     poolclass=TracedPool, pool_logging_name="ingress",
                                     max_overflow=2, pool_timeout=3, pool_pre_ping=True, hide_parameters=True)
AsyncSessionLocal = async_sessionmaker(ingress_engine, expire_on_commit=False)

# The advisory lock must be acquired in a preceding statement so this snapshot
# includes the previous caller's commit. The count excludes rows deleted here.
_SEARCH_ADMISSION = text("""
    WITH stamp AS MATERIALIZED (
        SELECT clock_timestamp() AS admitted_at
    ), expired AS (
        DELETE FROM shop_ingress_admissions AS admission
        USING stamp
        WHERE admission.source_key = :source_key
          AND admission.action = :action
          AND admission.admitted_at <= stamp.admitted_at - (:window_seconds * interval '1 second')
    ), tally AS MATERIALIZED (
        SELECT count(*) AS admitted_count, min(admission.admitted_at) AS oldest_admission
        FROM shop_ingress_admissions AS admission
        CROSS JOIN stamp
        WHERE admission.source_key = :source_key
          AND admission.action = :action
          AND admission.admitted_at > stamp.admitted_at - (:window_seconds * interval '1 second')
    ), recorded AS (
        INSERT INTO shop_ingress_admissions (source_key, action, admitted_at)
        SELECT :source_key, :action, stamp.admitted_at
        FROM tally CROSS JOIN stamp
        WHERE tally.admitted_count < :limit
    )
    SELECT stamp.admitted_at, tally.admitted_count, tally.oldest_admission
    FROM stamp CROSS JOIN tally
""")


IngressAction = Literal['otp_send', 'otp_verify', 'checkout', 'feedback', 'review', 'profile', 'search', 'cart', 'reminder', 'reminder_email', 'balance_login', 'backoffice_auth', 'master_register']
# Per-subject cooldowns do not include the source: moving to another IP cannot reset them.
SUBJECT_BUDGETS = {'feedback': (1, 30), 'review': (1, 15), 'profile': (1, 1), 'cart': (60, 60)}


def _enabled() -> bool:
    return settings.app_env in {'production', 'staging'} or settings.shared_ingress_limits_enabled


async def _admit(action: IngressAction, identity: str, limit: int, window: int, *, session_factory=None, required: bool = False) -> None:
    """Commit admission independently of business rollback; serialize across workers."""
    if not required and not _enabled():
        return
    try:
        if limit < 1 or window < 1 or not settings.secret_key:
            raise ValueError('Invalid ingress configuration')
        key = hmac.new(settings.secret_key.encode(), identity.encode(), hashlib.sha256).hexdigest()
        lock_key = int.from_bytes(bytes.fromhex(key)[:8], 'big', signed=True)
        factory = session_factory if session_factory is not None else AsyncSessionLocal
        retry_after = None
        async with factory() as session:
            async with session.begin():
                await session.execute(select(func.pg_advisory_xact_lock(lock_key)))
                if action == "search":
                    now, count, oldest = (await session.execute(_SEARCH_ADMISSION, {
                        "source_key": key,
                        "action": action,
                        "window_seconds": window,
                        "limit": limit,
                    })).one()
                else:
                    now = await session.scalar(select(func.clock_timestamp()))
                    cutoff = now - timedelta(seconds=window)
                    same_key = (ShopIngressAdmission.source_key == key, ShopIngressAdmission.action == action)
                    await session.execute(delete(ShopIngressAdmission).where(
                        *same_key, ShopIngressAdmission.admitted_at <= cutoff,
                    ))
                    count, oldest = (await session.execute(select(
                        func.count(), func.min(ShopIngressAdmission.admitted_at),
                    ).where(*same_key))).one()
                    if count < limit:
                        session.add(ShopIngressAdmission(source_key=key, action=action, admitted_at=now))
                if count >= limit:
                    retry_after = max(1, math.ceil((oldest + timedelta(seconds=window) - now).total_seconds()))
                if action in {"backoffice_auth", "master_register", "search"} and randbelow(128) == 0:
                    # Retire buckets for sources and account names that never return.
                    retention = timedelta(seconds=settings.source_limit_window_seconds) if action == "search" else timedelta(minutes=15)
                    expired = select(ShopIngressAdmission.id).where(
                        ShopIngressAdmission.action == action,
                        ShopIngressAdmission.admitted_at <= now - retention,
                    ).order_by(ShopIngressAdmission.admitted_at).limit(512).with_for_update(skip_locked=True)
                    await session.execute(delete(ShopIngressAdmission).where(ShopIngressAdmission.id.in_(expired)))
    except Exception:
        raise HTTPException(status_code=503, detail={
            'code': 'ingress_unavailable', 'message': 'Request admission is temporarily unavailable',
        }) from None
    if retry_after is not None:
        raise HTTPException(status_code=429, detail={
            'code': 'ingress_limited', 'message': 'Too many requests',
        }, headers={'Retry-After': str(retry_after)})


async def admit_shop_ingress(request: Request, action: IngressAction, *, session_factory=None) -> None:
    """Use the ASGI peer, never client-supplied forwarding/visitor headers.

    Only trusted proxy middleware may rewrite request.client. Admission survives
    worker restarts. Expired rows are removed when the same bucket is reused.
    """
    # Exact detail reads have a distinct per-source window. Reuse the indexed
    # search admission query and keep the existing action constraint intact.
    if action == 'search' and request.scope.get('route') and request.scope['route'].name == 'get_product_by_slug':
        await _admit(action, f'shop-ingress:v1:product-detail:{_source(request)}',
                     settings.product_detail_source_limit, settings.source_limit_window_seconds,
                     session_factory=session_factory)
        return
    limits = {'otp_send': settings.otp_source_send_limit,
              'otp_verify': settings.otp_source_verify_limit,
              'checkout': settings.checkout_source_limit,
              'feedback': settings.feedback_source_limit,
              'review': settings.review_source_limit,
              'profile': settings.profile_source_limit,
              'search': settings.search_source_limit,
              'cart': settings.cart_source_limit,
              'reminder': settings.checkout_reminder_source_limit}
    await _admit(action, f'shop-ingress:v1:{action}:{_source(request)}', limits[action],
                 settings.source_limit_window_seconds, session_factory=session_factory)


async def admit_shop_subject(action: IngressAction, subject: str, *, session_factory=None) -> None:
    limit, window = SUBJECT_BUDGETS[action]
    await _admit(action, f'shop-subject:v1:{action}:{subject}', limit, window, session_factory=session_factory)


async def admit_checkout_reminder_email(email: str, *, payment=False, session_factory=None) -> None:
    # One newly requested reminder per address per day, across devices and IPs.
    # Checkpoint replays and same-address edits do not consume another admission.
    purpose = "order-payment-reminder-email" if payment else "checkout-reminder-email"
    await _admit("reminder_email", f"{purpose}:v1:" + email.lower(),
                 1, 86400, session_factory=session_factory)


async def admit_balance_login(request: Request, allowed_email: str | None) -> None:
    source = request.client.host if request.client and request.client.host else "unknown"
    await _admit("balance_login", f"shop-balance:source:{source}", 20, 60, required=True)
    if allowed_email is not None:
        await _admit("balance_login", f"shop-balance:account:{allowed_email}", 10, 60, required=True)


def _source(request: Request) -> str:
    return request.client.host if request.client and request.client.host else "unknown"


def _credential_source(request: Request) -> str:
    host = _source(request)
    try:
        address = ip_address(host)
    except ValueError:
        return host
    if isinstance(address, IPv6Address):
        if address.ipv4_mapped:
            return str(address.ipv4_mapped)
        return str(ip_network(f"{address}/64", strict=False))
    return str(address)


async def admit_backoffice_login(request: Request) -> None:
    await _admit("backoffice_auth", f"login:source:{_credential_source(request)}", 20, 60, required=True)


async def admit_backoffice_account(request: Request, email: str) -> None:
    normalized_email = email.lower()
    await _admit("backoffice_auth", f"login:pair:{_credential_source(request)}:{normalized_email}", 5, 60, required=True)
    # This account-scoped budget is shared across sources and is fail-closed.
    await _admit("backoffice_auth", f"login:account:{normalized_email}", 25, 60, required=True)


async def admit_backoffice_totp(email: str, *, session_factory=None) -> None:
    # A separate account-wide budget prevents distributed guessing of six-digit
    # authenticator codes after the password challenge has already succeeded.
    await _admit(
        "backoffice_auth",
        f"totp:account:{email.strip().lower()}",
        5,
        900,
        session_factory=session_factory,
        required=True,
    )


async def admit_backoffice_mfa_reset_email(request: Request, email: str) -> None:
    normalized_email = email.strip().lower()
    source = _credential_source(request)
    await _admit(
        "backoffice_auth",
        f"totp-reset-email:source:{source}",
        3,
        3600,
        required=True,
    )
    await _admit(
        "backoffice_auth",
        f"totp-reset-email:account:{normalized_email}",
        3,
        3600,
        required=True,
    )
    await _admit(
        "backoffice_auth",
        f"totp-reset-email-cooldown:account:{normalized_email}",
        1,
        60,
        required=True,
    )


async def admit_master_registration(request: Request) -> None:
    await _admit("master_register", f"registration:source:{_credential_source(request)}", 12, 60, required=True)


async def admit_registration_verification_source(request: Request) -> None:
    await _admit("master_register", f"registration:verify-source:{_credential_source(request)}", 30, 60,
                 required=True)


async def admit_registration_email(request: Request, email: str) -> None:
    await _admit("master_register", f"registration:email-source:{_credential_source(request)}:{email}", 3, 900,
                 required=True)
    await _admit("master_register", f"registration:email-send:{email}", 10, 900, required=True)


async def admit_registration_send(verification_key: str) -> None:
    await _admit("master_register", f"registration:handle-send:{verification_key}", 1, 60, required=True)


async def admit_registration_confirm(verification_key: str) -> None:
    await _admit("master_register", f"registration:handle-confirm:{verification_key}", 5, 900, required=True)
