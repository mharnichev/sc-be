from __future__ import annotations

from datetime import date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, HTTPException
from httpx import ASGITransport, AsyncClient

from app.api.v1.routes import statistics as statistics_routes
from app.core.database import OperationalSession, get_db_session
from app.core.security import create_access_token
from app.models.admin_user import AdminUser
from app.models.booking import BarberService, Booking, BookingSource, BookingStatus, Master
from app.services.admin_dashboard_statistics import (
    MAX_DASHBOARD_RANGE_DAYS,
    AdminDashboardStatisticsService,
    CapacityByMaster,
    DashboardSignalThresholdConfig,
    ExecutiveAggregate,
    RetentionAggregate,
    TelegramBookingAggregate,
    add_hourly_seconds,
    build_actionable_signals,
    merge_intervals,
    percent,
    safe_percent_change,
    subtract_intervals,
)
from app.services.booking import KYIV_TZ
from app.services.master_reviews import ReviewOperationalCounts
from app.models.booking_funnel import BookingFunnelEventType
from app.services.booking_funnel import BookingFunnelThresholdConfig, build_funnel_aggregate
from tests.test_shop_fiscal_integration import anyio_backend, database, template_database


class FakeResult:
    def __init__(self, *, rows=(), one=None):
        self._rows = list(rows)
        self._one = one

    def all(self):
        return self._rows

    def one(self):
        return self._one


class SequenceSession:
    def __init__(self, results):
        self.results = list(results)
        self.statements = []

    async def execute(self, statement):
        self.statements.append(statement)
        return self.results.pop(0)


def at(day: int, hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 7, day, hour, minute, tzinfo=KYIV_TZ)


def empty_executive() -> ExecutiveAggregate:
    return ExecutiveAggregate(
        gross_revenue=Decimal("0.00"),
        completed_visits=0,
        unique_clients=0,
        new_database_customers=0,
        average_check=Decimal("0.00"),
        booking_subtotal=Decimal("0.00"),
        promotion_discount_amount=Decimal("0.00"),
        cancelled_visits=0,
        scheduled_bookings=0,
        pending_upcoming_bookings=0,
    )


def test_dashboard_range_is_inclusive_and_uses_kyiv_calendar_bounds() -> None:
    service = AdminDashboardStatisticsService()

    bounds = service.period_bounds(date(2026, 3, 28), date(2026, 3, 29))

    assert bounds.days == 2
    assert bounds.start == datetime(2026, 3, 28, 0, 0, tzinfo=KYIV_TZ)
    assert bounds.end == datetime(2026, 3, 30, 0, 0, tzinfo=KYIV_TZ)
    assert bounds.start.utcoffset() == timedelta(hours=2)
    assert bounds.end.utcoffset() == timedelta(hours=3)


def test_dashboard_range_validation_and_equal_previous_period() -> None:
    service = AdminDashboardStatisticsService()
    current = service.period_bounds(date(2026, 6, 10), date(2026, 6, 20))
    previous = service.previous_period(current)

    assert previous.date_from == date(2026, 5, 30)
    assert previous.date_to == date(2026, 6, 9)
    assert previous.days == current.days == 11

    with pytest.raises(HTTPException) as reversed_range:
        service.period_bounds(date(2026, 6, 20), date(2026, 6, 10))
    assert reversed_range.value.status_code == 422

    with pytest.raises(HTTPException) as oversized_range:
        service.period_bounds(
            date(2026, 1, 1),
            date(2026, 1, 1) + timedelta(days=MAX_DASHBOARD_RANGE_DAYS),
        )
    assert oversized_range.value.status_code == 422


def test_comparison_math_is_decimal_safe_and_zero_denominator_is_unavailable() -> None:
    assert safe_percent_change(Decimal("120.00"), Decimal("100.00")) == Decimal("20.00")
    assert safe_percent_change(80, 100) == Decimal("-20.00")
    assert safe_percent_change(10, 0) is None
    assert safe_percent_change(10, None) is None
    assert percent(1, 3) == Decimal("33.33")
    assert percent(0, 0) == Decimal("0.00")


def test_interval_math_unions_overlapping_blocks_before_subtraction() -> None:
    availability = [(at(1, 9), at(1, 20))]
    overlapping_blocks = [(at(1, 12), at(1, 14)), (at(1, 13), at(1, 15))]

    assert merge_intervals(overlapping_blocks) == [(at(1, 12), at(1, 15))]
    assert subtract_intervals(availability, overlapping_blocks) == [
        (at(1, 9), at(1, 12)),
        (at(1, 15), at(1, 20)),
    ]


