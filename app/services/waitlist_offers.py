from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta

from fastapi import HTTPException, status
from sqlalchemy import func, or_, select
from sqlalchemy.exc import MultipleResultsFound
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.job_metrics import job_iteration, job_stage, record_items
from app.core.config import settings
from app.core.database import AsyncSessionLocal
from app.models.booking import (
    BarberService,
    Booking,
    BookingServiceItem,
    BookingSource,
    BookingStatus,
    Master,
)
from app.models.booking_recovery import BookingRecoveryEventType
from app.models.messaging import (
    Campaign,
    CampaignStatus,
    ClientCommunicationPreference,
    ConsentStatus,
    MessageChannel,
    MessageDeliveryStatus,
    MessageLog,
    MessageRecipient,
)
from app.models.waitlist import WaitlistOffer, WaitlistOfferStatus, WaitlistRequest, WaitlistStatus
from app.services.booking import KYIV_TZ, BookingServiceLayer
from app.services.booking_recovery_analytics import booking_recovery_analytics_service
from app.services.messaging import MessagingService
from app.services.sms import SmsDeliveryStatus, SmsService


logger = logging.getLogger(__name__)
WAITLIST_OFFER_SMS_LOCATION_KEY = "sms_waitlist_offer"
ACTIVE_HOLD_STATUSES = (WaitlistOfferStatus.sent, WaitlistOfferStatus.delivered)
OPEN_OFFER_STATUSES = (WaitlistOfferStatus.pending, *ACTIVE_HOLD_STATUSES)


@dataclass(frozen=True)
class FreedBookingSlot:
    master_id: int
    start_at: datetime
    end_at: datetime
    source_booking_id: int | None = None
    source_master_id: int | None = None


