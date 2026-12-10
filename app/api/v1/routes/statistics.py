from __future__ import annotations

from datetime import date

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db_session
from app.dependencies.auth import get_current_admin_user, load_live_admin_record, require_live_superuser
from app.models.admin_user import AdminUser
from app.schemas.monthly_discounts import MonthlyDiscountsResponse
from app.schemas.telegram_booking_funnel import TelegramBookingFunnelAggregate
from app.services.telegram_booking_funnel import aggregate_telegram_funnel
from app.schemas.booking_funnel import BookingNoSlotPage
from app.schemas.statistics import (
    AdminDashboardStatisticsResponse,
    AdminMonthlyStatisticsResponse,
    BarberMonthlyStatisticsResponse,
    BarbersComparisonResponse,
)
from app.services.admin_dashboard_statistics import AdminDashboardStatisticsService
from app.services.monthly_discounts import get_monthly_discounts
from app.services.statistics import StatisticsService

backoffice_router = APIRouter()
statistics_service = StatisticsService()
admin_dashboard_statistics_service = AdminDashboardStatisticsService()


async def ensure_admin(current_user: AdminUser, session: AsyncSession) -> None:
    await require_live_superuser(session, current_user)


@backoffice_router.get(
    "/statistics/admin/discounts/monthly", response_model=MonthlyDiscountsResponse,
    summary="Monthly discounts recorded on completed service visits",
    description=(
        "Superuser-only report by booking start_at in Europe/Kyiv; archived visits are excluded. "
        "Discounts sum saved promotion and manual amounts once per visit. Unknown amounts remain null. "
        "Money is returned as decimal strings in UAH. Historical completeness cannot be verified "
        "because legacy snapshots include backfills and completed prices can be corrected later."
    ),
    responses={
        401: {"description": "Missing or invalid Backoffice authentication."},
        403: {"description": "The authenticated user is not a superuser."},
        422: {"description": "Invalid year, month, offset or limit."},
    },
)
async def get_admin_monthly_discounts(
    year: int = Query(..., ge=2000, le=2100),
    month: int = Query(..., ge=1, le=12),
    offset: int = Query(default=0, ge=0),
    limit: int = Query(default=50, ge=1, le=100),
    current_user: AdminUser = Depends(get_current_admin_user),
    session: AsyncSession = Depends(get_db_session),
) -> MonthlyDiscountsResponse:
    await ensure_admin(current_user, session)
    return await get_monthly_discounts(session, year=year, month=month, offset=offset, limit=limit)


@backoffice_router.get("/statistics/me/monthly", response_model=BarberMonthlyStatisticsResponse)
async def get_my_monthly_statistics(
    year: int = Query(..., ge=2000, le=2100),
    month: int = Query(..., ge=1, le=12),
    current_user: AdminUser = Depends(get_current_admin_user),
    session: AsyncSession = Depends(get_db_session),
) -> BarberMonthlyStatisticsResponse:
    master = await statistics_service.get_linked_master_or_403(session, current_user.id)
    return await statistics_service.get_barber_monthly_statistics(
        session,
        year=year,
        month=month,
        barber_id=master.id,
    )


@backoffice_router.get("/statistics/barbers/{barber_id}/monthly", response_model=BarberMonthlyStatisticsResponse)
async def get_barber_monthly_statistics(
    barber_id: int,
    year: int = Query(..., ge=2000, le=2100),
    month: int = Query(..., ge=1, le=12),
    current_user: AdminUser = Depends(get_current_admin_user),
    session: AsyncSession = Depends(get_db_session),
) -> BarberMonthlyStatisticsResponse:
    current_user = await load_live_admin_record(session, current_user)
    if not current_user.is_superuser:
        master = await statistics_service.get_linked_master_or_403(session, current_user.id)
        if master.id != barber_id:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Cannot view another barber's statistics")
    return await statistics_service.get_barber_monthly_statistics(
        session,
        year=year,
        month=month,
        barber_id=barber_id,
    )


@backoffice_router.get("/statistics/admin/monthly", response_model=AdminMonthlyStatisticsResponse)
async def get_admin_monthly_statistics(
    year: int = Query(..., ge=2000, le=2100),
    month: int = Query(..., ge=1, le=12),
    barber_id: int | None = Query(default=None),
    current_user: AdminUser = Depends(get_current_admin_user),
    session: AsyncSession = Depends(get_db_session),
) -> AdminMonthlyStatisticsResponse:
    await ensure_admin(current_user, session)
    return await statistics_service.get_admin_monthly_statistics(
        session,
        year=year,
        month=month,
        barber_id=barber_id,
    )