@pytest.mark.anyio
async def test_capacity_subtracts_blocks_and_counts_only_bookings_inside_availability() -> None:
    service = AdminDashboardStatisticsService()
    period = service.period_bounds(date(2026, 7, 1), date(2026, 7, 1))
    session = SequenceSession(
        [
            FakeResult(rows=[(7, at(1, 9), at(1, 20))]),
            FakeResult(rows=[(7, at(1, 12), at(1, 13))]),
            FakeResult(
                rows=[
                    (7, at(1, 17), at(1, 18)),
                    (7, at(1, 7), at(1, 8)),
                ]
            ),
        ]
    )

    by_master, prime_windows, hourly = await service._capacity(
        session,  # type: ignore[arg-type]
        period=period,
        masters=[(7, "Gleb")],
        now=at(1, 8),
    )

    assert sum(item.available_minutes for item in hourly) == 600
    assert [(item.weekday, item.hour, item.booked_minutes) for item in hourly if item.booked_minutes] == [(3, 17, 60)]
    assert 12 not in {item.hour for item in hourly}
    assert by_master[7] == CapacityByMaster(
        available_minutes=600,
        booked_minutes=60,
        upcoming_available_minutes=600,
        upcoming_empty_minutes=540,
    )
    assert len(prime_windows) == 1
    assert prime_windows[0].start_at == at(1, 18)
    assert prime_windows[0].end_at == at(1, 20)
    assert prime_windows[0].available_minutes == 120


@pytest.mark.anyio
async def test_executive_snapshots_include_discounts_and_master_filter() -> None:
    service = AdminDashboardStatisticsService()
    period = service.period_bounds(date(2026, 7, 1), date(2026, 7, 31))
    session = SequenceSession(
        [
            FakeResult(
                one=(
                    Decimal("900.00"),
                    2,
                    2,
                    3,
                    Decimal("1000.00"),
                    Decimal("100.00"),
                    1,
                    4,
                    1,
                )
            )
        ]
    )

    result = await service._executive_aggregate(
        session,  # type: ignore[arg-type]
        period=period,
        master_id=7,
        now=at(1, 8),
    )

    assert result.gross_revenue == Decimal("900.00")
    assert result.new_database_customers == 3
    assert result.booking_subtotal == Decimal("1000.00")
    assert result.promotion_discount_amount == Decimal("100.00")
    assert result.average_check == Decimal("450.00")
    assert result.cancelled_visits == 1
    assert result.scheduled_bookings == 4
    assert result.pending_upcoming_bookings == 1
    assert "bookings.master_id" in str(session.statements[0])
    assert "customers.created_at" in str(session.statements[0])
    assert "bookings_1.created_at" in str(session.statements[0])


@pytest.mark.anyio
async def test_service_breakdown_returns_realized_snapshot_amounts_without_cost_claims() -> None:
    service = AdminDashboardStatisticsService()
    period = service.period_bounds(date(2026, 7, 1), date(2026, 7, 31))
    session = SequenceSession(
        [
            FakeResult(
                rows=[
                    (
                        3,
                        "Haircut",
                        2,
                        Decimal("900.00"),
                        Decimal("1000.00"),
                        Decimal("100.00"),
                    )
                ]
            )
        ]
    )

    result = await service._service_breakdown(
        session,  # type: ignore[arg-type]
        period=period,
        master_id=None,
    )

    assert len(result) == 1
    assert result[0].completed_visits == 2
    assert result[0].gross_revenue == Decimal("900.00")
    assert result[0].subtotal == Decimal("1000.00")
    assert result[0].discounts == Decimal("100.00")
    assert result[0].average_realized_revenue_per_completed_service == Decimal("450.00")
    assert "margin" not in type(result[0]).model_fields
    statement = str(session.statements[0])
    assert "UNION ALL" in statement
    assert "bookings.service_id" in statement
    assert "EXISTS" in statement
    assert "bookings.manual_discount_amount" in statement
    assert "booking_service_items.price_amount" in statement


