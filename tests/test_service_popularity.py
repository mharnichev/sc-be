from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.core.config import settings
from app.core.database import OperationalSession
from app.models.booking import BarberService, BaseService, BookingServiceItem, BookingStatus, Master
from app.services.service_popularity import ServicePopularityService, calculate_popularity_ranks, is_refresh_due
from tests.test_segments_integration import add_booking, add_customer, anyio_backend, database  # noqa: F401


def test_service_popularity_ranks_completed_booking_counts() -> None:
    assert calculate_popularity_ranks({1: 3, 2: 12, 3: 0, 4: 7}) == {
        2: 1,
        4: 2,
        1: 3,
    }


def test_service_popularity_ranks_ties_deterministically() -> None:
    assert calculate_popularity_ranks({7: 4, 3: 4}) == {
        3: 1,
        7: 2,
    }


def test_service_popularity_refresh_is_due_monthly() -> None:
    now = datetime(2026, 7, 26, 12, 0, tzinfo=UTC)

    assert not is_refresh_due(now - timedelta(days=29), now, 30)
    assert is_refresh_due(now - timedelta(days=30), now, 30)
    assert is_refresh_due(None, now, 30)


@pytest.mark.anyio
async def test_service_popularity_refresh_preserves_global_ranks_and_booking_filters(database, monkeypatch):
    monkeypatch.setattr("app.services.popularity_cache._CACHE_BATCH_SIZE", 2)
    monkeypatch.setattr(settings, "service_popularity_window_days", 30)
    sessions = async_sessionmaker(database.kw["bind"], sync_session_class=OperationalSession, expire_on_commit=False)
    now = datetime(2026, 7, 26, 12, tzinfo=UTC)
    start = now - timedelta(days=30)
    original = start - timedelta(days=1)
    async with sessions() as session:
        customer = await add_customer(session)
        master, other = Master(full_name="First"), Master(full_name="Second")
        bases = [
            BaseService(id=i, name=f"Base {i}", duration_minutes=30, price=100, is_active=i != 4,
                        popularity_rank=99, popularity_booking_count_30d=99, updated_at=original)
            for i in range(1, 6)
        ]
        session.add_all([master, other, *bases])
        await session.flush()
        services = [
            BarberService(master_id=master.id, base_service_id=base.id, name=base.name, duration_minutes=30, price=100)
            for base in bases
        ]
        duplicate = BarberService(master_id=other.id, base_service_id=bases[0].id, name="Alternate",
                                  duration_minutes=30, price=100)
        custom = BarberService(master_id=master.id, name="Custom", duration_minutes=30, price=100)
        session.add_all([*services, duplicate, custom])
        await session.flush()
        first, second, popular, inactive, excluded = services

        async def visit(when, *items, status=BookingStatus.completed, archived=False):
            booking = await add_booking(session, customer, when + timedelta(minutes=30),
                                        master=master, service=items[0], status=status)
            if archived:
                booking.archived_at = now
            session.add_all([
                BookingServiceItem(booking_id=booking.id, service_id=item.id, position=i, price_amount=100)
                for i, item in enumerate(items)
            ])

        await visit(start, first, duplicate, popular, inactive)
        await visit(now, second, popular, inactive)
        await visit(now - timedelta(days=1), inactive, custom)
        await visit(start - timedelta(microseconds=1), excluded)
        await visit(now + timedelta(microseconds=1), excluded)
        await visit(now - timedelta(days=2), excluded, status=BookingStatus.cancelled)
        await visit(now - timedelta(days=3), excluded, archived=True)
        await session.commit()

    async with sessions() as session:
        assert await ServicePopularityService().refresh_if_due(session, now=now, force=True)
    async with sessions() as session:
        rows = (await session.scalars(select(BaseService).order_by(BaseService.id))).all()
        assert [(row.popularity_booking_count_30d, row.popularity_rank) for row in rows] == [
            (1, 2), (1, 3), (2, 1), (3, None), (0, None),
        ]
        assert all(row.popularity_calculated_at == now and row.updated_at == original for row in rows)
