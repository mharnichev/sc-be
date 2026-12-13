from __future__ import annotations

import asyncio
from contextlib import ExitStack
from time import perf_counter

from prometheus_client import CollectorRegistry, Gauge, Histogram, start_http_server
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncEngine
from starlette.requests import ClientDisconnect
from starlette.types import ASGIApp, Message, Receive, Scope, Send


class ApiMetrics:
    def __init__(self, app: ASGIApp, *, port: int, engines: dict[str, AsyncEngine]):
        self.app = app
        self.port = port
        self.engines = engines
        self.registry = CollectorRegistry()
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
        busy = Gauge("soulcuts_db_connections_checked_out", "Connections held by API",
                     ("pool",), registry=self.registry)
        for name, engine in engines.items():
            busy.labels(name).set_function(lambda engine=engine: engine.sync_engine.pool.checkedout())

    def _listen(self, stack: ExitStack, name: str, engine: AsyncEngine) -> None:
        success = self.sql.labels(name, "ok")
        failure = self.sql.labels(name, "error")

        def before(conn, cursor, statement, parameters, context, executemany):
            context._soulcuts_start = perf_counter()

        def after(conn, cursor, statement, parameters, context, executemany):
            success.observe(perf_counter() - context._soulcuts_start)

        def error(exception_context):
            start = getattr(exception_context.execution_context, "_soulcuts_start", None)
            if start is not None:
                failure.observe(perf_counter() - start)

        for hook, callback in (("before_cursor_execute", before), ("after_cursor_execute", after),
                               ("handle_error", error)):
            event.listen(engine.sync_engine, hook, callback)
            stack.callback(event.remove, engine.sync_engine, hook, callback)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "lifespan":
            with ExitStack() as stack:
                try:
                    for name, engine in self.engines.items():
                        self._listen(stack, name, engine)
                    server, _ = start_http_server(self.port, addr="127.0.0.1", registry=self.registry)
                except Exception:
                    await send({"type": "lifespan.startup.failed", "message": "Cannot start API metrics"})
                    raise
                try:
                    await self.app(scope, receive, send)
                finally:
                    await asyncio.to_thread(server.shutdown)
                    server.server_close()
            return
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        started = perf_counter()
        status = None
        recorded = False

        def record(status_class: str) -> None:
            nonlocal recorded
            recorded = True
            route = getattr(scope.get("route"), "path", None) or "unmatched"
            method = scope["method"]
            if method not in {"GET", "HEAD", "POST", "PUT", "DELETE", "PATCH", "OPTIONS"}:
                method = "OTHER"
            self.http.labels(route, method, status_class).observe(perf_counter() - started)

        async def capture(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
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
            if not recorded:
                record("incomplete")