@pytest.mark.anyio
async def test_review_rating_aggregate_is_approved_only_and_bulk() -> None:
    service = AdminDashboardStatisticsService()
    session = SequenceSession(
        [
            FakeResult(
                rows=[
                    (7, Decimal("4.46"), 12),
                    (8, Decimal("5.00"), 2),
                ]
            )
        ]
    )

    result = await service.review_service.approved_rating_aggregates(
        session,  # type: ignore[arg-type]
        [8, 7, 7],
    )

    assert result[7].average_rating == Decimal("4.5")
    assert result[7].review_count == 12
    assert result[8].average_rating == Decimal("5.0")
    assert len(session.statements) == 1
    assert "master_reviews.status" in str(session.statements[0])


@pytest.mark.anyio
async def test_empty_dashboard_is_typed_and_no_show_is_unavailable(monkeypatch) -> None:
    service = AdminDashboardStatisticsService()

    async def visible(*args, **kwargs):
        return []

    async def executive(*args, **kwargs):
        return empty_executive()

    async def capacity(*args, **kwargs):
        return {}, [], []

    async def retention(*args, **kwargs):
        return RetentionAggregate(
            new_clients=0,
            returning_clients=0,
            repeat_metrics={30: (0, 0), 45: (0, 0), 60: (0, 0)},
            by_master={},
        )

    async def financials(*args, **kwargs):
        return {}

    async def services(*args, **kwargs):
        return []

    async def ratings(*args, **kwargs):
        return {}

    async def review_counts(*args, **kwargs):
        return ReviewOperationalCounts(moderation_backlog=0, failed_deliveries=0)

    async def funnel(*args, **kwargs):
        return build_funnel_aggregate(
            {event_type: 0 for event_type in BookingFunnelEventType},
            unattributed_booking_successes=0,
            thresholds=BookingFunnelThresholdConfig(
                no_slot_min_count=3,
                no_slot_rate_percent=Decimal("20.00"),
                stale_schedule_count=1,
                booking_error_count=1,
                meaningful_step_sessions=5,
            ),
        )

    async def telegram(*args, **kwargs):
        return TelegramBookingAggregate(
            created_bookings=0,
            unique_clients=0,
            pending=0,
            confirmed=0,
            completed=0,
            cancelled=0,
        )

    monkeypatch.setattr(service, "_visible_masters", visible)
    monkeypatch.setattr(service, "_executive_aggregate", executive)
    monkeypatch.setattr(service, "_capacity", capacity)
    monkeypatch.setattr(service, "_retention", retention)
    monkeypatch.setattr(service, "_master_financials", financials)
    monkeypatch.setattr(service, "_service_breakdown", services)
    monkeypatch.setattr(service, "_created_bookings", services)
    monkeypatch.setattr(service.review_service, "approved_rating_aggregates", ratings)
    monkeypatch.setattr(service.review_service, "dashboard_operational_counts", review_counts)
    monkeypatch.setattr(service.booking_funnel_service, "aggregate", funnel)
    monkeypatch.setattr(service, "_telegram_booking_aggregate", telegram)

    response = await service.get_dashboard(
        SequenceSession([FakeResult()]),
        date_from=date(2026, 7, 1),
        date_to=date(2026, 7, 1),
        compare_to_previous=True,
        now=at(1, 8),
    )

    assert response.hourly_load == []
    assert response.daily_revenue[0].gross_revenue == response.daily_revenue[0].previous_gross_revenue == 0
    assert response.executive.gross_revenue.current == Decimal("0.00")
    assert response.executive.gross_revenue.previous == Decimal("0.00")
    assert response.executive.gross_revenue.percent_change is None
    assert response.capacity_and_leakage.no_show_visits is None
    assert response.capacity_and_leakage.no_show_status == "unavailable"
    assert response.retention.repeat_30_day.eligible_clients == 0
    assert response.retention.repeat_30_day.repeat_rate is None
    assert response.masters == []
    assert response.services == []
    assert response.created_bookings_total == 0
    assert response.created_bookings == []
    assert response.booking_funnel.status == "empty"
    assert response.telegram_bookings.created_bookings.current == 0
    assert response.telegram_bookings.created_bookings.previous == 0
    assert response.telegram_bookings.status_counts.confirmed == 0
    assert response.telegram_bookings.period_basis == "booking_created_at"
    assert response.actionable_signals == []


