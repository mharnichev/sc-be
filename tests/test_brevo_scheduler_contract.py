"""Bounded durable retry polling and configured-only application lifecycle."""
import asyncio
from types import SimpleNamespace

import pytest

from app import main
from app.services import brevo_scheduler
from app.services.brevo import BrevoContactSyncService
from tests.test_lifespan_scheduler_contract import (
    FLAGS, anyio_backend, schedulers, shutdown_trace, startup_trace,
)


pytestmark = pytest.mark.anyio


@pytest.fixture
def sync_service(monkeypatch):
    class Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def execute(self, statement):
            sql = str(statement.compile(compile_kwargs={"literal_binds": True}))
            size = int(sql.rsplit("LIMIT ", 1)[1])
            return SimpleNamespace(all=lambda: [(i, f"{i}@example.test") for i in range(size)])

    service = BrevoContactSyncService(session_factory=Session)
    monkeypatch.setattr(service, "is_configured", lambda: True)
    return service


@pytest.mark.parametrize("limit,expected", [(0, 0), (1, 1), (5, 5), (100, 20)])
async def test_pending_contacts_bound_parallelism_and_isolate_errors(sync_service, monkeypatch, limit, expected):
    calls = []
    active = peak = 0

    async def sync(subscription_id, *, wait_for_lock, email_hint):
        assert email_hint == f"{subscription_id}@example.test"
        nonlocal active, peak
        calls.append((subscription_id, wait_for_lock))
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0)
        active -= 1
        if subscription_id == 2:
            raise RuntimeError("synthetic contact failure")
        return subscription_id != 1  # busy contact

    monkeypatch.setattr(sync_service, "_sync_subscription", sync)
    processed = await sync_service.sync_pending(limit)
    assert sorted(calls) == [(contact, False) for contact in range(expected)]
    assert processed == len(set(range(expected)) - {1, 2})
    assert peak == min(2, expected)


@pytest.mark.parametrize("cancel_worker", [False, True])
async def test_pending_contacts_drain_on_cancellation(sync_service, monkeypatch, cancel_worker):
    started = []
    finished = []
    ready = asyncio.Event()

    async def sync(subscription_id, *, wait_for_lock, email_hint):
        assert email_hint == f"{subscription_id}@example.test"
        started.append(subscription_id)
        if len(started) == 2:
            ready.set()
        try:
            if cancel_worker and subscription_id == 0:
                await ready.wait()
                raise asyncio.CancelledError
            await asyncio.Event().wait()
        finally:
            await asyncio.sleep(0)
            finished.append(subscription_id)

    monkeypatch.setattr(sync_service, "_sync_subscription", sync)
    async with asyncio.timeout(2):
        task = asyncio.create_task(sync_service.sync_pending())
        await ready.wait()
        if not cancel_worker:
            task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert sorted(started) == sorted(finished) == [0, 1]


@pytest.mark.parametrize("configured,first_failure", [(False, False), (True, False), (True, True)])
async def test_retry_poll_is_bounded_independent_and_survives_one_failed_iteration(
    monkeypatch, configured, first_failure,
):
    sleeps = []
    calls = []

    async def sleep(seconds):
        sleeps.append(seconds)
        if len(sleeps) == 3:
            raise asyncio.CancelledError

    async def sync_pending(*, limit):
        calls.append(limit)
        if first_failure and len(calls) == 1:
            raise RuntimeError("Synthetic retry storage failure")

    monkeypatch.setattr(brevo_scheduler, "asyncio", SimpleNamespace(
        sleep=sleep, CancelledError=asyncio.CancelledError,
    ))
    monkeypatch.setattr(brevo_scheduler, "brevo_contact_sync_service", SimpleNamespace(
        is_configured=lambda: configured, sync_pending=sync_pending,
    ))
    with pytest.raises(asyncio.CancelledError):
        await brevo_scheduler.run_brevo_sync_scheduler()
    assert sleeps == [30, 30, 30]
    assert calls == ([20, 20] if configured else [])


async def test_retry_worker_cancellation_is_propagated_without_another_poll(monkeypatch):
    events = []

    async def sleep(seconds):
        events.append(("sleep", seconds))

    async def sync_pending(*, limit):
        events.append(("sync", limit))
        raise asyncio.CancelledError

    monkeypatch.setattr(brevo_scheduler, "asyncio", SimpleNamespace(
        sleep=sleep, CancelledError=asyncio.CancelledError,
    ))
    monkeypatch.setattr(brevo_scheduler, "brevo_contact_sync_service", SimpleNamespace(
        is_configured=lambda: True, sync_pending=sync_pending,
    ))
    with pytest.raises(asyncio.CancelledError):
        await brevo_scheduler.run_brevo_sync_scheduler()
    assert events == [("sleep", 30), ("sync", 20)]


@pytest.mark.parametrize("enabled,key", [(False, "synthetic"), (True, None), (True, "synthetic")])
async def test_lifespan_starts_brevo_only_when_configured_and_cancels_it_last(schedulers, monkeypatch, enabled, key):
    for flag in FLAGS:
        setattr(schedulers.settings, flag, False)
    schedulers.settings.brevo_sync_enabled = enabled
    schedulers.settings.brevo_api_key = key
    monkeypatch.setattr(main, "run_brevo_sync_scheduler", schedulers.factory("run_brevo_sync_scheduler"))
    expected = [(None, "run_customer_activity_notification_scheduler", "customer-activity-notification-scheduler", False)]
    if enabled and key:
        expected.append((None, "run_brevo_sync_scheduler", "brevo-contact-sync-scheduler", False))
    async with main.lifespan(None):
        assert schedulers.events == startup_trace(expected)
        assert [task.name for task in schedulers.tasks] == [spec[2] for spec in expected]
    assert schedulers.events == startup_trace(expected) + shutdown_trace(expected)
    assert all(task.cancelled and task.awaited for task in schedulers.tasks)
