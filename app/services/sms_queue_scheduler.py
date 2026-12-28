"""Persistent SMSClub queue workers; all concurrency admission is in PostgreSQL."""
import asyncio
import logging
from asyncio import TaskGroup, timeout
from datetime import UTC, datetime

from app.core.config import settings
from app.core.job_metrics import job_iteration, job_metrics_enabled, observe_queue, record_poll
from app.services.sms_queue import SmsQueueService
from app.services.campaign_runtime import worker_iteration_succeeded

logger = logging.getLogger(__name__)


async def _sample_queue(queue: SmsQueueService) -> None:
    try:
        async with timeout(5):
            observe_queue(*await queue.ready_queue_stats())
    except Exception as exc:
        logger.warning("SMS queue measurement failed", extra={"error_type": type(exc).__name__})


async def run_sms_queue_worker() -> None:
    queue = SmsQueueService()
    loop = asyncio.get_running_loop()
    next_projection_check = 0.0
    next_balance = 0.0
    next_sample = 0.0
    sample = None
    # Cancellation drains the separate sample session before the worker exits.
    async with TaskGroup() as samples:
        while True:
            # Back off empty polls without changing active batches or OTP result polling.
            delay = max(1.0, settings.sms_queue_poll_seconds)
            try:
                with job_iteration("sms-queue-worker"):
                    # Only the recovery scan touches terminal history. Keep OTP,
                    # expiration and lease checks at the configured polling rate.
                    now = loop.time()
                    if now >= next_balance and settings.sms_provider == "smsclub" and settings.sms_club_token:
                        next_balance = now + 900
                        await queue.enqueue("balance", {}, priority=0,
                                            idempotency_key=f"account-snapshot:{int(datetime.now(UTC).timestamp()) // 900}")
                    check_projections = now >= next_projection_check
                    has_work = await queue.has_due_work(check_projections=check_projections)
                    record_poll(has_work)
                    if job_metrics_enabled() and loop.time() >= next_sample and (sample is None or sample.done()):
                        next_sample = loop.time() + 60.0
                        sample = samples.create_task(_sample_queue(queue))
                    if has_work:
                        delay = settings.sms_queue_poll_seconds
                        remaining = settings.sms_queue_batch_size
                        while remaining:
                            width = min(remaining, settings.sms_queue_concurrency)
                            outcomes = await asyncio.gather(*(queue.process_one() for _ in range(width)))
                            remaining -= width
                            if not any(outcomes):
                                break
                    if check_projections:
                        next_projection_check = now + 1.0
                    worker_iteration_succeeded("sms-queue-worker")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                # Never log provider payloads, OTPs or bound SQL message bodies.
                logger.error("SMS queue worker iteration failed", extra={"error_type": type(exc).__name__})
            await asyncio.sleep(delay)