@pytest.mark.anyio
async def test_telegram_booking_aggregate_filters_source_creation_period_and_master() -> None:
    service = AdminDashboardStatisticsService()
    session = SequenceSession([FakeResult(one=(4, 3, 1, 2, 0, 1))])

    aggregate = await service._telegram_booking_aggregate(
        session,
        period=service.period_bounds(date(2026, 7, 1), date(2026, 7, 31)),
        master_id=7,
    )

    sql = str(session.statements[0])
    assert "bookings.source" in sql
    assert "bookings.created_at" in sql
    assert "bookings.master_id" in sql
    assert aggregate == TelegramBookingAggregate(
        created_bookings=4,
        unique_clients=3,
        pending=1,
        confirmed=2,
        completed=0,
        cancelled=1,
    )


@pytest.mark.anyio
async def test_retention_returns_eligible_denominators_for_every_window() -> None:
    service = AdminDashboardStatisticsService()
    period = service.period_bounds(date(2026, 1, 1), date(2026, 3, 31))
    session = SequenceSession(
        [
            FakeResult(rows=[(7, 2, 1), (None, 4, 3), (8, 2, 2)]),
            FakeResult(one=(3, 5, 2, 4, 1, 2)),
        ]
    )

    result = await service._retention(
        session,  # type: ignore[arg-type]
        period=period,
        master_id=None,
        now=datetime(2026, 3, 15, 12, 0, tzinfo=KYIV_TZ),
    )

    assert result.new_clients == 4
    assert result.returning_clients == 3
    assert result.repeat_metrics == {30: (3, 5), 45: (2, 4), 60: (1, 2)}
    assert result.by_master == {7: (2, 1), 8: (2, 2)}
    assert len(session.statements) == 2
    repeat_sql = str(session.statements[1])
    assert "first_visit <=" in repeat_sql
    assert "second_visit <=" in repeat_sql


def test_action_signal_thresholds_are_inclusive_and_deterministic() -> None:
    thresholds = DashboardSignalThresholdConfig()
    below = build_actionable_signals(
        pending_upcoming=0,
        cancelled_visits=thresholds.cancellation_min_count - 1,
        cancellation_rate=thresholds.cancellation_min_rate_percent,
        previous_cancellation_rate=Decimal("0.00"),
        empty_upcoming_minutes=thresholds.unfilled_capacity_min_minutes - 1,
        empty_upcoming_rate=thresholds.unfilled_capacity_min_percent,
        moderation_backlog=0,
        failed_review_deliveries=0,
    )
    assert below == []

    at_threshold = build_actionable_signals(
        pending_upcoming=thresholds.pending_bookings_min_count,
        cancelled_visits=thresholds.cancellation_min_count,
        cancellation_rate=thresholds.cancellation_min_rate_percent,
        previous_cancellation_rate=(
            thresholds.cancellation_min_rate_percent
            - thresholds.cancellation_min_increase_percentage_points
        ),
        empty_upcoming_minutes=thresholds.unfilled_capacity_min_minutes,
        empty_upcoming_rate=thresholds.unfilled_capacity_min_percent,
        moderation_backlog=thresholds.review_moderation_backlog_min_count,
        failed_review_deliveries=thresholds.failed_review_delivery_min_count,
    )

    assert [item.code for item in at_threshold] == [
        "pending_bookings",
        "elevated_cancellations",
        "unfilled_capacity",
        "review_moderation_backlog",
        "failed_review_delivery",
    ]
    assert [item.recommended_backoffice_route for item in at_threshold] == [
        "/bookings?status=pending",
        "/bookings?status=cancelled",
        "/time-blocks",
        "/reviews?moderation_status=pending",
        "/reviews?request_state=failed",
    ]


@pytest.mark.anyio
async def test_dashboard_route_is_superuser_only_and_forwards_master_filter(monkeypatch) -> None:
    class FakeDashboardService:
        called_with = None

        async def get_dashboard(self, session, **kwargs):
            self.called_with = kwargs
            return "dashboard"

    fake = FakeDashboardService()
    monkeypatch.setattr(statistics_routes, "admin_dashboard_statistics_service", fake)

    class CurrentAdminSession:
        def __init__(self, current_user):
            self.current_user = current_user

        async def scalar(self, statement):
            descriptions = getattr(statement, "column_descriptions", [])
            entity = descriptions[0].get("entity") if descriptions else None
            if entity is not AdminUser:
                return None
            params = statement.compile().params
            if (
                self.current_user.id != params.get("id_1")
                or self.current_user.session_version != params.get("session_version_1")
                or not self.current_user.is_active
            ):
                return None
            return self.current_user

    regular_admin = SimpleNamespace(id=19, session_version=0, is_active=True, is_superuser=False)
    superuser = SimpleNamespace(id=20, session_version=0, is_active=True, is_superuser=True)

    with pytest.raises(HTTPException) as forbidden:
        await statistics_routes.get_admin_dashboard_statistics(
            date_from=date(2026, 7, 1),
            date_to=date(2026, 7, 31),
            compare_to_previous=True,
            master_id=7,
            current_user=regular_admin,
            session=CurrentAdminSession(regular_admin),
        )
    assert forbidden.value.status_code == 403
    assert fake.called_with is None

    result = await statistics_routes.get_admin_dashboard_statistics(
        date_from=date(2026, 7, 1),
        date_to=date(2026, 7, 31),
        compare_to_previous=False,
        master_id=7,
        current_user=superuser,
        session=CurrentAdminSession(superuser),
    )
    assert result == "dashboard"
    assert fake.called_with == {
        "date_from": date(2026, 7, 1),
        "date_to": date(2026, 7, 31),
        "compare_to_previous": False,
        "master_id": 7,
    }


