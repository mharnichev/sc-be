from __future__ import annotations

import logging
from datetime import date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy.dialects import sqlite

from app.models.booking_funnel import (
    BookingFunnelEventSource,
    BookingFunnelEventType,
    BookingFunnelWeeklyDigest,
)
from app.schemas.booking_funnel import FUNNEL_STEP_TYPES, BookingFunnelNoSlotOutcomes, PublicBookingFunnelEventCreate
from app.services.booking import KYIV_TZ
from app.services.booking_funnel import (
    BookingFunnelService,
    BookingFunnelThresholdConfig,
    WeeklyDigestResult,
    build_funnel_aggregate,
)


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


class FakeResult:
    def __init__(self, *, scalar=None, rows=()):
        self.scalar = scalar
        self.rows = list(rows)

    def scalar_one_or_none(self):
        return self.scalar

    def scalar_one(self):
        return self.scalar

    def all(self):
        return self.rows

    def scalars(self):
        return self


def collapse_session_metric_fixtures(session, master_id=None):
    """Adapt the retained raw-event fixtures to the two aggregate result rows."""
    cohort_rows, period_rows = session.results[0].rows, session.results[1].rows
    steps = {kind: set() for kind in FUNNEL_STEP_TYPES}
    scoped = {anon for _, anon, master, _ in cohort_rows if master == master_id and anon is not None}
    for kind, anon, master, _ in cohort_rows:
        if kind in steps and anon is not None and (master_id is None or master == master_id or (
                kind in FUNNEL_STEP_TYPES[:2] and master is None and anon in scoped)):
            steps[kind].add(anon)
    pairs = list(zip(FUNNEL_STEP_TYPES, FUNNEL_STEP_TYPES[1:]))
    session.results[0].rows = [tuple(
        [len(steps[kind]) for kind in FUNNEL_STEP_TYPES]
        + [len(steps[left] & steps[right]) for left, right in pairs]
        + [len(steps[right] - steps[left]) for left, right in pairs]
        + [len(steps[FUNNEL_STEP_TYPES[0]] & steps[FUNNEL_STEP_TYPES[-1]])]
    )]
    kinds = (BookingFunnelEventType.master_selected, BookingFunnelEventType.no_slot,
             BookingFunnelEventType.stale_schedule, BookingFunnelEventType.booking_error)
    operational = {kind: set() for kind in kinds}
    unattributed = set()
    for kind, anon, master, row_id in period_rows:
        if master_id is not None and master != master_id:
            continue
        if kind in operational and anon is not None:
            operational[kind].add(anon)
        if kind == BookingFunnelEventType.booking_success and anon is None:
            unattributed.add(row_id)
    session.results[1].rows = [tuple(
        [len(operational[kind]) for kind in kinds]
        + [len(operational[kinds[0]] & operational[kinds[1]]), len(unattributed)]
        + [len(operational[kinds[0]] & operational[kind]) for kind in kinds[2:]]
    )]
    session.results.insert(2, FakeResult(rows=[(0, 0, 0, 0, 0, 0)]))
    # New separate diagnostics queries precede the unchanged no-slot detail reads.
    session.results[-3:-3] = [FakeResult(rows=[]), FakeResult(scalar=0), FakeResult(scalar=0)]


class RecordingSession:
    def __init__(self, results):
        self.results = list(results)
        self.statements = []
        self.commits = 0
        self.rollbacks = 0
        self.added = []

    def get_bind(self):
        return SimpleNamespace(dialect=SimpleNamespace(name="sqlite"))

    async def execute(self, statement):
        self.statements.append(statement)
        return self.results.pop(0)

    async def commit(self):
        self.commits += 1

    async def rollback(self):
        self.rollbacks += 1

    def add(self, item):
        self.added.append(item)
        if getattr(item, "id", None) is None:
            item.id = 91

    async def refresh(self, item):
        return None


class StubAvailabilityService:
    def __init__(self, slots=(), *, public_master=True):
        self.slots = list(slots)
        self.public_master = public_master
        self.calls = []
        self.resolve_calls = []

    def availability_horizon_end_date(self) -> date:
        return datetime.now(KYIV_TZ).date() + timedelta(days=60)

    def is_closed_business_day(self, target_date: date) -> bool:
        return target_date.weekday() == 0

    async def resolve_booking_master(self, session, master_id):
        self.resolve_calls.append(master_id)
        master = SimpleNamespace(id=master_id, show_on_master_block=self.public_master)
        return master, master

    async def get_available_slots(self, session, **kwargs):
        self.calls.append(kwargs)
        return self.slots


