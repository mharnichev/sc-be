from __future__ import annotations

import logging
from hashlib import sha256
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from typing import Final

from fastapi import HTTPException, status
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.exc import IntegrityError

from app.core.config import settings
from app.core.security import (
    generate_otp_code,
    hash_otp_code,
    verify_otp_code,
)
from app.models.customer import Customer
from app.models.account_session import AccountSession
from app.models.customer_otp_code import CustomerOtpCode
from app.models.booking import Booking
from app.models.order import Order
from app.models.messaging import MessageRecipient
from app.services.account_sessions import CUSTOMER_BROWSER
from app.services.sms import SmsService
from app.services.sms_queue import SmsQueuePending, use_sms_context
from app.utils.booking_identity import canonical_booking_phone, phone_aliases
from app.utils.customer_sessions import customer_token_allowed, issue_customer_token, session_version, token_hash

logger = logging.getLogger(__name__)

PHONE_ALLOWED_CHARS: Final[set[str]] = set("+0123456789() -")


@dataclass
class OtpRequestResult:
    expires_in_seconds: int
    retry_after_seconds: int
    sends_left_today: int
    debug_otp_code: str | None


@dataclass
class OtpVerifyResult:
    customer: Customer
    access_token: str
    is_new_customer: bool
    attempts_left_today: int


