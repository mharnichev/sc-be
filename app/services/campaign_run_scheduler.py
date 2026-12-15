"""Opt-in scheduler for manually configured campaign runs only."""
from __future__ import annotations

import asyncio
import logging

from app.core.job_metrics import job_iteration, record_items, record_poll
from app.core.config import settings
from app.core.database import AsyncSessionLocal
from app.services.campaign_runs import campaign_run_service
from app.services.campaign_runtime import worker_iteration_succeeded

logger = logging.getLogger(__name__)


async def run_campaign_scheduler() -> None:
    while True:
        await asyncio.sleep(settings.campaign_run_scheduler_interval_seconds)
        try:
            with job_iteration("campaign-run-scheduler"):
                async with AsyncSessionLocal() as session:
                    runs = await campaign_run_service.process_due_runs(session)
                    record_items("runs_selected", runs)
                    messages = await campaign_run_service.process_run_messages(session)
                    record_items("messages_selected", messages)
                    record_poll(bool(runs or messages))
                worker_iteration_succeeded("campaign-run-scheduler")
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Campaign run scheduler iteration failed")