def valid_no_slot_date() -> date:
    target_date = datetime.now(KYIV_TZ).date() + timedelta(days=1)
    while target_date.weekday() == 0:
        target_date += timedelta(days=1)
    return target_date


def thresholds() -> BookingFunnelThresholdConfig:
    return BookingFunnelThresholdConfig(
        no_slot_min_count=2,
        no_slot_rate_percent=Decimal("25.00"),
        stale_schedule_count=2,
        booking_error_count=2,
        meaningful_step_sessions=2,
    )


def funnel_counts(**overrides: int) -> dict[BookingFunnelEventType, int]:
    counts = {event_type: 0 for event_type in BookingFunnelEventType}
    for key, value in overrides.items():
        counts[BookingFunnelEventType(key)] = value
    return counts


def test_public_contract_rejects_server_success_and_unstructured_personal_data() -> None:
    base = {
        "event_id": "evt-01HZY7QX6FD5",
        "anonymous_session_id": "session-01HZY7QX6FD5Q9BN",
    }
    with pytest.raises(ValidationError):
        PublicBookingFunnelEventCreate(
            **base,
            event_type=BookingFunnelEventType.booking_success,
        )
    with pytest.raises(ValidationError):
        PublicBookingFunnelEventCreate(
            **base,
            event_type=BookingFunnelEventType.booking_start,
            customer_phone="+380501112233",
        )
    with pytest.raises(ValidationError):
        PublicBookingFunnelEventCreate(
            **base,
            event_type=BookingFunnelEventType.slot_selected,
            target_date="2026-07-30",
        )
    with pytest.raises(ValidationError):
        PublicBookingFunnelEventCreate(
            **base,
            event_type=BookingFunnelEventType.no_slot,
            target_date="2026-02-31",
        )
    with pytest.raises(ValidationError):
        PublicBookingFunnelEventCreate(
            **base,
            event_type=BookingFunnelEventType.slot_selected,
            service_ids=[11, 12],
            master_id=7,
        )
    with pytest.raises(ValidationError):
        PublicBookingFunnelEventCreate(
            **base,
            event_type=BookingFunnelEventType.no_slot,
            service_ids=[11, 12],
        )
    with pytest.raises(ValidationError):
        PublicBookingFunnelEventCreate(
            **base,
            event_type=BookingFunnelEventType.no_slot,
            master_id=7,
            service_ids=[11, 12],
            target_date=valid_no_slot_date(),
        )
    with pytest.raises(ValidationError):
        PublicBookingFunnelEventCreate(
            **base,
            event_type=BookingFunnelEventType.slot_selected,
            duration_minutes=60,
        )


@pytest.mark.anyio
async def test_no_slot_event_stores_validated_complete_service_context() -> None:
    session = RecordingSession(
        [
            FakeResult(rows=[11, 12]),
            FakeResult(scalar=17),
        ]
    )
    payload = PublicBookingFunnelEventCreate(
        event_id="evt-01HZY7QX6FD5",
        anonymous_session_id="session-01HZY7QX6FD5Q9BN",
        event_type=BookingFunnelEventType.no_slot,
        master_id=7,
        service_id=12,
        service_ids=[12, 11, 12],
        target_date=valid_no_slot_date(),
        duration_minutes=90,
    )

    assert payload.service_ids == [11, 12]
    availability = StubAvailabilityService()
    assert await BookingFunnelService(
        thresholds(),
        availability_service=availability,
    ).record_public_event(session, payload) is True

    validation_params = session.statements[0].compile().params.values()
    assert 7 in validation_params
    insert_params = session.statements[1].compile(dialect=sqlite.dialect()).params
    assert insert_params["service_ids_key"] == "11,12"
    assert insert_params["duration_minutes"] == 90
    assert availability.calls == [{
        "master_id": 7,
        "service_id": 11,
        "service_ids": [11, 12],
        "duration_minutes": 90,
        "target_date": payload.target_date,
    }]
    assert availability.resolve_calls == [7]


@pytest.mark.anyio
async def test_no_slot_event_rejects_services_from_another_master() -> None:
    session = RecordingSession([FakeResult(rows=[11])])
    payload = PublicBookingFunnelEventCreate(
        event_id="evt-01HZY7QX6FD5",
        anonymous_session_id="session-01HZY7QX6FD5Q9BN",
        event_type=BookingFunnelEventType.no_slot,
        master_id=7,
        service_id=11,
        service_ids=[11, 12],
        target_date=valid_no_slot_date(),
        duration_minutes=90,
    )

    with pytest.raises(HTTPException) as exc_info:
        await BookingFunnelService(thresholds()).record_public_event(session, payload)

    assert exc_info.value.status_code == 422
    assert session.commits == 0


