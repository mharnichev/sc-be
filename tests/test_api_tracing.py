import asyncio
from types import SimpleNamespace

import pytest

from app.core import metrics
from app.core.tracing import current, record_sql


@pytest.mark.anyio
@pytest.mark.parametrize("anyio_backend", ["asyncio"])
async def test_concurrent_traces_are_private_and_isolated_without_listener(monkeypatch, caplog):
    times = iter((0, 0, 1, 1))
    monkeypatch.setattr(metrics, "perf_counter", lambda: next(times))
    barrier = asyncio.Barrier(2)

    async def serve(scope, receive, send):
        for _ in range(scope["count"]):
            record_sql("main", "SELECT 'private-value'", .01)
        await barrier.wait()
        await send({"type": "http.response.start", "status": 200})
        await send({"type": "http.response.body", "body": b""})

    middleware = metrics.ApiMetrics(serve, port=None, engines={})

    async def request(count):
        messages = []

        async def send(message):
            messages.append(message)

        await middleware({"type": "http", "method": "GET", "count": count, "path": "/private-slug",
                          "route": SimpleNamespace(path="/{slug}")}, None, send)
        assert current.get() is None
        assert messages[0] == {"type": "http.response.start", "status": 200}

    await asyncio.gather(request(1), request(2))
    assert caplog.text.count("slow_request") == 2
    assert "queries=1 " in caplog.text and "queries=2 " in caplog.text
    assert "private" not in caplog.text and "SELECT" not in caplog.text