class CustomerAuthService:
    def __init__(self) -> None:
        self.sms_service = SmsService()

    def normalize_phone(self, phone: str) -> str:
        normalized = "".join(char for char in phone.strip() if char in PHONE_ALLOWED_CHARS)
        normalized = normalized.replace(" ", "").replace("-", "").replace("(", "").replace(")", "")
        if not normalized.startswith("+"):
            normalized = f"+{normalized}"
        digits = normalized.removeprefix("+")
        if not digits.isdigit() or len(digits) < 10 or len(digits) > 15:
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Invalid phone number")
        return normalized

    async def request_otp(self, session: AsyncSession, phone: str) -> OtpRequestResult:
        if settings.app_env in {"production", "staging"} and (
            settings.sms_provider != "smsclub" or not settings.sms_club_token
        ):
            raise HTTPException(status_code=503, detail={
                "code": "otp_delivery_unavailable", "message": "OTP delivery is unavailable",
            })
        normalized_phone = self.normalize_phone(phone)
        await self._lock_otp_phone(session, normalized_phone)
        now = datetime.now(UTC)
        day_start, day_end = self._day_bounds(now)

        sent_today = await self._sent_count_today(session, normalized_phone, day_start, day_end)
        if sent_today >= settings.otp_max_sends_per_day:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Daily OTP send limit reached for this phone number",
            )

        latest_code = await self._latest_otp(session, normalized_phone)
        if latest_code is not None:
            cooldown_end = latest_code.sent_at + timedelta(seconds=settings.otp_resend_interval_seconds)
            if cooldown_end > now:
                retry_after = int((cooldown_end - now).total_seconds())
                raise HTTPException(
                    status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                    detail=f"OTP already sent recently. Retry in {retry_after} seconds",
                )

        customer = (await session.execute(
            select(Customer)
            .where(Customer.phone.in_(phone_aliases(normalized_phone)))
            .order_by(Customer.phone != normalized_phone, Customer.id)
            .limit(1)
        )).scalar_one_or_none()
        can_send_otp = customer is None or customer.is_active
        code = generate_otp_code()
        otp_record = CustomerOtpCode(
            phone=normalized_phone,
            code_hash=hash_otp_code(normalized_phone, code),
            sent_at=now,
            expires_at=now + timedelta(minutes=settings.otp_code_ttl_minutes),
            verified_at=None if can_send_otp else now,
        )
        session.add(otp_record)
        await session.commit()

        # A caller timeout must not replace durable OTP work or reset priority.
        if can_send_otp:
            try:
                with use_sms_context(priority=0, idempotency_key=f"otp:{otp_record.id}", otp_record_id=otp_record.id):
                    await self.sms_service.send_otp_code(normalized_phone, code)
            except SmsQueuePending:
                logger.info("OTP remains queued", extra={"otp_record_id": otp_record.id})

        return OtpRequestResult(
            expires_in_seconds=settings.otp_code_ttl_minutes * 60,
            retry_after_seconds=settings.otp_resend_interval_seconds,
            sends_left_today=max(settings.otp_max_sends_per_day - sent_today - 1, 0),
            debug_otp_code=code if can_send_otp and settings.app_env in {"local", "development"} else None,
        )

    async def verify_otp(self, session: AsyncSession, phone: str, otp_code: str, *, commit: bool = True) -> OtpVerifyResult:
        normalized_phone = self.normalize_phone(phone)
        await self._lock_otp_phone(session, normalized_phone)
        latest_code = await self._latest_otp(session, normalized_phone, for_update=True)
        now = datetime.now(UTC)
        day_start, day_end = self._day_bounds(now)
        attempts_today = await self._attempts_count_today(session, normalized_phone, day_start, day_end)
        if attempts_today >= settings.otp_max_verify_attempts_per_day:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Daily OTP verification attempt limit reached for this phone number",
            )

        if latest_code is None or latest_code.verified_at is not None or latest_code.expires_at < now:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="OTP code is missing or expired")

        latest_code.attempts_count += 1
        latest_code.last_attempt_at = now
        attempts_left_today = max(settings.otp_max_verify_attempts_per_day - attempts_today - 1, 0)

        if not verify_otp_code(normalized_phone, otp_code, latest_code.code_hash):
            await session.commit()
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid OTP code")

        latest_code.verified_at = now
        await self._lock_phone_identity(session, normalized_phone)
        # Preserve an exact account match; legacy local/international aliases
        # can otherwise create a second account after a canonical booking.
        result = await session.execute(
            select(Customer).where(Customer.phone.in_(phone_aliases(normalized_phone)))
            .order_by(Customer.phone != normalized_phone, Customer.id).limit(1)
            .with_for_update().execution_options(populate_existing=True)
        )
        customer = result.scalar_one_or_none()
        is_new_customer = False

        if customer is None:
            customer = Customer(phone=normalized_phone, is_active=True, phone_verified_at=now, last_login_at=now)
            session.add(customer)
            await session.flush()
            is_new_customer = True
        else:
            if not customer.is_active:
                # Consume the valid code while refusing authentication so it
                # cannot be replayed after an administrator reactivates the account.
                await session.commit()
                raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Could not validate credentials")
            customer.phone_verified_at = now
            customer.last_login_at = now

        access_token = self.issue_access_token(customer)
        if commit:
            await session.commit()
        else:
            await session.flush()
        await session.refresh(customer)

        return OtpVerifyResult(
            customer=customer,
            access_token=access_token,
            is_new_customer=is_new_customer,
            attempts_left_today=attempts_left_today,
        )

    async def _lock_otp_phone(self, session: AsyncSession, phone: str) -> None:
        """Share the OTP lock with verification and SMS dispatch workers.

        Keep this legacy key format in sync with SmsQueueService. Deploy this
        change through the paired, drained backend/reminder-worker cutover;
        mixed old/new workers can still issue OTPs after an account change.
        """
        bind = getattr(session, "bind", None)
        if bind is not None and bind.dialect.name == "postgresql":
            await session.execute(select(func.pg_advisory_xact_lock(
                func.hashtextextended(f"customer-otp-verify:{phone}", 0),
            )))

    async def _lock_customer_auth_phones(self, session: AsyncSession, phones: list[str]) -> set[str]:
        aliases = {
            alias
            for phone in phones
            for alias in phone_aliases(self.normalize_phone(phone))
        }
        # All customer auth mutations follow OTP aliases → booking identities
        # → OTP rows → Customer row. Keep the legacy OTP key; SMS workers and
        # older app code already use it.
        for alias in sorted(aliases):
            await self._lock_otp_phone(session, alias)
        for identity in sorted({canonical_booking_phone(alias) for alias in aliases}):
            await self._lock_phone_identity(session, identity)
        return aliases

    async def _customer_phone_snapshot(self, session: AsyncSession, customer_id: int) -> str:
        phone = await session.scalar(select(Customer.phone).where(Customer.id == customer_id))
        if phone is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Customer not found")
        return self.normalize_phone(phone)

    async def _lock_customer_after_auth_phones(
        self,
        session: AsyncSession,
        customer_id: int,
        expected_phone: str,
    ) -> Customer:
        customer = await session.scalar(
            select(Customer).where(Customer.id == customer_id).with_for_update()
            .execution_options(populate_existing=True)
        )
        if customer is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Customer not found")
        if self.normalize_phone(customer.phone) != expected_phone:
            raise HTTPException(status_code=409, detail="Customer phone changed; retry the operation")
        return customer

    async def _invalidate_pending_otps(
        self,
        session: AsyncSession,
        aliases: set[str],
        now: datetime,
    ) -> None:
        if aliases:
            await session.execute(
                update(CustomerOtpCode)
                .where(CustomerOtpCode.phone.in_(aliases), CustomerOtpCode.verified_at.is_(None))
                .values(verified_at=now)
                .execution_options(synchronize_session=False)
            )

    async def _lock_phone_identity(self, session: AsyncSession, phone: str) -> None:
        bind = getattr(session, "bind", None)
        if bind is not None and bind.dialect.name == "postgresql":
            identity = f"booking-phone:{canonical_booking_phone(phone)}"
            key = int.from_bytes(sha256(identity.encode()).digest()[:8], "big", signed=True)
            await session.execute(select(func.pg_advisory_xact_lock(key)))

    async def request_phone_change(self, session: AsyncSession, customer: Customer, phone: str) -> OtpRequestResult:
        target = canonical_booking_phone(self.normalize_phone(phone))
        if target == canonical_booking_phone(customer.phone):
            raise HTTPException(status_code=409, detail="The new phone must differ from the current phone")
        await self._validate_phone_change_target(session, customer.id, target)
        return await self.request_otp(session, target)

    async def _validate_phone_change_target(self, session: AsyncSession, customer_id: int, target: str) -> None:
        other = (await session.execute(select(Customer.id).where(
            Customer.phone.in_(phone_aliases(target)), Customer.id != customer_id,
        ).limit(1))).scalar_one_or_none()
        if other is not None:
            raise HTTPException(status_code=409, detail="Phone is already associated with another customer")

    async def confirm_phone_change(
        self, session: AsyncSession, customer: Customer, phone: str, otp_code: str,
        current_token: str | None, *, browser_session: AccountSession | None = None,
    ) -> Customer:
        target = canonical_booking_phone(self.normalize_phone(phone))
        expected_phone = await self._customer_phone_snapshot(session, customer.id)
        aliases = await self._lock_customer_auth_phones(session, [expected_phone, target])
        latest = await self._latest_otp(session, target, for_update=True)
        customer = await self._lock_customer_after_auth_phones(session, customer.id, expected_phone)
        if customer is None or not customer.is_active:
            raise HTTPException(status_code=401, detail="Could not validate credentials")
        if browser_session is not None:
            browser_session = await session.scalar(select(AccountSession).where(
                AccountSession.token_hash == browser_session.token_hash,
                AccountSession.kind == CUSTOMER_BROWSER,
                AccountSession.customer_id == customer.id,
                AccountSession.principal_version == session_version(customer),
                AccountSession.expires_at > datetime.now(UTC),
            ).with_for_update().execution_options(populate_existing=True))
            if browser_session is None:
                raise HTTPException(status_code=401, detail="Could not validate credentials")
        elif not current_token or not customer_token_allowed(customer, current_token):
            raise HTTPException(status_code=401, detail="Could not validate credentials")
        if target == canonical_booking_phone(customer.phone):
            raise HTTPException(status_code=409, detail="The new phone must differ from the current phone")
        await self._validate_phone_change_target(session, customer.id, target)
        now = datetime.now(UTC)
        day_start, day_end = self._day_bounds(now)
        attempts = await self._attempts_count_today(session, target, day_start, day_end)
        if attempts >= settings.otp_max_verify_attempts_per_day:
            raise HTTPException(status_code=429, detail="Daily OTP verification attempt limit reached for this phone number")
        if latest is None or latest.verified_at is not None or latest.expires_at <= now:
            raise HTTPException(status_code=400, detail="OTP code is missing or expired")
        latest.attempts_count += 1
        latest.last_attempt_at = now
        if not verify_otp_code(target, otp_code, latest.code_hash):
            await session.commit()
            raise HTTPException(status_code=400, detail="Invalid OTP code")
        await self._invalidate_pending_otps(session, aliases, now)
        latest.verified_at = now
        customer.phone = target
        customer.phone_verified_at = now
        customer.session_version = session_version(customer) + 1
        if browser_session is not None:
            browser_session.principal_version = customer.session_version
            customer.retained_access_token_hash = None
        else:
            customer.retained_access_token_hash = token_hash(current_token)
        try:
            await session.commit()
        except IntegrityError as exc:
            await session.rollback()
            cause = getattr(exc.orig, "__cause__", None)
            if getattr(exc.orig, "sqlstate", None) == "23505" and getattr(cause, "constraint_name", None) == "uq_customers_phone":
                raise HTTPException(status_code=409, detail="Phone is already associated with another customer") from exc
            raise
        await session.refresh(customer)
        return customer

    async def update_customer(
        self,
        session: AsyncSession,
        customer: Customer,
        data: dict,
    ) -> Customer:
        data = dict(data)
        if "phone" in data and data["phone"] is None:
            raise HTTPException(status_code=422, detail="Phone must not be null")
        phone = data.get("phone")
        if phone:
            data["phone"] = self.normalize_phone(phone)
        auth_state_change_requested = "phone" in data or ("is_active" in data and data["is_active"] is not None)
        if auth_state_change_requested:
            expected_phone = await self._customer_phone_snapshot(session, customer.id)
            auth_phones = [expected_phone]
            if phone:
                auth_phones.append(data["phone"])
            aliases = await self._lock_customer_auth_phones(session, auth_phones)
            customer = await self._lock_customer_after_auth_phones(session, customer.id, expected_phone)
            phone_changed = bool(phone and data["phone"] != customer.phone)
            active_changed = (
                "is_active" in data
                and data["is_active"] is not None
                and data["is_active"] != customer.is_active
            )
            if phone_changed or active_changed:
                await self._invalidate_pending_otps(session, aliases, datetime.now(UTC))
            if phone_changed:
                customer.phone_verified_at = None
            if phone_changed or active_changed:
                customer.session_version = session_version(customer) + 1
                customer.retained_access_token_hash = None

        await self._validate_unique_fields(session, data, exclude_customer_id=customer.id)

        for key, value in data.items():
            setattr(customer, key, value)

        await session.commit()
        await session.refresh(customer)
        return customer

    async def create_customer(self, session: AsyncSession, data: dict) -> Customer:
        data["phone"] = self.normalize_phone(data["phone"])
        aliases = await self._lock_customer_auth_phones(session, [data["phone"]])
        await self._validate_phone_change_target(session, -1, data["phone"])
        await self._validate_unique_fields(session, data)

        customer = Customer(**data)
        session.add(customer)
        if data.get("is_active", True) is False:
            await self._invalidate_pending_otps(session, aliases, datetime.now(UTC))
        await session.commit()
        await session.refresh(customer)
        return customer

    async def delete_customer(self, session: AsyncSession, customer: Customer) -> None:
        # Serialize history inspection with new FK references from snapshots.
        # Otherwise a concurrent recipient insert could be erased by CASCADE.
        expected_phone = await self._customer_phone_snapshot(session, customer.id)
        aliases = await self._lock_customer_auth_phones(session, [expected_phone])
        customer = await self._lock_customer_after_auth_phones(session, customer.id, expected_phone)
        await self._invalidate_pending_otps(session, aliases, datetime.now(UTC))
        order_count = (
            await session.execute(select(func.count()).select_from(Order).where(Order.customer_id == customer.id))
        ).scalar_one()
        booking_count = (
            await session.execute(
                select(func.count()).select_from(Booking).where(Booking.customer_id == customer.id)
                .execution_options(include_archived_bookings=True)
            )
        ).scalar_one()
        has_campaign_history = await session.scalar(
            select(MessageRecipient.id).where(
                MessageRecipient.customer_id == customer.id,
                MessageRecipient.run_id.is_not(None),
            ).limit(1)
        )
        if order_count or booking_count or has_campaign_history is not None:
            customer.is_active = False
            customer.session_version = session_version(customer) + 1
            customer.retained_access_token_hash = None
            await session.commit()
            return

        await session.delete(customer)
        await session.commit()

    async def _validate_unique_fields(
        self,
        session: AsyncSession,
        data: dict,
        *,
        exclude_customer_id: int | None = None,
    ) -> None:
        email = data.get("email")
        if email:
            stmt = select(Customer).where(Customer.email == email)
            if exclude_customer_id is not None:
                stmt = stmt.where(Customer.id != exclude_customer_id)
            result = await session.execute(stmt)
            existing = result.scalar_one_or_none()
            if existing:
                raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Email is already in use")
        phone = data.get("phone")
        if phone:
            stmt = select(Customer).where(Customer.phone == phone)
            if exclude_customer_id is not None:
                stmt = stmt.where(Customer.id != exclude_customer_id)
            result = await session.execute(stmt)
            existing = result.scalar_one_or_none()
            if existing:
                raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Phone is already in use")

    def issue_access_token(self, customer: Customer) -> str:
        return issue_customer_token(customer)

    async def _sent_count_today(
        self,
        session: AsyncSession,
        phone: str,
        day_start: datetime,
        day_end: datetime,
    ) -> int:
        stmt = select(func.count()).select_from(CustomerOtpCode).where(
            CustomerOtpCode.phone == phone,
            CustomerOtpCode.sent_at >= day_start,
            CustomerOtpCode.sent_at < day_end,
        )
        return int((await session.execute(stmt)).scalar_one())

    async def _attempts_count_today(
        self,
        session: AsyncSession,
        phone: str,
        day_start: datetime,
        day_end: datetime,
    ) -> int:
        stmt = select(func.coalesce(func.sum(CustomerOtpCode.attempts_count), 0)).where(
            CustomerOtpCode.phone == phone,
            CustomerOtpCode.sent_at >= day_start,
            CustomerOtpCode.sent_at < day_end,
        )
        return int((await session.execute(stmt)).scalar_one())

    async def _latest_otp(
        self, session: AsyncSession, phone: str, *, for_update: bool = False,
    ) -> CustomerOtpCode | None:
        stmt = (
            select(CustomerOtpCode)
            .where(CustomerOtpCode.phone == phone)
            .order_by(CustomerOtpCode.sent_at.desc(), CustomerOtpCode.id.desc())
            .limit(1)
        )
        if for_update:
            stmt = stmt.with_for_update().execution_options(populate_existing=True)
        result = await session.execute(stmt)
        return result.scalar_one_or_none()

    def _day_bounds(self, now: datetime) -> tuple[datetime, datetime]:
        day_start = datetime.combine(now.date(), time.min, tzinfo=UTC)
        day_end = day_start + timedelta(days=1)
        return day_start, day_end