class WaitlistOfferService:
    """Matches, offers, holds and atomically claims a newly free booking slot."""

    def __init__(
        self,
        *,
        hold_minutes: int | None = None,
        sms_service: SmsService | None = None,
    ) -> None:
        self.hold_minutes = hold_minutes or settings.waitlist_offer_hold_minutes
        self.sms_service = sms_service or SmsService()
        self.booking_service = BookingServiceLayer()

    @staticmethod
    def _hash(token: str) -> str:
        return hmac.new(
            settings.secret_key.encode("utf-8"),
            token.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()

    @staticmethod
    def _now() -> datetime:
        return datetime.now(KYIV_TZ)

    @staticmethod
    def _booking_link(token: str, booking_link_base: str | None = None) -> str:
        if booking_link_base:
            base = booking_link_base.rstrip("/")
        else:
            base = f"{settings.public_site_url.rstrip('/')}{settings.waitlist_offer_public_path}"
        return f"{base}#{token}"

    @staticmethod
    def _in_time_preference(
        request: WaitlistRequest,
        start_at: datetime,
        end_at: datetime | None = None,
    ) -> bool:
        local = start_at.astimezone(KYIV_TZ).timetz().replace(tzinfo=None)
        local_end = (
            end_at.astimezone(KYIV_TZ).timetz().replace(tzinfo=None)
            if end_at is not None
            else local
        )
        return not (
            (request.preferred_time_from and local < request.preferred_time_from)
            or (request.preferred_time_to and local_end > request.preferred_time_to)
        )

    @staticmethod
    def _in_date_range(request: WaitlistRequest, start_at: datetime) -> bool:
        day = start_at.astimezone(KYIV_TZ).date()
        date_from = request.acceptable_date_from or request.desired_date
        date_to = request.acceptable_date_to or request.desired_date
        return date_from <= day <= date_to

    @staticmethod
    def _scheduled_send_at(now: datetime) -> datetime:
        return MessagingService.adjust_for_quiet_hours(
            now,
            quiet_from=settings.waitlist_quiet_hours_from,
            quiet_to=settings.waitlist_quiet_hours_to,
        )

    @staticmethod
    def _communication_allowed(
        request: WaitlistRequest,
        preference: ClientCommunicationPreference | None,
    ) -> bool:
        if not request.notification_consent:
            return False
        if preference is None:
            return True
        return not (
            preference.do_not_contact
            or preference.blacklisted_at is not None
            or preference.transactional_consent == ConsentStatus.opted_out
        )

    def _matching_services(
        self,
        master: Master,
        requested_services: list[BarberService],
    ) -> list[BarberService] | None:
        active = [item for item in master.services if self.booking_service.is_active_service(item)]
        matched: list[BarberService] = []
        for source in requested_services:
            target = next((item for item in active if item.id == source.id), None)
            if target is None and source.base_service_id is not None:
                target = next(
                    (item for item in active if item.base_service_id == source.base_service_id),
                    None,
                )
            if target is None and source.base_service_id is None:
                source_key = self.booking_service.custom_service_key(source)
                target = next(
                    (
                        item
                        for item in active
                        if item.base_service_id is None
                        and self.booking_service.custom_service_key(item) == source_key
                    ),
                    None,
                )
            if target is None or any(item.id == target.id for item in matched):
                return None
            matched.append(target)
        return matched

    async def expire_holds(
        self,
        session: AsyncSession,
        *,
        now: datetime | None = None,
    ) -> list[WaitlistOffer]:
        now = now or self._now()
        # Locate due pairs without locking offers ahead of their requests.
        # Customer cancellation and claiming acquire request, then offer.
        candidates = (
            await session.execute(
                select(WaitlistOffer.id, WaitlistOffer.request_id).where(
                    WaitlistOffer.status.in_(ACTIVE_HOLD_STATUSES),
                    WaitlistOffer.expires_at <= now,
                )
            )
        ).all()
        offers: list[WaitlistOffer] = []
        for candidate in candidates:
            request = await session.get(
                WaitlistRequest,
                candidate.request_id,
                with_for_update={"skip_locked": True, "key_share": True},
                populate_existing=True,
            )
            if request is None:
                continue
            offer = await session.get(
                WaitlistOffer,
                candidate.id,
                with_for_update={"skip_locked": True},
                populate_existing=True,
            )
            # The unlocked candidate can have changed while another writer
            # owned the pair. Refreshed rows are authoritative after locking.
            if (
                offer is None
                or offer.request_id != request.id
                or offer.status not in ACTIVE_HOLD_STATUSES
                or offer.expires_at > now
            ):
                continue
            offer.status = WaitlistOfferStatus.expired
            offer.closed_at = now
            offer.close_reason = "hold_expired"
            if request.status == WaitlistStatus.offered:
                request.status = WaitlistStatus.active
                request.offered_at = None
            await booking_recovery_analytics_service.record(
                session,
                event_type=BookingRecoveryEventType.waitlist_offer_expired,
                event_key=f"waitlist-offer-expired:{offer.id}",
                master_id=offer.master_id,
                waitlist_request_id=offer.request_id,
                waitlist_offer_id=offer.id,
                source_booking_id=offer.source_booking_id,
                occurred_at=now,
            )
            offers.append(offer)
        if offers:
            await session.flush()
        return offers

    async def _compatible_public_masters(
        self,
        session: AsyncSession,
        target_master_id: int,
    ) -> dict[int, Master]:
        masters = list(
            (
                await session.execute(
                    select(Master).where(Master.is_active.is_(True))
                )
            ).scalars()
        )
        masters_by_id = {item.id: item for item in masters}
        compatible: dict[int, Master] = {}
        for source_master_id, source_master in masters_by_id.items():
            if not source_master.is_active or not source_master.show_on_master_block:
                continue
            current_master_id = source_master_id
            visited: set[int] = set()
            while current_master_id not in visited:
                visited.add(current_master_id)
                current_master = masters_by_id.get(current_master_id)
                if current_master is None:
                    break
                redirect_master_id = current_master.booking_redirect_master_id
                if redirect_master_id is None:
                    if current_master_id == target_master_id:
                        compatible[source_master_id] = source_master
                    break
                current_master_id = redirect_master_id
        return compatible

    async def _public_offer_master(
        self,
        session: AsyncSession,
        *,
        request: WaitlistRequest,
        offer: WaitlistOffer,
    ) -> Master | None:
        public_master_id = request.preferred_master_id or offer.source_master_id or offer.master_id
        compatible = await self._compatible_public_masters(session, offer.master_id)
        return compatible.get(public_master_id)

    async def _eligible_requests(
        self,
        session: AsyncSession,
        master: Master,
        source_master_id: int,
        start_at: datetime,
        end_at: datetime,
    ) -> list[tuple[WaitlistRequest, list[BarberService]]]:
        now = self._now()
        compatible_public_masters = await self._compatible_public_masters(session, master.id)
        compatible_master_ids = set(compatible_public_masters)
        source_is_public = source_master_id in compatible_master_ids
        rows = list(
            (
                await session.execute(
                    select(WaitlistRequest)
                    .options(
                        selectinload(WaitlistRequest.services),
                        selectinload(WaitlistRequest.customer),
                    )
                    .where(
                        WaitlistRequest.status == WaitlistStatus.active,
                        WaitlistRequest.expires_at > now,
                        WaitlistRequest.notification_consent.is_(True),
                        WaitlistRequest.duration_minutes
                        == int((end_at - start_at).total_seconds() // 60),
                        or_(
                            WaitlistRequest.preferred_master_id.is_(None),
                            WaitlistRequest.preferred_master_id.in_(compatible_master_ids),
                        ),
                        func.coalesce(
                            WaitlistRequest.acceptable_date_from,
                            WaitlistRequest.desired_date,
                        )
                        <= start_at.astimezone(KYIV_TZ).date(),
                        func.coalesce(
                            WaitlistRequest.acceptable_date_to,
                            WaitlistRequest.desired_date,
                        )
                        >= start_at.astimezone(KYIV_TZ).date(),
                    )
                    .order_by(WaitlistRequest.created_at.asc(), WaitlistRequest.id.asc())
                    .with_for_update(skip_locked=True)
                )
            ).scalars()
        )
        eligible: list[tuple[WaitlistRequest, list[BarberService]]] = []
        frequency_cutoff = now - timedelta(minutes=settings.waitlist_offer_frequency_minutes)
        for request in rows:
            if not request.notification_consent:
                continue
            preferred_master_id = request.preferred_master_id
            if preferred_master_id is not None and preferred_master_id not in compatible_master_ids:
                continue
            if preferred_master_id is None and not source_is_public:
                continue
            if request.duration_minutes != int((end_at - start_at).total_seconds() // 60):
                continue
            if not self._in_date_range(request, start_at) or not self._in_time_preference(
                request,
                start_at,
                end_at,
            ):
                continue
            matched_services = self._matching_services(master, list(request.services))
            if not matched_services:
                continue
            preference = (
                await session.execute(
                    select(ClientCommunicationPreference).where(
                        ClientCommunicationPreference.customer_id == request.customer_id
                    )
                )
            ).scalar_one_or_none()
            if not self._communication_allowed(request, preference):
                continue
            conflicting = (
                await session.execute(
                    select(Booking.id)
                    .where(
                        Booking.customer_id == request.customer_id,
                        Booking.status == BookingStatus.confirmed,
                        Booking.start_at < end_at,
                        Booking.end_at > start_at,
                    )
                    .limit(1)
                )
            ).scalar_one_or_none()
            if conflicting is not None:
                continue
            previously_offered = (
                await session.execute(
                    select(WaitlistOffer.id)
                    .where(
                        WaitlistOffer.request_id == request.id,
                        WaitlistOffer.master_id == master.id,
                        WaitlistOffer.start_at == start_at,
                    )
                    .limit(1)
                )
            ).scalar_one_or_none()
            if previously_offered is not None:
                continue
            if settings.waitlist_offer_frequency_minutes:
                recent_offer = (
                    await session.execute(
                        select(WaitlistOffer.id)
                        .join(WaitlistRequest, WaitlistRequest.id == WaitlistOffer.request_id)
                        .where(
                            WaitlistRequest.customer_id == request.customer_id,
                            WaitlistOffer.sent_at >= frequency_cutoff,
                        )
                        .limit(1)
                    )
                ).scalar_one_or_none()
                if recent_offer is not None:
                    continue
            eligible.append((request, matched_services))
        day = start_at.astimezone(KYIV_TZ).date()
        return sorted(
            eligible,
            key=lambda item: (
                0
                if item[0].preferred_master_id == source_master_id
                else 1,
                item[0].desired_date != day,
                not self._in_time_preference(item[0], start_at),
                item[0].created_at,
                item[0].id,
            ),
        )

    async def _send_offer(
        self,
        session: AsyncSession,
        offer: WaitlistOffer,
        token: str,
        *,
        booking_link_base: str | None = None,
    ) -> bool:
        request = (
            await session.execute(
                select(WaitlistRequest)
                .options(selectinload(WaitlistRequest.customer))
                .where(WaitlistRequest.id == offer.request_id)
            )
        ).scalar_one_or_none()
        if request is None:
            return False
        public_master = await self._public_offer_master(
            session,
            request=request,
            offer=offer,
        )
        if public_master is None:
            now = self._now()
            offer.status = WaitlistOfferStatus.cancelled
            offer.closed_at = now
            offer.close_reason = "public_master_no_longer_available"
            if request.status == WaitlistStatus.offered:
                request.status = WaitlistStatus.active
                request.offered_at = None
            await session.commit()
            return False
        customer = request.customer
        booking_link = self._booking_link(token, booking_link_base)
        body = settings.waitlist_offer_sms_template.format(
            master_name=public_master.full_name_uk,
            appointment_date=offer.start_at.astimezone(KYIV_TZ).strftime("%d.%m.%Y"),
            appointment_time=offer.start_at.astimezone(KYIV_TZ).strftime("%H:%M"),
            hold_minutes=self.hold_minutes,
            booking_link=booking_link,
        )
        now = self._now()
        if settings.sms_provider == "smsclub":
            # Persist the offer token and its queued message atomically. The
            # provider worker projects acceptance independently after restart.
            offer.expires_at = now + timedelta(minutes=self.hold_minutes)
            payload = {"phone": [self.sms_service._smsclub_phone(customer.phone)], "message": body,
                       "src_addr": settings.sms_sender_name or "Soul Cuts", "lifetime": self.hold_minutes}
            self.sms_service.validate_message_body(body)
            await self.sms_service._get_queue().enqueue(
                "send", payload, priority=10, idempotency_key=f"waitlist-offer:{offer.id}:sms",
                expires_at=offer.expires_at, external_session=session,
                context={"waitlist_offer_id": offer.id, "customer_id": customer.id,
                         "safe_body": body.replace(booking_link, "[secure-link]")},
            )
            await session.commit()
            return False
        try:
            result = await self.sms_service.send_message(
                customer.phone,
                body,
                lifetime_minutes=self.hold_minutes,
                sensitive=True,
            )
        except Exception:
            offer.status = WaitlistOfferStatus.cancelled
            offer.closed_at = now
            offer.close_reason = "sms_send_failed"
            request.status = WaitlistStatus.active
            request.offered_at = None
            await session.commit()
            logger.exception("Waitlist offer SMS failed", extra={"offer_id": offer.id})
            return False
        offer.status = WaitlistOfferStatus.sent
        offer.sent_at = now
        offer.expires_at = now + timedelta(minutes=self.hold_minutes)
        offer.provider_message_id = result.provider_message_id
        await self._record_offer_message(
            session,
            offer=offer,
            request=request,
            body=body,
            booking_link=booking_link,
            provider_message_id=result.provider_message_id,
        )
        request.status = WaitlistStatus.offered
        request.offered_at = now
        await booking_recovery_analytics_service.record(
            session,
            event_type=BookingRecoveryEventType.waitlist_offer_sent,
            event_key=f"waitlist-offer-sent:{offer.id}",
            master_id=offer.master_id,
            waitlist_request_id=offer.request_id,
            waitlist_offer_id=offer.id,
            source_booking_id=offer.source_booking_id,
            occurred_at=now,
        )
        # The stub provider is synchronous. Real SMS delivery is reconciled by
        # sync_delivery_statuses using the provider message ID.
        if result.provider_message_id is None:
            offer.status = WaitlistOfferStatus.delivered
            offer.delivered_at = now
            await booking_recovery_analytics_service.record(
                session,
                event_type=BookingRecoveryEventType.waitlist_offer_delivered,
                event_key=f"waitlist-offer-delivered:{offer.id}",
                master_id=offer.master_id,
                waitlist_request_id=offer.request_id,
                waitlist_offer_id=offer.id,
                source_booking_id=offer.source_booking_id,
                occurred_at=now,
            )
        await session.commit()
        return True

    async def _record_offer_message(
        self,
        session: AsyncSession,
        *,
        offer: WaitlistOffer,
        request: WaitlistRequest,
        body: str,
        booking_link: str,
        provider_message_id: str | None,
    ) -> None:
        """Expose delivery in Messages without persisting the offer fragment token."""
        campaign = (
            await session.execute(
                select(Campaign).where(
                    Campaign.location_key == WAITLIST_OFFER_SMS_LOCATION_KEY,
                    Campaign.status == CampaignStatus.active,
                    Campaign.channel == MessageChannel.sms,
                )
            )
        ).scalar_one_or_none()
        if campaign is None:
            logger.error("Waitlist offer SMS campaign is missing", extra={"offer_id": offer.id})
            return
        key = f"waitlist-offer:{offer.id}"
        existing = (
            await session.execute(select(MessageRecipient.id).where(MessageRecipient.idempotency_key == key))
        ).scalar_one_or_none()
        if existing is not None:
            return
        # The raw fragment is sent to SMS provider only; backoffice sees an
        # auditable, redacted body.
        safe_body = body.replace(booking_link, "[secure-link]")
        if booking_link in safe_body:  # defensive: do not turn a config typo into a token leak
            raise RuntimeError("Refusing to persist a waitlist offer SMS capability")
        recipient = MessageRecipient(
            campaign_id=campaign.id,
            customer_id=request.customer_id,
            waitlist_request_id=request.id,
            waitlist_offer_id=offer.id,
            channel=MessageChannel.sms,
            status=MessageDeliveryStatus.sent if provider_message_id is not None else MessageDeliveryStatus.delivered,
            idempotency_key=key,
            rendered_message=safe_body,
            sent_at=self._now(),
            delivered_at=self._now() if provider_message_id is None else None,
            provider_message_id=provider_message_id,
        )
        session.add(recipient)
        await session.flush()
        session.add(
            MessageLog(
                campaign_id=campaign.id,
                recipient_id=recipient.id,
                customer_id=request.customer_id,
                waitlist_request_id=request.id,
                waitlist_offer_id=offer.id,
                channel=MessageChannel.sms,
                status=recipient.status,
                provider_response={"accepted": True, "provider_message_id": provider_message_id},
            )
        )

    async def offer_slot(
        self,
        session: AsyncSession,
        *,
        master_id: int,
        start_at: datetime,
        end_at: datetime,
        source_booking_id: int | None = None,
        source_master_id: int | None = None,
        booking_link_base: str | None = None,
    ) -> WaitlistOffer | None:
        """Select exactly one candidate under the same master lock used by booking."""
        start_at = self.booking_service.normalize_datetime(start_at)
        end_at = self.booking_service.normalize_datetime(end_at)
        if start_at <= self._now() + timedelta(minutes=self.hold_minutes):
            return None
        master = await self.booking_service.get_active_master_with_services(
            session,
            master_id,
            for_update=True,
        )
        source_master_id = source_master_id or master.id
        held = (
            await session.execute(
                select(WaitlistOffer.id)
                .where(
                    WaitlistOffer.master_id == master.id,
                    WaitlistOffer.start_at == start_at,
                    WaitlistOffer.end_at == end_at,
                    WaitlistOffer.status.in_(OPEN_OFFER_STATUSES),
                )
                .limit(1)
            )
        ).scalar_one_or_none()
        if held is not None:
            await session.commit()
            return None
        try:
            await self.booking_service.ensure_booking_within_availability(session, master.id, start_at, end_at)
            await self.booking_service.ensure_slot_available(session, master.id, start_at, end_at)
        except HTTPException as exc:
            if exc.status_code != status.HTTP_409_CONFLICT:
                raise
            # Freed-slot snapshots are hints: a booking, block or another hold
            # may win before this post-commit transaction acquires the master.
            # No candidate or message has been changed at this point.
            await session.rollback()
            return None
        candidates = await self._eligible_requests(
            session,
            master,
            source_master_id,
            start_at,
            end_at,
        )
        if not candidates:
            await session.commit()
            return None
        request, _matched_services = candidates[0]
        token = secrets.token_urlsafe(32)
        now = self._now()
        scheduled_at = self._scheduled_send_at(now)
        offer = WaitlistOffer(
            request_id=request.id,
            master_id=master.id,
            source_master_id=source_master_id,
            start_at=start_at,
            end_at=end_at,
            token_hash=self._hash(token),
            status=WaitlistOfferStatus.pending,
            scheduled_at=scheduled_at,
            expires_at=scheduled_at + timedelta(minutes=self.hold_minutes),
            source_booking_id=source_booking_id,
        )
        session.add(offer)
        request.status = WaitlistStatus.offered
        request.offered_at = now
        await session.flush()
        if scheduled_at > now:
            await session.commit()
            return offer
        sent = await self._send_offer(
            session,
            offer,
            token,
            booking_link_base=booking_link_base,
        )
        if sent or (settings.sms_provider == "smsclub" and offer.status == WaitlistOfferStatus.pending):
            return offer
        return await self.offer_slot(
            session,
            master_id=master_id,
            start_at=start_at,
            end_at=end_at,
            source_booking_id=source_booking_id,
            source_master_id=source_master_id,
            booking_link_base=booking_link_base,
        )

    async def send_due_offers(self, session: AsyncSession, *, now: datetime | None = None) -> int:
        now = now or self._now()
        candidates = list(
            (
                await session.execute(
                    select(WaitlistOffer.id, WaitlistOffer.request_id)
                    .where(
                        WaitlistOffer.status == WaitlistOfferStatus.pending,
                        WaitlistOffer.scheduled_at <= now,
                    )
                )
            ).all()
        )
        sent = 0
        for offer_id, request_id in candidates:
            # Acquire one request/offer pair at a time in cancellation order;
            # the unlocked candidate list grants no authority to send.
            request = (await session.execute(
                select(WaitlistRequest).where(WaitlistRequest.id == request_id)
                .with_for_update(skip_locked=True, key_share=True).execution_options(populate_existing=True)
            )).scalar_one_or_none()
            if request is None:
                continue
            if request.status not in {WaitlistStatus.active, WaitlistStatus.offered}:
                await session.commit()
                continue
            offer = (await session.execute(
                select(WaitlistOffer)
                .where(WaitlistOffer.id == offer_id).with_for_update(skip_locked=True)
                .execution_options(populate_existing=True)
            )).scalar_one_or_none()
            if (offer is None or offer.request_id != request.id
                    or offer.status != WaitlistOfferStatus.pending or offer.scheduled_at > now):
                await session.commit()
                continue
            if settings.sms_provider == "smsclub":
                existing_job = await self.sms_service._get_queue().find_by_key(f"waitlist-offer:{offer.id}:sms")
                if existing_job is not None:
                    # Do not replace the token embedded in already-queued SMS.
                    await session.commit()
                    await self.sms_service._get_queue()._project(existing_job.id)
                    continue
            master = await self.booking_service.get_active_master_with_services(
                session,
                offer.master_id,
                for_update=True,
            )
            try:
                if offer.start_at <= now + timedelta(minutes=self.hold_minutes):
                    raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Slot is too close for the offer hold")
                await self.booking_service.ensure_booking_within_availability(
                    session,
                    master.id,
                    offer.start_at,
                    offer.end_at,
                )
                await self.booking_service.ensure_slot_available(
                    session,
                    master.id,
                    offer.start_at,
                    offer.end_at,
                    exclude_waitlist_offer_id=offer.id,
                )
            except HTTPException:
                offer.status = WaitlistOfferStatus.cancelled
                offer.closed_at = now
                offer.close_reason = "slot_no_longer_available"
                if request.status == WaitlistStatus.offered:
                    request.status = WaitlistStatus.active
                    request.offered_at = None
                await session.commit()
                continue
            # The plaintext token is intentionally never persisted, so a delayed
            # offer needs a fresh token at send time.
            token = secrets.token_urlsafe(32)
            offer.token_hash = self._hash(token)
            delivered_to_provider = await self._send_offer(
                session,
                offer,
                token,
            )
            if delivered_to_provider:
                sent += 1
            elif not (settings.sms_provider == "smsclub" and offer.status == WaitlistOfferStatus.pending):
                await self.offer_slot(
                    session,
                    master_id=offer.master_id,
                    start_at=offer.start_at,
                    end_at=offer.end_at,
                    source_booking_id=offer.source_booking_id,
                    source_master_id=offer.source_master_id or offer.master_id,
                )
        return sent

    @staticmethod
    async def _delivery_recipients(session: AsyncSession, offer_ids: list[int]) -> dict[int, MessageRecipient]:
        recipients = {}
        for offset in range(0, len(offer_ids), 100):
            batch = offer_ids[offset:offset + 100]
            result = await session.execute(
                select(MessageRecipient).where(MessageRecipient.waitlist_offer_id.in_(batch))
            )
            if len(batch) == 1:
                recipient = result.scalar_one_or_none()
                if recipient is not None:
                    recipients[batch[0]] = recipient
                continue
            for recipient in result.scalars():
                # waitlist_offer_id has an index but no uniqueness constraint.
                if recipient.waitlist_offer_id in recipients:
                    raise MultipleResultsFound("Multiple message recipients for one waitlist offer")
                recipients[recipient.waitlist_offer_id] = recipient
        return recipients

    async def sync_delivery_statuses(self, session: AsyncSession) -> int:
        # The scheduler supplies a fresh session. End the read transaction
        # before waiting for the SMS worker, which needs its own connection.
        async with session.begin():
            candidates = (await session.execute(
                select(WaitlistOffer.id, WaitlistOffer.request_id, WaitlistOffer.provider_message_id)
                .where(WaitlistOffer.status == WaitlistOfferStatus.sent,
                       WaitlistOffer.provider_message_id.is_not(None))
            )).all()
        if not candidates:
            return 0
        statuses = {}
        for offset in range(0, len(candidates), 100):
            statuses.update(await self.sms_service.get_message_statuses(
                [str(item.provider_message_id) for item in candidates[offset:offset + 100]]
            ))
        failures = (SmsDeliveryStatus.expired, SmsDeliveryStatus.undeliverable, SmsDeliveryStatus.rejected)
        terminal = [item for item in candidates
                    if statuses.get(str(item.provider_message_id)) in (SmsDeliveryStatus.delivered, *failures)]
        if not terminal:
            return 0

        # Cancellation and claim lock request first. Recheck both identities
        # under lock, since the queue response can outlive the original offer.
        requests = {}
        by_id = {}
        # A failure projection can be committing the cancellation right now.
        # Wait for that writer, otherwise a cancelled offer disappears from
        # future polls before its slot can be passed to the next customer.
        ordered = sorted(terminal, key=lambda item: (item.request_id, item.id))
        for offset in range(0, len(ordered), 100):
            batch = ordered[offset:offset + 100]
            locked = (await session.execute(
                select(WaitlistRequest).where(WaitlistRequest.id.in_({item.request_id for item in batch}))
                .order_by(WaitlistRequest.id).with_for_update(key_share=True)
                .execution_options(populate_existing=True)
            )).scalars()
            requests.update((row.id, row) for row in locked)
            current = (await session.execute(
                select(WaitlistOffer).where(WaitlistOffer.id.in_([item.id for item in batch]))
                .order_by(WaitlistOffer.id).with_for_update().execution_options(populate_existing=True)
            )).scalars()
            by_id.update((row.id, row) for row in current)

        offers = []
        for item in terminal:
            row = by_id.get(item.id)
            if (row is None or row.request_id != item.request_id or row.request_id not in requests
                    or row.provider_message_id != item.provider_message_id):
                continue
            if row.status == WaitlistOfferStatus.sent or (
                row.status == WaitlistOfferStatus.cancelled and row.close_reason == "provider_delivery_failed"
                and statuses[str(row.provider_message_id)] in failures
            ):
                offers.append(row)
        recipients = await self._delivery_recipients(
            session, [offer.id for offer in offers if offer.status == WaitlistOfferStatus.sent]
        )
        updated = 0
        retry_slots: list[FreedBookingSlot] = []
        now = self._now()
        for offer in offers:
            delivery = statuses.get(str(offer.provider_message_id))
            recipient = recipients.get(offer.id)
            if delivery == SmsDeliveryStatus.delivered:
                offer.status = WaitlistOfferStatus.delivered
                offer.delivered_at = now
                if recipient is not None and recipient.status == MessageDeliveryStatus.sent:
                    recipient.status = MessageDeliveryStatus.delivered
                    recipient.delivered_at = now
                    recipient.delivery_status_checked_at = now
                    session.add(
                        MessageLog(
                            campaign_id=recipient.campaign_id,
                            recipient_id=recipient.id,
                            customer_id=recipient.customer_id,
                            waitlist_request_id=offer.request_id,
                            waitlist_offer_id=offer.id,
                            channel=recipient.channel,
                            status=MessageDeliveryStatus.delivered,
                            provider_response={"provider_message_id": offer.provider_message_id},
                        )
                    )
                await booking_recovery_analytics_service.record(
                    session,
                    event_type=BookingRecoveryEventType.waitlist_offer_delivered,
                    event_key=f"waitlist-offer-delivered:{offer.id}",
                    master_id=offer.master_id,
                    waitlist_request_id=offer.request_id,
                    waitlist_offer_id=offer.id,
                    source_booking_id=offer.source_booking_id,
                    occurred_at=now,
                )
                updated += 1
            elif delivery in failures:
                projected = offer.status == WaitlistOfferStatus.cancelled
                offer.status = WaitlistOfferStatus.cancelled
                if not projected:
                    offer.closed_at = now
                offer.close_reason = f"sms_{delivery.value.lower()}"
                if recipient is not None and recipient.status in (MessageDeliveryStatus.pending, MessageDeliveryStatus.sent):
                    recipient.status = MessageDeliveryStatus.failed
                    recipient.last_error = f"SMS delivery status: {delivery.value}"
                    recipient.delivery_status_checked_at = now
                    session.add(
                        MessageLog(
                            campaign_id=recipient.campaign_id,
                            recipient_id=recipient.id,
                            customer_id=recipient.customer_id,
                            waitlist_request_id=offer.request_id,
                            waitlist_offer_id=offer.id,
                            channel=recipient.channel,
                            status=MessageDeliveryStatus.failed,
                            provider_response={"provider_message_id": offer.provider_message_id},
                            error_reason=recipient.last_error,
                        )
                    )
                request = requests[offer.request_id]
                if not projected and request.status == WaitlistStatus.offered:
                    request.status = WaitlistStatus.active
                    request.offered_at = None
                retry_slots.append(
                    FreedBookingSlot(
                        master_id=offer.master_id,
                        start_at=offer.start_at,
                        end_at=offer.end_at,
                        source_booking_id=offer.source_booking_id,
                        source_master_id=offer.source_master_id or offer.master_id,
                    )
                )
                if not projected:
                    await booking_recovery_analytics_service.record(
                        session,
                        event_type=BookingRecoveryEventType.waitlist_offer_expired,
                        event_key=f"waitlist-offer-delivery-failed:{offer.id}",
                        master_id=offer.master_id,
                        waitlist_request_id=offer.request_id,
                        waitlist_offer_id=offer.id,
                        source_booking_id=offer.source_booking_id,
                        occurred_at=now,
                    )
                updated += 1
        if updated:
            await session.commit()
        for slot in retry_slots:
            await self.offer_slot(
                session,
                master_id=slot.master_id,
                start_at=slot.start_at,
                end_at=slot.end_at,
                source_booking_id=slot.source_booking_id,
                source_master_id=slot.source_master_id,
            )
        return updated

    async def expire_and_offer_next(self, session: AsyncSession) -> int:
        expired = await self.expire_holds(session)
        if not expired:
            return 0
        slots = [
            FreedBookingSlot(
                master_id=item.master_id,
                start_at=item.start_at,
                end_at=item.end_at,
                source_booking_id=item.source_booking_id,
                source_master_id=item.source_master_id or item.master_id,
            )
            for item in expired
        ]
        await session.commit()
        offered = 0
        for slot in slots:
            result = await self.offer_slot(
                session,
                master_id=slot.master_id,
                start_at=slot.start_at,
                end_at=slot.end_at,
                source_booking_id=slot.source_booking_id,
                source_master_id=slot.source_master_id,
            )
            offered += int(result is not None)
        return offered

    async def claim(self, session: AsyncSession, token: str) -> Booking:
        # All request/offer mutations lock in this order: request, then offer.
        # The unprotected lookup only locates the pair; both state checks happen
        # after locks are held, so cancel-vs-claim cannot deadlock or claim a
        # cancelled hold.
        offer_identity = (
            await session.execute(
                select(WaitlistOffer)
                .where(WaitlistOffer.token_hash == self._hash(token))
            )
        ).scalar_one_or_none()
        if offer_identity is None:
            raise HTTPException(status_code=status.HTTP_410_GONE, detail="Offer is no longer available")
        request = (
            await session.execute(
                select(WaitlistRequest)
                .options(selectinload(WaitlistRequest.services), selectinload(WaitlistRequest.customer))
                .where(WaitlistRequest.id == offer_identity.request_id)
                .with_for_update()
            )
        ).scalar_one_or_none()
        offer = (
            await session.execute(
                select(WaitlistOffer)
                .where(WaitlistOffer.id == offer_identity.id, WaitlistOffer.token_hash == self._hash(token))
                .with_for_update()
            )
        ).scalar_one_or_none()
        now = self._now()
        if (
            not offer
            or request is None
            or offer.status not in ACTIVE_HOLD_STATUSES
            or offer.expires_at <= now
            or offer.start_at <= now
        ):
            if offer and offer.status in ACTIVE_HOLD_STATUSES:
                offer.status = WaitlistOfferStatus.expired
                offer.closed_at = now
                offer.close_reason = "claim_after_expiry"
                if request.status == WaitlistStatus.offered:
                    request.status = WaitlistStatus.active
                    request.offered_at = None
                await session.commit()
            raise HTTPException(status_code=status.HTTP_410_GONE, detail="Offer is no longer available")

        master = await self.booking_service.get_active_master_with_services(
            session,
            offer.master_id,
            for_update=True,
        )
        public_master = await self._public_offer_master(
            session,
            request=request,
            offer=offer,
        )
        if public_master is None:
            offer.status = WaitlistOfferStatus.cancelled
            offer.closed_at = now
            offer.close_reason = "public_master_no_longer_available_at_claim"
            request.status = WaitlistStatus.active
            request.offered_at = None
            await session.commit()
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Selected master is no longer available",
            )
        matched_services = self._matching_services(master, list(request.services))
        if not matched_services:
            offer.status = WaitlistOfferStatus.cancelled
            offer.closed_at = now
            offer.close_reason = "services_no_longer_supported"
            request.status = WaitlistStatus.active
            request.offered_at = None
            await session.commit()
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Services are no longer available")
        try:
            await self.booking_service.ensure_booking_within_availability(
                session,
                master.id,
                offer.start_at,
                offer.end_at,
            )
            await self.booking_service.ensure_slot_available(
                session,
                master.id,
                offer.start_at,
                offer.end_at,
                exclude_waitlist_offer_id=offer.id,
            )
        except HTTPException as exc:
            offer.status = WaitlistOfferStatus.cancelled
            offer.closed_at = now
            offer.close_reason = "slot_no_longer_available_at_claim"
            request.status = WaitlistStatus.active
            request.offered_at = None
            await session.commit()
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Slot is no longer available") from exc

        customer = request.customer
        selected_source_master_id = public_master.id
        booking = Booking(
            master_id=master.id,
            redirected_from_master_id=(
                selected_source_master_id
                if selected_source_master_id != master.id
                else None
            ),
            service_id=matched_services[0].id,
            customer_id=customer.id,
            customer_name=" ".join(part for part in (customer.name, customer.surname) if part),
            customer_phone=customer.phone,
            customer_email=customer.email,
            start_at=offer.start_at,
            end_at=offer.end_at,
            status=BookingStatus.confirmed,
            source=BookingSource.web,
            service_items=[
                BookingServiceItem(
                    service_id=item.id,
                    position=index,
                    price_amount=int(item.price),
                )
                for index, item in enumerate(matched_services)
            ],
        )
        await self.booking_service.promotion_service.apply_to_booking(
            session,
            booking=booking,
            promotion_code=None,
            customer=customer,
            services=matched_services,
            at=booking.start_at,
        )
        session.add(booking)
        await session.flush()
        from app.services.booking_consent import record_booking_sms_consent

        await record_booking_sms_consent(session, customer.id, booking.id)
        offer.status = WaitlistOfferStatus.claimed
        offer.claimed_at = now
        offer.closed_at = now
        offer.close_reason = "claimed"
        request.status = WaitlistStatus.booked
        request.booked_at = now
        request.closed_at = now
        request.close_reason = "offer_claimed"
        await booking_recovery_analytics_service.record(
            session,
            event_type=BookingRecoveryEventType.waitlist_offer_claimed,
            event_key=f"waitlist-offer-claimed:{offer.id}",
            master_id=offer.master_id,
            service_id=matched_services[0].id,
            booking_id=booking.id,
            waitlist_request_id=request.id,
            waitlist_offer_id=offer.id,
            source_booking_id=offer.source_booking_id,
            occurred_at=now,
        )
        source_booking = (
            await session.get(Booking, offer.source_booking_id)
            if offer.source_booking_id is not None
            else None
        )
        latency_seconds = None
        if source_booking and source_booking.cancelled_at:
            latency_seconds = max(0, int((now - source_booking.cancelled_at).total_seconds()))
        await booking_recovery_analytics_service.record(
            session,
            event_type=BookingRecoveryEventType.booking_completed_after_waitlist_offer,
            event_key=f"waitlist-booking-completed:{offer.id}",
            master_id=offer.master_id,
            service_id=matched_services[0].id,
            booking_id=booking.id,
            waitlist_request_id=request.id,
            waitlist_offer_id=offer.id,
            source_booking_id=offer.source_booking_id,
            metric_value=latency_seconds,
            occurred_at=now,
        )
        await session.commit()
        await session.refresh(booking)
        return booking


waitlist_offer_service = WaitlistOfferService()


async def offer_freed_booking_slot(slot: FreedBookingSlot) -> None:
    """Best-effort post-commit hook used by cancellation/reschedule routes."""
    try:
        async with AsyncSessionLocal() as session:
            await waitlist_offer_service.offer_slot(
                session,
                master_id=slot.master_id,
                start_at=slot.start_at,
                end_at=slot.end_at,
                source_booking_id=slot.source_booking_id,
                source_master_id=slot.source_master_id,
            )
    except Exception:
        logger.exception(
            "Failed to process a freed booking slot",
            extra={"master_id": slot.master_id, "source_booking_id": slot.source_booking_id},
        )


async def run_waitlist_offer_scheduler() -> None:
    while True:
        try:
            with job_iteration("waitlist-offer-scheduler"):
                async with AsyncSessionLocal() as session:
                    from app.services.waitlist import WaitlistService

                    with job_stage("expire_requests"):
                        record_items("requests_expired", await WaitlistService().expire_due_requests(session))
                    with job_stage("send_due"):
                        record_items("offers_sent", await waitlist_offer_service.send_due_offers(session))
                if settings.sms_provider == "smsclub":
                    with job_stage("sync_delivery"):
                        async with AsyncSessionLocal() as session:
                            updated = await waitlist_offer_service.sync_delivery_statuses(session)
                            record_items("delivery_updated", updated)
                with job_stage("expire_holds"):
                    async with AsyncSessionLocal() as session:
                        offered = await waitlist_offer_service.expire_and_offer_next(session)
                        record_items("reoffered", offered)
        except Exception:
            logger.exception("Waitlist offer scheduler iteration failed")
        await asyncio.sleep(settings.waitlist_offer_scheduler_interval_seconds)
