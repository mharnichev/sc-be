"""One supervised job owner, independent of HTTP workers and API slot changes."""
from __future__ import annotations

import asyncio
from contextlib import ExitStack
import logging
import os
import signal
from functools import partial

from sentry_sdk.crons import monitor

from app.core.background_workers import BackgroundWorkers
from app.core.config import settings
from app.core.database import engine
from app.core.migration_readiness import main as check_schema
from app.main import configured_schedulers
from app.utils import send_booking_sms_reminders as reminders
from app.services.published_barber_media import publication_loop
from app.services.published_product_media import product_publication_loop

logger = logging.getLogger(__name__)


async def send_reminders() -> None:
    with monitor(monitor_slug=reminders.CRON_MONITOR_SLUG, monitor_config=reminders.cron_monitor_config()):
        sent = await reminders.run()
    logger.info("booking_reminders sent=%d", sent)


async def reminder_loop(stopping: asyncio.Event, interval: int) -> None:
    while not stopping.is_set():
        delivery = asyncio.create_task(send_reminders())
        try:
            await asyncio.shield(delivery)
        except asyncio.CancelledError:
            # Drain a normal SIGTERM while we still hold the lease. A lease
            # failure instead stops the batch along with the other jobs.
            if not stopping.is_set():
                delivery.cancel()
            await asyncio.gather(delivery, return_exceptions=True)
            raise
        except Exception:
            logger.exception("Booking reminder batch failed")
        await asyncio.sleep(interval)


async def supervise(stopping: asyncio.Event) -> None:
    interval = int(os.getenv("BOOKING_SMS_REMINDER_INTERVAL_SECONDS") or "300")
    if interval < 1:
        raise ValueError("Booking reminder interval must be positive")
    jobs = configured_schedulers()
    jobs.append(("barber-media-publication", partial(publication_loop, stopping)))
    jobs.append(("product-media-publication", partial(product_publication_loop, stopping)))
    jobs.append(("booking-sms-reminders", partial(reminder_loop, stopping, interval)))
    async with BackgroundWorkers(
        jobs, require_ownership=True, heartbeat_seconds=settings.background_owner_heartbeat_seconds,
    ) as workers:
        if workers.monitor is None:
            raise RuntimeError("Cannot start scheduler without exclusive ownership")
        stop = asyncio.create_task(stopping.wait())
        try:
            await asyncio.wait((stop, workers.monitor), return_when=asyncio.FIRST_COMPLETED)
            if workers.monitor.done():
                raise RuntimeError("Scheduler lost ownership or a job exited")
        finally:
            stop.cancel()
            await asyncio.gather(stop, return_exceptions=True)


async def main() -> None:
    stopping = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stopping.set)
    try:
        await supervise(stopping)
    finally:
        await engine.dispose()


if __name__ == "__main__":
    if not settings.background_workers_enabled or check_schema():
        raise SystemExit(1)
    with ExitStack() as stack:
        if os.getenv("API_METRICS_PORT") and os.getenv("PROMETHEUS_MULTIPROC_DIR"):
            from app.core.metrics import ApiMetrics

            ApiMetrics(None, port=int(os.environ["API_METRICS_PORT"]),
                       engines={"main": engine}).instrument(stack)
        asyncio.run(main())
