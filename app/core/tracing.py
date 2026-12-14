"""Internal latency diagnostics. Never record URLs, SQL text or bind values."""
from __future__ import annotations

import asyncio
import logging
from contextvars import ContextVar
from dataclasses import dataclass, field
from hashlib import sha256
from time import perf_counter

from sqlalchemy.pool import AsyncAdaptedQueuePool

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class RequestTrace:
    acquire: dict[str, float] = field(default_factory=dict)
    queries: int = 0
    sql: float = 0
    longest: float = 0
    longest_statement: str = "-"
    pool: str = "-"


job: ContextVar[str] = ContextVar("background_job", default="-")
current: ContextVar[RequestTrace | None] = ContextVar("api_trace", default=None)


class TracedPool(AsyncAdaptedQueuePool):
    """Include queueing, connection setup and pre-ping, even on timeout."""

    def connect(self):
        started = perf_counter()
        try:
            return super().connect()
        finally:
            elapsed = perf_counter() - started
            trace = current.get()
            if trace is not None:
                trace.acquire[self.logging_name] = trace.acquire.get(self.logging_name, 0) + elapsed
            if elapsed >= .2:
                logger.warning("pool_acquire pool=%s ms=%.1f busy=%d job=%s",
                               self.logging_name, elapsed * 1000, self.checkedout(), job.get())


def record_sql(pool: str, statement: str, elapsed: float) -> None:
    trace = current.get()
    if trace is not None:
        trace.queries += 1
        trace.sql += elapsed
        if elapsed > trace.longest:
            trace.longest = elapsed
            trace.pool = pool
            # Keep one compiled statement reference until the request ends.
            trace.longest_statement = statement
    if elapsed >= .2:
        logger.warning("slow_sql pool=%s ms=%.1f query_id=%s job=%s",
                       pool, elapsed * 1000, query_id(statement), job.get())


def query_id(statement: str) -> str:
    return sha256(statement.encode()).hexdigest()[:12] if statement != "-" else "-"


async def monitor_loop(observe) -> None:
    while True:
        started = perf_counter()
        await asyncio.sleep(.1)
        delay = max(0, perf_counter() - started - .1)
        observe(delay)
        if delay >= .1:
            logger.warning("event_loop_lag ms=%.1f", delay * 1000)