@pytest.mark.anyio
async def test_public_event_idempotency_uses_conflict_safe_insert_and_hashes_session() -> None:
    session = RecordingSession([FakeResult(scalar=17), FakeResult(scalar=None)])
    service = BookingFunnelService(thresholds(), availability_service=StubAvailabilityService())
    anonymous_session_id = "session-01HZY7QX6FD5Q9BN"
    payload = PublicBookingFunnelEventCreate(
        event_id="evt-01HZY7QX6FD5",
        anonymous_session_id=anonymous_session_id,
        event_type=BookingFunnelEventType.no_slot,
        master_id=7,
        service_id=11,
        target_date=valid_no_slot_date(),
        duration_minutes=60,
    )

    assert await service.record_public_event(session, payload) is True
    assert await service.record_public_event(session, payload) is False

    assert session.commits == 2
    assert session.rollbacks == 0
    compiled = session.statements[0].compile(dialect=sqlite.dialect())
    assert "ON CONFLICT DO NOTHING" in str(compiled)
    assert anonymous_session_id not in compiled.params.values()
    assert payload.event_id not in compiled.params.values()
    assert len(compiled.params["event_id_hash"]) == 64
    session_hash = compiled.params["anonymous_session_hash"]
    assert len(session_hash) == 64
    assert session_hash != anonymous_session_id
    assert compiled.params["target_date"] == payload.target_date
    assert compiled.params["duration_minutes"] == 60


@pytest.mark.anyio
async def test_no_slot_event_is_rejected_when_authoritative_slots_exist() -> None:
    session = RecordingSession([FakeResult(rows=[11])])
    slot = SimpleNamespace(
        start_at=datetime.now(KYIV_TZ) + timedelta(days=1),
        end_at=datetime.now(KYIV_TZ) + timedelta(days=1, hours=1),
    )
    availability = StubAvailabilityService([slot])
    payload = PublicBookingFunnelEventCreate(
        event_id="evt-01HZY7QX6FD5",
        anonymous_session_id="session-01HZY7QX6FD5Q9BN",
        event_type=BookingFunnelEventType.no_slot,
        master_id=7,
        service_ids=[11],
        target_date=valid_no_slot_date(),
        duration_minutes=60,
    )

    with pytest.raises(HTTPException) as exc_info:
        await BookingFunnelService(
            thresholds(),
            availability_service=availability,
        ).record_public_event(session, payload)

    assert exc_info.value.status_code == 422
    assert exc_info.value.detail == "no_slot event rejected because bookable slots currently exist"
    assert session.commits == 0
    assert len(session.statements) == 1


@pytest.mark.anyio
async def test_no_slot_event_rejects_a_private_master() -> None:
    session = RecordingSession([FakeResult(rows=[11])])
    availability = StubAvailabilityService(public_master=False)
    payload = PublicBookingFunnelEventCreate(
        event_id="evt-01HZY7QX6FD5",
        anonymous_session_id="session-01HZY7QX6FD5Q9BN",
        event_type=BookingFunnelEventType.no_slot,
        master_id=7,
        service_ids=[11],
        target_date=valid_no_slot_date(),
        duration_minutes=60,
    )

    with pytest.raises(HTTPException) as exc_info:
        await BookingFunnelService(
            thresholds(),
            availability_service=availability,
        ).record_public_event(session, payload)

    assert exc_info.value.status_code == 404
    assert availability.resolve_calls == [7]
    assert availability.calls == []
    assert session.commits == 0


@pytest.mark.anyio
@pytest.mark.parametrize(
    "target_date",
    [
        lambda: datetime.now(KYIV_TZ).date() - timedelta(days=1),
        lambda: StubAvailabilityService().availability_horizon_end_date() + timedelta(days=1),
        lambda: next(
            datetime.now(KYIV_TZ).date() + timedelta(days=offset)
            for offset in range(1, 8)
            if (datetime.now(KYIV_TZ).date() + timedelta(days=offset)).weekday() == 0
        ),
    ],
)
async def test_no_slot_event_rejects_non_public_search_dates(target_date) -> None:
    session = RecordingSession([FakeResult(rows=[11])])
    availability = StubAvailabilityService()
    payload = PublicBookingFunnelEventCreate(
        event_id="evt-01HZY7QX6FD5",
        anonymous_session_id="session-01HZY7QX6FD5Q9BN",
        event_type=BookingFunnelEventType.no_slot,
        master_id=7,
        service_ids=[11],
        target_date=target_date(),
        duration_minutes=60,
    )

    with pytest.raises(HTTPException) as exc_info:
        await BookingFunnelService(
            thresholds(),
            availability_service=availability,
        ).record_public_event(session, payload)

    assert exc_info.value.status_code == 422
    assert availability.calls == []
    assert session.commits == 0