@backoffice_router.get("/statistics/admin/barbers-comparison", response_model=BarbersComparisonResponse)
async def get_admin_barbers_comparison(
    year: int = Query(..., ge=2000, le=2100),
    month: int = Query(..., ge=1, le=12),
    current_user: AdminUser = Depends(get_current_admin_user),
    session: AsyncSession = Depends(get_db_session),
) -> BarbersComparisonResponse:
    await ensure_admin(current_user, session)
    return await statistics_service.get_barbers_comparison(session, year=year, month=month)


@backoffice_router.get(
    "/statistics/admin/dashboard",
    response_model=AdminDashboardStatisticsResponse,
    summary="Owner revenue, capacity, retention and leakage dashboard",
    description=(
        "Admin-only dashboard for an inclusive Europe/Kyiv calendar-date range. "
        "Created bookings use the creation timestamp and are ordered newest first. "
        "Gross revenue uses completed booking snapshots and must not be interpreted as profit."
    ),
    responses={
        403: {"description": "The authenticated Backoffice user is not a superuser."},
        404: {"description": "The requested visible active master does not exist."},
        422: {"description": "The date range is invalid or exceeds 366 inclusive days."},
    },
)
async def get_admin_dashboard_statistics(
    date_from: date = Query(
        ...,
        description="First included Europe/Kyiv calendar date (ISO 8601).",
        examples=["2026-06-01"],
    ),
    date_to: date = Query(
        ...,
        description="Last included Europe/Kyiv calendar date (ISO 8601).",
        examples=["2026-06-30"],
    ),
    compare_to_previous: bool = Query(
        default=True,
        description="Include the immediately preceding equal-length comparison period.",
    ),
    master_id: int | None = Query(
        default=None,
        ge=1,
        description="Optionally limit every metric and cohort to one visible active master.",
    ),
    current_user: AdminUser = Depends(get_current_admin_user),
    session: AsyncSession = Depends(get_db_session),
) -> AdminDashboardStatisticsResponse:
    await ensure_admin(current_user, session)
    return await admin_dashboard_statistics_service.get_dashboard(
        session,
        date_from=date_from,
        date_to=date_to,
        compare_to_previous=compare_to_previous,
        master_id=master_id,
    )


@backoffice_router.get(
    "/statistics/admin/booking-no-slots", response_model=BookingNoSlotPage,
    summary="Inspect anonymous attempts affected by historical zero-slot checks",
)
async def get_admin_booking_no_slots(
    date_from: date = Query(...), date_to: date = Query(...),
    master_id: int | None = Query(default=None, ge=1),
    unknown_master: bool = Query(default=False),
    unattributed: bool = Query(default=False),
    attempt_id: str | None = Query(default=None, min_length=64, max_length=64, pattern="^[a-f0-9]+$"),
    offset: int = Query(default=0, ge=0), limit: int = Query(default=20, ge=1, le=100),
    snapshot_id: int | None = Query(default=None, ge=0),
    current_user: AdminUser = Depends(get_current_admin_user),
    session: AsyncSession = Depends(get_db_session),
):
    await ensure_admin(current_user, session)
    if unknown_master and master_id is not None:
        raise HTTPException(422, 'Choose master_id or unknown_master, not both')
    period = admin_dashboard_statistics_service.period_bounds(date_from, date_to)
    from app.services.booking_no_slots import BookingNoSlotsService
    return await BookingNoSlotsService().details(
        session, start=period.start, end=period.end, master_id=master_id,
        unknown_master=unknown_master, attempt_id=attempt_id, offset=offset,
        limit=limit, snapshot_id=snapshot_id, unattributed=unattributed,
    )


@backoffice_router.get("/statistics/telegram-booking-funnel", response_model=TelegramBookingFunnelAggregate)
async def get_telegram_booking_funnel(
    date_from: date = Query(...), date_to: date = Query(...),
    current_user: AdminUser = Depends(get_current_admin_user),
    session: AsyncSession = Depends(get_db_session),
) -> TelegramBookingFunnelAggregate:
    await ensure_admin(current_user, session)
    return await aggregate_telegram_funnel(session, date_from=date_from, date_to=date_to)