@pytest.mark.anyio
async def test_created_bookings_dashboard_http(database) -> None:
    async with database() as session:
        first = Master(full_name="Fixture first", admin_user_id=None)
        second = Master(full_name="Fixture second", admin_user_id=None)
        staff = AdminUser(email="dashboard-staff@example.test", hashed_password="unused")
        session.add_all([first, second, staff])
        await session.flush()
        service = BarberService(master_id=first.id, name="Fixture cut", duration_minutes=20, price=100)
        other_service = BarberService(master_id=second.id, name="Other cut", duration_minutes=20, price=100)
        session.add_all([service, other_service])
        await session.flush()

        def booking(index, created_at, status, source, assigned=service):
            start_at = at(3, 0) + timedelta(hours=index)
            return Booking(
                master_id=assigned.master_id, service_id=assigned.id, created_at=created_at,
                start_at=start_at, end_at=start_at + timedelta(minutes=20), status=status, source=source,
                customer_name="Private name", customer_phone="+380000000000",
            )

        statuses = list(BookingStatus)
        sources = list(BookingSource)
        own = [
            booking(i, at(1, 0) + timedelta(minutes=i // 2), statuses[i % len(statuses)], sources[i % len(sources)])
            for i in range(12)
        ]
        other = booking(12, at(1, 23, 59), BookingStatus.confirmed, BookingSource.telegram, other_service)
        excluded = booking(13, at(2, 0), BookingStatus.confirmed, BookingSource.web)
        excluded.start_at, excluded.end_at = at(1, 12), at(1, 12, 20)
        archived = booking(14, at(1, 15), BookingStatus.cancelled, BookingSource.backoffice)
        archived.archived_at = at(2, 0)
        session.add_all([*own, other, excluded, archived])
        await session.commit()

    async def get_test_session():
        async with database(sync_session_class=OperationalSession) as session:
            yield session

    app = FastAPI()
    app.include_router(statistics_routes.backoffice_router, prefix="/api/v1/backoffice")
    app.dependency_overrides[get_db_session] = get_test_session
    endpoint = "/api/v1/backoffice/statistics/admin/dashboard"
    admin_headers = {"Authorization": "Bearer " + create_access_token("1")}
    staff_headers = {"Authorization": "Bearer " + create_access_token(str(staff.id))}
    params = {"date_from": "2026-07-01", "date_to": "2026-07-01", "compare_to_previous": "false"}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.get(endpoint, params=params, headers=staff_headers)).status_code == 403
        response = await client.get(endpoint, params=params, headers=admin_headers)
        assert response.status_code == 200
        assert response.json()["created_bookings_total"] == 13
        assert [item["id"] for item in response.json()["created_bookings"]] == [other.id, *[row.id for row in reversed(own)]]

        response = await client.get(endpoint, params={**params, "master_id": first.id}, headers=admin_headers)
        assert response.status_code == 200
        data = response.json()
        assert data["created_bookings_total"] == 12
        rows = data["created_bookings"]
        assert [item["id"] for item in rows] == [row.id for row in reversed(own)]
        assert set(item["status"] for item in rows) == {status.value for status in statuses}
        assert set(item["source"] for item in rows) == {source.value for source in sources}
        assert set(rows[0]) == {"id", "created_at", "start_at", "source", "status"}
        assert datetime.fromisoformat(rows[-1]["created_at"]) == at(1, 0)
        assert datetime.fromisoformat(rows[-1]["start_at"]) == at(3, 0)

        response = await client.get(
            endpoint,
            params={**params, "date_from": "2026-07-04", "date_to": "2026-07-04"},
            headers=admin_headers,
        )
        assert response.status_code == 200
        assert response.json()["created_bookings_total"] == 0
        assert response.json()["created_bookings"] == []


def test_openapi_documents_dashboard_contract_and_money_as_revenue() -> None:
    from app.main import app

    operation = app.openapi()["paths"]["/api/v1/backoffice/statistics/admin/dashboard"]["get"]

    assert operation["summary"] == "Owner revenue, capacity, retention and leakage dashboard"
    assert {item["name"] for item in operation["parameters"]} == {
        "date_from",
        "date_to",
        "compare_to_previous",
        "master_id",
    }
    assert "profit" in operation["description"].lower()


@pytest.mark.anyio
async def test_retention_short_period_counts_shared_client_once(database):
    async with database(sync_session_class=OperationalSession) as session:
        masters = [Master(full_name=f"Retention {i}") for i in range(2)]
        session.add_all(masters)
        await session.flush()
        for i, master in enumerate(masters):
            service = BarberService(master_id=master.id, name="Test", duration_minutes=20, price=100)
            session.add(service)
            await session.flush()
            session.add(Booking(master_id=master.id, service_id=service.id, customer_name="Fixture",
                                customer_phone="+380000000000", status=BookingStatus.completed,
                                source=BookingSource.web, start_at=at(3, 10+i), end_at=at(3, 10+i, 20)))
        await session.commit()
        service = AdminDashboardStatisticsService()
        result = await service._retention(session, period=service.period_bounds(date(2026, 7, 1), date(2026, 7, 7)),
                                          master_id=None, now=at(8, 0))
        assert (result.new_clients, result.returning_clients) == (1, 0)
        assert result.by_master == {master.id: (1, 0) for master in masters}
        assert result.repeat_metrics == {30: (0, 0), 45: (0, 0), 60: (0, 0)}
        long = await service._retention(session, period=service.period_bounds(date(2026, 7, 1), date(2026, 9, 30)),
                                        master_id=None, now=datetime(2026, 10, 1, tzinfo=KYIV_TZ))
        assert long.repeat_metrics == {30: (1, 1), 45: (1, 1), 60: (1, 1)}
        filtered = await service._retention(session, period=service.period_bounds(date(2026, 7, 1), date(2026, 9, 30)),
                                            master_id=masters[0].id, now=datetime(2026, 10, 1, tzinfo=KYIV_TZ))
        assert filtered.repeat_metrics == {30: (0, 1), 45: (0, 1), 60: (0, 1)}


@pytest.mark.anyio
async def test_daily_revenue_aligns_previous_dates_and_fills_gaps():
    service = AdminDashboardStatisticsService()
    current = service.period_bounds(date(2026, 1, 1), date(2026, 1, 3))
    session = SequenceSession([FakeResult(rows=[
        (date(2025, 12, 30), Decimal("42.50")), (date(2026, 1, 1), 500),
    ]), FakeResult()])
    rows = await service._daily_revenue(
        session, current=current, previous=service.previous_period(current), master_id=7,
    )
    assert [row.gross_revenue for row in rows] == [500, 0, 0]
    assert [row.previous_gross_revenue for row in rows] == [0, Decimal("42.50"), 0]
    assert rows[1].previous_day == date(2025, 12, 30)
    sql = str(session.statements[0])
    assert "GROUP BY" in sql and "timezone" in sql and "bookings.master_id =" in sql
    assert BookingStatus.completed in session.statements[0].compile().params.values()
    rows = await service._daily_revenue(session, current=current, previous=None, master_id=None)
    assert all(row.previous_day is None and row.previous_gross_revenue is None for row in rows)


def test_hourly_totals_combine_partial_hours_and_handle_clock_changes():
    totals = {}
    add_hourly_seconds(totals, [(at(1, 9) + timedelta(minutes=30), at(1, 11)), (at(8, 9), at(8, 10))])
    assert totals == {(3, 9): 5400, (3, 10): 3600}
    for month, day, hours in [(3, 29, 2), (10, 25, 4)]:
        totals = {}
        add_hourly_seconds(totals, [(
            datetime(2026, month, day, 2, tzinfo=KYIV_TZ),
            datetime(2026, month, day, 5, tzinfo=KYIV_TZ),
        )])
        assert sum(totals.values()) == hours * 3600