@pytest.mark.anyio
async def test_client_event_id_cannot_collide_with_server_booking_event() -> None:
    service = BookingFunnelService(thresholds())
    client_session = RecordingSession([FakeResult(scalar=17)])
    await service.record_public_event(
        client_session,
        PublicBookingFunnelEventCreate(
            event_id="server:booking:41",
            anonymous_session_id="session-01HZY7QX6FD5Q9BN",
            event_type=BookingFunnelEventType.booking_start,
        ),
    )
    client_hash = (
        client_session.statements[0]
        .compile(dialect=sqlite.dialect())
        .params["event_id_hash"]
    )

    server_session = RecordingSession([])
    server_event = service.add_booking_success(
        server_session,
        booking_id=41,
        master_id=7,
        service_id=11,
        anonymous_session_id="session-01HZY7QX6FD5Q9BN",
    )

    assert client_hash != server_event.event_id_hash
    assert len({event.event_id_hash for event in server_session.added}) == 6


def test_unattributed_server_success_logs_booking_identifiers(
    caplog: pytest.LogCaptureFixture,
) -> None:
    session = RecordingSession([])

    with caplog.at_level(logging.WARNING, logger="app.services.booking_funnel"):
        event = BookingFunnelService(thresholds()).add_booking_success(
            session,
            booking_id=41,
            master_id=7,
            service_id=11,
            anonymous_session_id=None,
        )

    assert event.anonymous_session_hash is None
    assert (
        "Booking funnel success has no anonymous session "
        "booking_id=41 master_id=7 service_id=11"
    ) in caplog.text


@pytest.mark.anyio
async def test_aggregate_query_uses_half_open_kyiv_period_and_distinct_identities() -> None:
    start = datetime(2026, 3, 28, 0, 0, tzinfo=KYIV_TZ)
    end = datetime(2026, 3, 30, 0, 0, tzinfo=KYIV_TZ)
    session = RecordingSession(
        [
            FakeResult(
                rows=[
                    *[
                        (BookingFunnelEventType.booking_start, f"s{index}", None, None)
                        for index in range(1, 11)
                    ],
                    *[
                        (BookingFunnelEventType.service_selected, f"s{index}", None, None)
                        for index in range(1, 9)
                    ],
                    *[
                        (BookingFunnelEventType.master_selected, f"s{index}", 7, None)
                        for index in range(1, 7)
                    ],
                    *[
                        (BookingFunnelEventType.slot_selected, f"s{index}", 7, None)
                        for index in range(1, 4)
                    ],
                    (BookingFunnelEventType.contact_entered, "s1", 7, None),
                    (BookingFunnelEventType.contact_entered, "s2", 7, None),
                    (BookingFunnelEventType.booking_success, "s1", 7, 41),
                    (BookingFunnelEventType.booking_success, "s1", 7, 42),
                ]
            ),
            FakeResult(
                rows=[
                    *[
                        (BookingFunnelEventType.master_selected, f"s{index}", 7, None)
                        for index in range(1, 7)
                    ],
                    *[
                        (BookingFunnelEventType.no_slot, f"s{index}", 7, None)
                        for index in range(1, 4)
                    ],
                ]
            ),
            FakeResult(
                rows=[
                    (
                        date(2026, 3, 29),
                        3,
                        2,
                        2,
                        datetime(2026, 3, 28, 10, 0, tzinfo=KYIV_TZ),
                        datetime(2026, 3, 29, 18, 0, tzinfo=KYIV_TZ),
                    ),
                    (
                        None,
                        1,
                        1,
                        1,
                        datetime(2026, 3, 28, 9, 0, tzinfo=KYIV_TZ),
                        datetime(2026, 3, 28, 9, 0, tzinfo=KYIV_TZ),
                    ),
                ]
            ),
            FakeResult(
                rows=[
                    (
                        date(2026, 3, 29),
                        7,
                        "Марко",
                        "Гарніцєв",
                        "11,12",
                        90,
                        3,
                        2,
                        datetime(2026, 3, 28, 10, 0, tzinfo=KYIV_TZ),
                        datetime(2026, 3, 29, 18, 0, tzinfo=KYIV_TZ),
                    ),
                ]
            ),
            FakeResult(rows=[(11, "Стрижка"), (12, "Борода")]),
        ]
    )

    session.results.extend([FakeResult(scalar=0), FakeResult(rows=[]), FakeResult(rows=[])])
    collapse_session_metric_fixtures(session, master_id=7)
    aggregate = await BookingFunnelService(thresholds()).aggregate(
        session,
        start=start,
        end=end,
        master_id=7,
        include_latest_digest=False,
    )

    statement = session.statements[0]
    params = statement.compile().params.values()
    assert start in params
    assert end in params
    assert start.utcoffset() != end.utcoffset()
    assert aggregate.overall_conversion is not None
    assert aggregate.overall_conversion.conversion_percent == Decimal("16.67")
    assert aggregate.no_slot_dates[0].target_date == date(2026, 3, 29)
    assert aggregate.no_slot_dates[0].observations == 3
    assert aggregate.no_slot_dates[0].unique_sessions == 2
    assert aggregate.no_slot_dates[0].affected_masters == 2
    assert aggregate.no_slot_contexts[0].master_id == 7
    assert aggregate.no_slot_contexts[0].master_name == "Марко Гарніцєв"
    assert [service.service_id for service in aggregate.no_slot_contexts[0].services] == [11, 12]
    assert [service.service_name for service in aggregate.no_slot_contexts[0].services] == [
        "Стрижка",
        "Борода",
    ]
    assert aggregate.no_slot_contexts[0].duration_minutes == 90
    assert aggregate.no_slot_contexts[0].observations == 3
    assert aggregate.no_slot_contexts_truncated is False
    assert aggregate.no_slot_unknown_date_count == 1
    no_slot_statement = session.statements[3]
    no_slot_params = no_slot_statement.compile().params.values()
    assert BookingFunnelEventType.no_slot in no_slot_params
    assert start in no_slot_params
    assert end in no_slot_params
    assert 7 in no_slot_params
    context_sql = str(session.statements[4].compile())
    assert "service_ids_key" in context_sql
    assert "duration_minutes" in context_sql
    assert "customers" not in context_sql
    assert aggregate.tracking_gap_count == 0


