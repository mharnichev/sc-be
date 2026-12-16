from __future__ import annotations

import asyncio
import logging
from datetime import date, datetime, time, timedelta

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.job_metrics import job_iteration, record_items
from app.core.config import settings
from app.core.database import AsyncSessionLocal
from app.models.booking import Booking, BookingServiceItem, BookingStatus
from app.models.promotion import PromotionEligibilityType
from app.services.booking import KYIV_TZ, WORK_END, apply_booking_status_update
from app.services.promotion import PromotionService
from app.services.repeat_booking import repeat_booking_service

logger = logging.getLogger(__name__)


def completion_bounds(now: datetime, starts_on: date) -> tuple[datetime, datetime]:
    """Most recent closed Kyiv workday, including recovery after downtime."""
    local = now.astimezone(KYIV_TZ)
    cutoff = datetime.combine(local.date(), WORK_END, tzinfo=KYIV_TZ)
    if local < cutoff:
        cutoff = datetime.combine(local.date() - timedelta(days=1), WORK_END, tzinfo=KYIV_TZ)
    return datetime.combine(starts_on, time.min, tzinfo=KYIV_TZ), cutoff


async def complete_closed_workday_bookings(session: AsyncSession, *, now: datetime | None = None) -> int:
    completed, _ = await _completion_pass(session, now=now)
    return completed


async def _completion_pass(
    session: AsyncSession, *, now: datetime | None = None,
    deferred: dict[int, tuple[datetime, float]] | None = None,
) -> tuple[int, bool]:
    if not settings.booking_auto_completion_enabled:
        return 0, False
    at = now or datetime.now(KYIV_TZ)
    lower, cutoff = completion_bounds(at, settings.booking_auto_completion_starts_on)
    if cutoff < lower:
        return 0, False
    criteria = (
        Booking.status == BookingStatus.confirmed,
        Booking.start_at >= lower,
        Booking.end_at <= cutoff,
    )
    versions = dict((await session.execute(
        select(Booking.id, Booking.updated_at).where(*criteria).order_by(Booking.start_at, Booking.id)
    )).all())
    await session.commit()
    # A first-visit conflict requires review. Retry after an edit or after one
    # hour (customer history may change independently), not on every lock retry.
    if deferred is None:
        deferred = {}
    for booking_id in deferred.keys() - versions.keys():
        del deferred[booking_id]
    completed = 0
    retry = False
    promotion = PromotionService()
    for index, (booking_id, version) in enumerate(versions.items()):
        conflict = deferred.get(booking_id)
        if conflict and conflict[0] == version and at.timestamp() < conflict[1]:
            continue
        deferred.pop(booking_id, None)
        try:
            # Recheck under the same row lock used by manual cancellation/editing.
            # Commit each visit so workers never hold several customer/booking locks.
            booking = (await session.execute(
                select(Booking).where(Booking.id == booking_id, *criteria)
                .options(
                    selectinload(Booking.service),
                    selectinload(Booking.service_items).selectinload(BookingServiceItem.service),
                )
                .with_for_update(skip_locked=True)
                .execution_options(populate_existing=True)
            )).scalar_one_or_none()
            if booking is None:
                await session.rollback()
                retry = True
                continue
            try:
                await promotion.sync_first_visit_status(session, booking, BookingStatus.completed)
            except HTTPException as exc:
                if (exc.status_code != 409 or not isinstance(exc.detail, dict)
                        or exc.detail.get("code") != "not_eligible" or booking.campaign_offer_id
                        or booking.promotion_eligibility_type_snapshot != PromotionEligibilityType.first_visit):
                    raise
                version = booking.updated_at
                await session.rollback()
                deferred[booking_id] = (version, at.timestamp() + 3600)
                record_items("not_eligible")
                logger.warning("Booking %s needs first-visit discount review: not_eligible", booking_id)
                continue
            # Fresh timestamps keep recovered visits visible to review discovery.
            # Distinct ordered values let repeat offers identify the latest visit.
            completed_at = at - timedelta(microseconds=len(versions) - index - 1)
            apply_booking_status_update(booking, BookingStatus.completed, at=completed_at)
            await repeat_booking_service.mark_repeat_visit_completed(session, booking)
            await session.commit()
            completed += 1
        except Exception:
            await session.rollback()
            retry = True
            logger.exception("Automatic completion failed for booking %s", booking_id)
    return completed, retry


def next_completion_delay(started: datetime, finished: datetime, retry: bool) -> float:
    local = started.astimezone(KYIV_TZ)
    closing = datetime.combine(local.date(), WORK_END, tzinfo=KYIV_TZ)
    if local >= closing:
        closing += timedelta(days=1)
    interval = settings.booking_auto_completion_interval_seconds
    if retry:
        interval = min(interval, 60)
    # A pass spanning closing time must immediately revisit the new workday.
    return min(interval, max(0.0, closing.timestamp() - finished.timestamp()))


async def run_booking_completion_scheduler() -> None:
    deferred = {}
    while True:
        started = datetime.now(KYIV_TZ)
        retry = True
        try:
            with job_iteration("booking-auto-completion-scheduler"):
                async with AsyncSessionLocal() as session:
                    completed, retry = await _completion_pass(session, now=started, deferred=deferred)
                    if completed:
                        logger.info("Automatically completed %s bookings", completed)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Booking completion scheduler iteration failed")
        await asyncio.sleep(next_completion_delay(started, datetime.now(KYIV_TZ), retry))
