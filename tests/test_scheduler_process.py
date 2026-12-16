"""Cancellation and restart contracts for the dedicated scheduler."""
import asyncio

import pytest

from app import scheduler


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.mark.anyio
async def test_term_drains_only_current_reminder_batch(monkeypatch):
    stopping = asyncio.Event()
    entered = asyncio.Event()
    release = asyncio.Event()
    calls = []

    async def send():
        calls.append("started")
        entered.set()
        await release.wait()
        calls.append("completed")

    monkeypatch.setattr(scheduler, "send_reminders", send)
    task = asyncio.create_task(scheduler.reminder_loop(stopping, 300))
    await asyncio.wait_for(entered.wait(), 1)
    stopping.set()
    task.cancel()
    await asyncio.sleep(0)
    assert not task.done()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 1)
    assert calls == ["started", "completed"]


@pytest.mark.anyio
async def test_failed_scheduler_exits_for_supervisor_restart(monkeypatch):
    async def exit_job():
        return

    async def fake_acquire(self):
        return True

    monkeypatch.setattr(scheduler, "configured_schedulers", lambda: [("test", exit_job)])
    monkeypatch.setattr(scheduler, "send_reminders", exit_job)
    monkeypatch.setattr("app.core.background_workers.PostgresOwnerLease.acquire", fake_acquire)
    with pytest.raises(RuntimeError, match="job exited"):
        await asyncio.wait_for(scheduler.supervise(asyncio.Event()), 2)