@pytest.mark.anyio
async def test_unattributed_success_survives_deleted_booking_foreign_key() -> None:
    start = datetime(2026, 7, 1, 0, 0, tzinfo=KYIV_TZ)
    end = datetime(2026, 8, 1, 0, 0, tzinfo=KYIV_TZ)
    session = RecordingSession(
        [
            FakeResult(rows=[]),
            FakeResult(
                rows=[
                    (
                        BookingFunnelEventType.booking_success,
                        None,
                        7,
                        501,
                    ),
                ]
            ),
            FakeResult(rows=[]),
            FakeResult(rows=[]),
        ]
    )

    session.results.extend([FakeResult(scalar=0), FakeResult(rows=[]), FakeResult(rows=[])])
    collapse_session_metric_fixtures(session)
    aggregate = await BookingFunnelService(thresholds()).aggregate(
        session,
        start=start,
        end=end,
        include_latest_digest=False,
    )

    period_sql = str(session.statements[1])
    assert "booking_funnel_events.id" in period_sql
    assert "booking_funnel_events.booking_id" not in period_sql
    assert aggregate.unattributed_booking_successes == 1
    assert aggregate.status == "unavailable"


@pytest.mark.anyio
async def test_no_slot_context_breakdown_has_an_explicit_deterministic_cap() -> None:
    start = datetime(2026, 7, 1, 0, 0, tzinfo=KYIV_TZ)
    end = datetime(2026, 8, 1, 0, 0, tzinfo=KYIV_TZ)
    observed_at = datetime(2026, 7, 15, 12, 0, tzinfo=KYIV_TZ)
    context_rows = [
        (
            date(2027, 4, 8) - timedelta(days=index),
            index + 1,
            f"Майстер {index + 1}",
            None,
            None,
            None,
            1,
            1,
            observed_at,
            observed_at,
        )
        for index in range(251)
    ]
    session = RecordingSession(
        [
            FakeResult(rows=[]),
            FakeResult(
                rows=[(BookingFunnelEventType.no_slot, "session-1", 1, 1)]
            ),
            FakeResult(rows=[]),
            FakeResult(rows=context_rows),
        ]
    )

    session.results.extend([FakeResult(scalar=0), FakeResult(rows=[]), FakeResult(rows=[])])
    collapse_session_metric_fixtures(session)
    aggregate = await BookingFunnelService(thresholds()).aggregate(
        session,
        start=start,
        end=end,
        include_latest_digest=False,
    )

    assert aggregate.no_slot_context_limit == 250
    assert len(aggregate.no_slot_contexts) == 250
    assert aggregate.no_slot_contexts_truncated is True
    assert 251 in session.statements[4].compile().params.values()


