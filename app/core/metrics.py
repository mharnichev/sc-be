from __future__ import annotations

import asyncio
import logging
import os
from contextlib import ExitStack, suppress
from threading import Lock
from time import perf_counter

from prometheus_client import CollectorRegistry, Gauge, Histogram, start_http_server
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncEngine
from starlette.datastructures import MutableHeaders
from starlette.requests import ClientDisconnect
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.core.job_metrics import collect_jobs, count_job_query, create_job_metrics, current_job_name
from app.core.tracing import RequestTrace, current, job, monitor_loop, query_id, record_sql

logger = logging.getLogger(__name__)


# Nested FastAPI routers expose only the leaf template on scope["route"].
_TIMED_HANDLERS = {
    "healthcheck", "list_public_masters", "list_public_service_catalog",
    "list_catalog", "get_product_by_slug",
}


class ApiMetrics:
    def __init__(self, app: ASGIApp, *, port: int | None, engines: dict[str, AsyncEngine]):
        self.app = app
        self.port = port
        self.engines = engines
        self.registry = CollectorRegistry()
        self.jobs = create_job_metrics(self.registry)
        self.lag = Histogram("soulcuts_event_loop_lag_seconds", "Delay beyond scheduled wakeup",
                             registry=self.registry)
        self.acquire = Histogram("soulcuts_db_request_acquire_seconds", "Total pool acquisition per request",
                                 ("pool",), registry=self.registry)
        self.http = Histogram(
            "soulcuts_http_request_duration_seconds", "Time through final response body",
            ("route", "method", "status_class"), registry=self.registry,
            buckets=(.005, .01, .025, .05, .075, .1, .15, .25, .5, .75, 1, 2, 5, 10, 30),
        )
        self.sql = Histogram(
            "soulcuts_db_query_duration_seconds", "SQLAlchemy cursor execution time",
            ("pool", "outcome"), registry=self.registry,
            buckets=(.0005, .001, .0025, .005, .01, .025, .05, .1, .25, .5, 1, 2, 5, 10),
        )
        self.busy_by_job = Gauge(
            "soulcuts_db_connections_checked_out_by_job", "Connections held by checkout owner",
            ("pool", "job"), registry=self.registry, multiprocess_mode="livesum",
        )
        self.hold = Histogram(
            "soulcuts_db_connection_hold_seconds", "Seconds from pool checkout to return, invalidation or detach",
            ("pool", "job"), registry=self.registry,
            buckets=(.001, .005, .01, .025, .05, .1, .25, .5, 1, 2, 5, 10, 30, 60, 120, 300, 600),
        )
        self.busy = Gauge("soulcuts_db_connections_checked_out", "Connections held by API",
                          ("pool",), registry=self.registry, multiprocess_mode="livesum")
        for name in engines:
            self.busy.labels(name)

    def instrument(self, stack: ExitStack) -> None:
        if self.port is not None:
            stack.enter_context(collect_jobs(self.jobs))
        for name, engine in self.engines.items():
            self._listen(stack, name, engine)

    def _listen(self, stack: ExitStack, name: str, engine: AsyncEngine) -> None:
        success = self.sql.labels(name, "ok")
        failure = self.sql.labels(name, "error")

        def checkout(dbapi, connection, proxy):
            connection.info["trace_lease"] = (perf_counter(), job.get())

        def checkin(dbapi, connection):
            lease = connection.info.pop("trace_lease", None)
            if lease and (held := perf_counter() - lease[0]) >= .5:
                logger.warning("connection_held pool=%s ms=%.1f job=%s", name, held * 1000, lease[1])

        # A cancellation may return a connection from a different task. Attribute
        # both metrics to the owner at checkout, even when checkin has no DBAPI connection.
        active: dict[int, tuple[str, float]] = {}
        lock = Lock()

        def job_checkout(dbapi_connection, connection_record, connection_proxy):
            job = current_job_name() or "other"
            with lock:
                key = id(connection_record)
                if key not in active:
                    active[key] = (job, perf_counter())
                    self.busy.labels(name).inc()
                    self.busy_by_job.labels(name, job).inc()

        def release(dbapi_connection, connection_record, exception=None):
            with lock:
                # Hard invalidation can be followed by a second checkin event.
                held = active.pop(id(connection_record), None)
                if held is not None:
                    job, started = held
                    self.busy.labels(name).dec()
                    self.busy_by_job.labels(name, job).dec()
                    self.hold.labels(name, job).observe(perf_counter() - started)

        @stack.callback
        def clear_active():
            # The listener lifetime may end before a checkout does.
            with lock:
                for job, _ in active.values():
                    self.busy.labels(name).dec()
                    self.busy_by_job.labels(name, job).dec()
                active.clear()

        def before(conn, cursor, statement, parameters, context, executemany):
            count_job_query()
            context._soulcuts_start = perf_counter()

        def after(conn, cursor, statement, parameters, context, executemany):
            elapsed = perf_counter() - context._soulcuts_start
            if self.port is not None:
                success.observe(elapsed)
            record_sql(name, statement, elapsed)

        def error(exception_context):
            start = getattr(exception_context.execution_context, "_soulcuts_start", None)
            if start is not None:
                elapsed = perf_counter() - start
                if self.port is not None:
                    failure.observe(elapsed)
                record_sql(name, exception_context.statement or "-", elapsed)

        for hook, callback in (("checkout", checkout), ("checkin", checkin),
                               ("before_cursor_execute", before), ("after_cursor_execute", after),
                               ("handle_error", error), ("checkout", job_checkout), ("checkin", release),
                               ("invalidate", release), ("detach", release)):
            event.listen(engine.sync_engine, hook, callback)
            stack.callback(event.remove, engine.sync_engine, hook, callback)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "lifespan":
            with ExitStack() as stack:
                try:
                    self.instrument(stack)
                    server = None
                    if self.port is not None and not os.getenv("PROMETHEUS_MULTIPROC_DIR"):
                        server, _ = start_http_server(self.port, addr="127.0.0.1", registry=self.registry)
                except Exception:
                    await send({"type": "lifespan.startup.failed", "message": "Cannot start API metrics"})
                    raise
                monitor = asyncio.create_task(monitor_loop(self.lag.observe), name="api-loop-lag")
                try:
                    await self.app(scope, receive, send)
                finally:
                    monitor.cancel()
                    with suppress(asyncio.CancelledError):
                        await monitor
                    if server is not None:
                        await asyncio.to_thread(server.shutdown)
                        server.server_close()
            return
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        started = perf_counter()
        trace = RequestTrace()
        token = current.set(trace)
        status = None
        recorded = False

        def record(status_class: str) -> None:
            nonlocal recorded
            recorded = True
            route = getattr(scope.get("route"), "path", None) or "unmatched"
            method = scope["method"]
            if method not in {"GET", "HEAD", "POST", "PUT", "DELETE", "PATCH", "OPTIONS"}:
                method = "OTHER"
            elapsed = perf_counter() - started
            if self.port is not None:
                self.http.labels(route, method, status_class).observe(elapsed)
                for pool, duration in trace.acquire.items():
                    self.acquire.labels(pool).observe(duration)
            if elapsed >= .3:
                logger.warning(
                    "slow_request method=%s route=%s handler=%s status=%s ms=%.1f main_acquire_ms=%.1f "
                    "ingress_acquire_ms=%.1f queries=%d sql_ms=%.1f longest_ms=%.1f pool=%s query_id=%s",
                    method, route, getattr(scope.get("endpoint"), "__name__", "-"), status, elapsed * 1000,
                    trace.acquire.get("main", 0) * 1000,
                    trace.acquire.get("ingress", 0) * 1000, trace.queries, trace.sql * 1000,
                    trace.longest * 1000, trace.pool, query_id(trace.longest_statement),
                )

        async def capture(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                if (scope["method"] == "GET" and status == 200
                        and scope["path"].startswith("/api/v1/public/")
                        and getattr(scope.get("endpoint"), "__name__", None) in _TIMED_HANDLERS):
                    headers = scope.get("headers", ())
                    if ((b"x-soulcuts-timing", b"1") in headers
                            and not any(k in (b"cookie", b"authorization") for k, _ in headers)):
                        response = MutableHeaders(scope=message)
                        response["cache-control"] = "private, no-store"
                        response["server-timing"] = (
                            f"api;dur={(perf_counter() - started) * 1000:.1f}, "
                            f"pool;dur={sum(trace.acquire.values()) * 1000:.1f}, "
                            f"sql;dur={trace.sql * 1000:.1f}, longest;dur={trace.longest * 1000:.1f}"
                        )
            await send(message)
            if message["type"] == "http.response.body" and not message.get("more_body") and not recorded:
                record(f"{status // 100}xx" if status else "incomplete")

        try:
            await self.app(scope, receive, capture)
        except (asyncio.CancelledError, ClientDisconnect, BrokenPipeError, ConnectionResetError):
            raise
        except Exception:
            if not recorded and status is None:
                record("5xx")
            raise
        finally:
            current.reset(token)
            if not recorded:
                record("incomplete")