def test_funnel_calculations_alerts_and_recommendation_are_deterministic() -> None:
    aggregate = build_funnel_aggregate(
        funnel_counts(
            booking_start=10,
            service_selected=8,
            master_selected=6,
            slot_selected=3,
            contact_entered=2,
            booking_success=1,
            no_slot=3,
            stale_schedule=1,
            booking_error=1,
        ),
        unattributed_booking_successes=0,
        thresholds=thresholds(),
        no_slot_outcomes=BookingFunnelNoSlotOutcomes(
            status="available", affected_sessions=3, booked_sessions=0,
            time_selected_sessions=0, unresolved_sessions=3, pending_sessions=0,
            denominator_sessions=6, unresolved_rate_sessions=3,
            unresolved_rate_percent=Decimal("50.00"),
        ),
    )

    assert aggregate.status == "available"
    assert [item.conversion_percent for item in aggregate.step_to_step_conversion] == [
        Decimal("80.00"),
        Decimal("75.00"),
        Decimal("50.00"),
        Decimal("66.67"),
        Decimal("50.00"),
    ]
    assert [item.count for item in aggregate.drop_offs] == [2, 2, 3, 1, 1]
    alerts = {item.code: item for item in aggregate.operational_alerts}
    assert alerts["no_slot"].count == 3
    assert alerts["no_slot"].rate_percent == Decimal("50.00")
    assert alerts["no_slot"].triggered is True
    assert alerts["stale_schedule"].triggered is False
    assert alerts["booking_error"].triggered is False
    assert aggregate.recommended_action is not None
    assert aggregate.recommended_action.code == "review_availability"
    assert aggregate.recommended_action.based_on == "no_slot"
    assert "10" in aggregate.weekly_insight_uk


def test_operational_recommendation_compares_actual_percentages() -> None:
    aggregate = build_funnel_aggregate(
        funnel_counts(
            booking_start=100,
            service_selected=10,
            master_selected=10,
            slot_selected=10,
            contact_entered=10,
            booking_success=10,
            booking_error=2,
        ),
        unattributed_booking_successes=0,
        thresholds=thresholds(),
        no_slot_denominator_sessions=10,
        booking_error_rate_sessions=2,
    )

    assert aggregate.step_to_step_conversion[0].conversion_percent == Decimal("10.00")
    assert aggregate.recommended_action is not None
    assert aggregate.recommended_action.code == "improve_service_discovery"
    assert aggregate.recommended_action.based_on == "booking_start_to_service_selected"


def test_recovered_empty_searches_do_not_drive_availability_recommendation() -> None:
    aggregate = build_funnel_aggregate(
        funnel_counts(
            booking_start=10, service_selected=10, master_selected=10,
            slot_selected=10, contact_entered=10, booking_success=10, no_slot=8,
        ),
        unattributed_booking_successes=0, thresholds=thresholds(),
        no_slot_rate_sessions=8, no_slot_denominator_sessions=10,
        no_slot_outcomes=BookingFunnelNoSlotOutcomes(
            status="available", affected_sessions=8, booked_sessions=6,
            time_selected_sessions=2, unresolved_sessions=0, pending_sessions=0,
            denominator_sessions=10, unresolved_rate_sessions=0,
            unresolved_rate_percent=Decimal("0.00"),
        ),
    )
    assert aggregate.operational_alerts[0].triggered is True
    assert aggregate.recommended_action is None


def test_unresolved_without_matching_master_baseline_is_not_recommended() -> None:
    aggregate = build_funnel_aggregate(
        funnel_counts(
            booking_start=10, service_selected=10, master_selected=10,
            slot_selected=10, contact_entered=10, booking_success=10, no_slot=8,
        ),
        unattributed_booking_successes=0, thresholds=thresholds(),
        no_slot_rate_sessions=0, no_slot_denominator_sessions=10,
        no_slot_outcomes=BookingFunnelNoSlotOutcomes(
            status="available", affected_sessions=8, booked_sessions=0,
            time_selected_sessions=0, unresolved_sessions=8, pending_sessions=0,
            denominator_sessions=10, unresolved_rate_sessions=0,
            unresolved_rate_percent=Decimal("0.00"),
        ),
    )
    assert aggregate.no_slot_outcomes.unresolved_sessions == 8
    assert aggregate.no_slot_outcomes.unresolved_rate_sessions == 0
    assert aggregate.recommended_action is None


def test_operational_rates_use_matching_sessions_and_do_not_fallback() -> None:
    aggregate = build_funnel_aggregate(
        funnel_counts(
            booking_start=10, service_selected=10, master_selected=10,
            slot_selected=10, contact_entered=10, booking_success=10,
            stale_schedule=4, booking_error=5,
        ),
        unattributed_booking_successes=0, thresholds=thresholds(),
        no_slot_denominator_sessions=10,
        stale_schedule_rate_sessions=2,
        booking_error_rate_sessions=3,
    )
    alerts = {item.code: item for item in aggregate.operational_alerts}
    assert alerts["stale_schedule"].rate_percent == Decimal("20.00")
    assert alerts["booking_error"].rate_percent == Decimal("30.00")
    assert aggregate.recommended_action.based_on == "booking_error"

    unknown = build_funnel_aggregate(
        funnel_counts(booking_start=1, master_selected=1, booking_error=3),
        unattributed_booking_successes=0, thresholds=thresholds(),
    )
    assert next(item for item in unknown.operational_alerts if item.code == "booking_error").rate_percent is None
    assert unknown.recommended_action is None

    unmatched = build_funnel_aggregate(
        funnel_counts(
            booking_start=10, service_selected=10, master_selected=10,
            slot_selected=10, contact_entered=10, booking_success=10,
            booking_error=5,
        ),
        unattributed_booking_successes=0, thresholds=thresholds(),
        no_slot_denominator_sessions=10,
        booking_error_rate_sessions=0,
    )
    assert next(item for item in unmatched.operational_alerts if item.code == "booking_error").triggered
    assert unmatched.recommended_action is None


def test_funnel_conversion_uses_same_session_intersections() -> None:
    aggregate = build_funnel_aggregate(
        funnel_counts(
            booking_start=2,
            service_selected=2,
            master_selected=1,
            slot_selected=1,
            contact_entered=1,
            booking_success=1,
        ),
        transition_counts={
            (
                BookingFunnelEventType.booking_start,
                BookingFunnelEventType.service_selected,
            ): 0,
            (
                BookingFunnelEventType.service_selected,
                BookingFunnelEventType.master_selected,
            ): 1,
            (
                BookingFunnelEventType.master_selected,
                BookingFunnelEventType.slot_selected,
            ): 1,
            (
                BookingFunnelEventType.slot_selected,
                BookingFunnelEventType.contact_entered,
            ): 1,
            (
                BookingFunnelEventType.contact_entered,
                BookingFunnelEventType.booking_success,
            ): 1,
        },
        overall_success_sessions=0,
        tracking_gaps={
            (
                BookingFunnelEventType.booking_start,
                BookingFunnelEventType.service_selected,
            ): 2,
        },
        unattributed_booking_successes=0,
        thresholds=thresholds(),
    )

    first_transition = aggregate.step_to_step_conversion[0]
    assert first_transition.from_count == 2
    assert first_transition.to_count == 0
    assert first_transition.conversion_percent == Decimal("0.00")
    assert aggregate.overall_conversion is not None
    assert aggregate.overall_conversion.succeeded == 0
    assert aggregate.overall_conversion.conversion_percent == Decimal("0.00")
    assert aggregate.status == "partial"
    assert aggregate.tracking_gap_count == 2


def test_empty_and_incomplete_funnel_states_do_not_fabricate_conversion_data() -> None:
    empty = build_funnel_aggregate(
        funnel_counts(),
        unattributed_booking_successes=0,
        thresholds=thresholds(),
    )
    assert empty.status == "empty"
    assert empty.steps == []
    assert empty.overall_conversion is None
    assert empty.operational_alerts == []
    assert empty.no_slot_dates == []
    assert empty.no_slot_contexts == []
    assert empty.no_slot_contexts_truncated is False
    assert empty.no_slot_unknown_date_count == 0
    assert empty.recommended_action is None

    incomplete = build_funnel_aggregate(
        funnel_counts(service_selected=4, booking_success=1),
        unattributed_booking_successes=1,
        thresholds=thresholds(),
    )
    assert incomplete.status == "unavailable"
    assert incomplete.overall_conversion is not None
    assert incomplete.overall_conversion.status == "unavailable"
    assert incomplete.overall_conversion.conversion_percent is None

    unattributed_only = build_funnel_aggregate(
        funnel_counts(),
        unattributed_booking_successes=2,
        thresholds=thresholds(),
    )
    assert unattributed_only.status == "unavailable"
    assert unattributed_only.unattributed_booking_successes == 2
    assert unattributed_only.overall_conversion is not None
    assert unattributed_only.overall_conversion.conversion_percent is None


class StubAggregateService(BookingFunnelService):
    def __init__(self, aggregate):
        super().__init__(thresholds())
        self.aggregate_result = aggregate
        self.aggregate_calls = 0

    async def aggregate(self, *args, **kwargs):
        self.aggregate_calls += 1
        return self.aggregate_result


@pytest.mark.anyio
async def test_weekly_digest_only_reads_summary_metrics_and_late_outcomes():
    session = RecordingSession([
        FakeResult(scalar=None),
        FakeResult(rows=[(0,) * 17]),
        FakeResult(rows=[(0,) * 8]),
        FakeResult(rows=[(0,) * 6]),
    ])
    result = await BookingFunnelService(thresholds()).generate_latest_completed_week(
        session, now=datetime(2026, 7, 22, 12, tzinfo=KYIV_TZ),
    )
    assert result.digest.data_status == "empty"
    assert not session.results
    assert len(session.statements) == 4


@pytest.mark.anyio
async def test_weekly_digest_persists_recommendation_and_completed_kyiv_week() -> None:
    aggregate = build_funnel_aggregate(
        funnel_counts(
            booking_start=10,
            service_selected=8,
            master_selected=6,
            slot_selected=3,
            contact_entered=2,
            booking_success=1,
            no_slot=3,
        ),
        unattributed_booking_successes=0,
        thresholds=thresholds(),
        no_slot_outcomes=BookingFunnelNoSlotOutcomes(
            status="available", affected_sessions=3, booked_sessions=0,
            time_selected_sessions=0, unresolved_sessions=3, pending_sessions=0,
            denominator_sessions=6, unresolved_rate_sessions=3,
            unresolved_rate_percent=Decimal("50.00"),
        ),
    )
    service = StubAggregateService(aggregate)
    session = RecordingSession([FakeResult(scalar=None)])

    result = await service.generate_latest_completed_week(
        session,
        now=datetime(2026, 7, 22, 12, 0, tzinfo=KYIV_TZ),
    )

    assert isinstance(result, WeeklyDigestResult)
    assert result.created is True
    assert result.digest.period_start == date(2026, 7, 13)
    assert result.digest.period_end == date(2026, 7, 19)
    assert result.digest.recommended_action_code == "review_availability"
    assert result.digest.payload_json["recommended_action"]["based_on"] == "no_slot"
    assert session.commits == 1
    assert service.aggregate_calls == 1


@pytest.mark.anyio
async def test_weekly_digest_recalculates_existing_period_as_attempts_mature() -> None:
    existing = BookingFunnelWeeklyDigest(
        id=41,
        period_start=date(2026, 7, 13),
        period_end=date(2026, 7, 19),
        generated_at=datetime(2026, 7, 20, 1, 0, tzinfo=KYIV_TZ),
        data_status="empty",
        insight_uk="Немає подій.",
        payload_json={"calculation_version": 2},
    )
    aggregate = build_funnel_aggregate(
        funnel_counts(),
        unattributed_booking_successes=0,
        thresholds=thresholds(),
    )
    service = StubAggregateService(aggregate)
    session = RecordingSession([FakeResult(scalar=existing)])

    result = await service.generate_latest_completed_week(
        session,
        now=datetime(2026, 7, 22, 12, 0, tzinfo=KYIV_TZ),
    )

    assert isinstance(result, WeeklyDigestResult)
    assert result.created is False
    assert result.digest.id == 41
    assert service.aggregate_calls == 1
    assert result.digest.generated_at == datetime(2026, 7, 22, 12, 0, tzinfo=KYIV_TZ)
    assert result.digest.payload_json["calculation_version"] == 3
    assert session.commits == 1


def test_openapi_exposes_public_event_contract_and_dashboard_funnel() -> None:
    from app.main import app

    schema = app.openapi()
    public_operation = schema["paths"]["/api/v1/public/booking-funnel/events"]["post"]
    dashboard_schema = schema["components"]["schemas"]["AdminDashboardStatisticsResponse"]

    assert public_operation["summary"] == "Record a privacy-safe booking funnel event"
    public_event_schema = schema["components"]["schemas"]["PublicBookingFunnelEventCreate"]
    assert "target_date" in public_event_schema["properties"]
    assert "service_ids" in public_event_schema["properties"]
    assert "duration_minutes" in public_event_schema["properties"]
    assert "booking_funnel" in dashboard_schema["properties"]
    aggregate_schema = schema["components"]["schemas"]["BookingFunnelAggregate"]
    assert "no_slot_dates" in aggregate_schema["properties"]
    assert "no_slot_contexts" in aggregate_schema["properties"]
    no_slot_context_schema = schema["components"]["schemas"]["BookingFunnelNoSlotContextMetric"]
    assert "duration_minutes" in no_slot_context_schema["properties"]
    assert "no_slot_contexts_truncated" in aggregate_schema["properties"]
    assert "no_slot_unknown_date_count" in aggregate_schema["properties"]
    assert "no_slot_outcomes" in aggregate_schema["properties"]
    assert "funnel_session_id" in schema["components"]["schemas"]["PublicBookingCreate"]["properties"]
