from datetime import UTC, datetime
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy import select
from sqlalchemy.engine import make_url

from app.api.v1.routes import feedback, attention
from app.services import attention as service
from app.models.attention import FeedbackMail


def test_kyiv_business_hours():
    hours = [dict(day_of_week=[1,2,3,4,5], opens='09:30', closes='21:00')]
    start = datetime(2026, 12, 18, 18, 30, tzinfo=UTC)
    assert not service.overdue(start, datetime(2026, 12, 19, 10, tzinfo=UTC), hours)
    assert not service.overdue(start, datetime(2026, 12, 21, 8, 59, tzinfo=UTC), hours)
    assert service.overdue(start, datetime(2026, 12, 21, 9, tzinfo=UTC), hours)
    assert not service.overdue(start, datetime(2026, 12, 21, 19, tzinfo=UTC), hours)


@pytest.mark.anyio
async def test_attention_http(metadata_sessions, monkeypatch):
    if not os.getenv("ATTENTION_TEST_URL"):
        pytest.skip("disposable postgres required")
    async with metadata_sessions(make_url(os.environ["ATTENTION_TEST_URL"]), "attention") as db:
        async def sessions():
            async with db() as session:
                yield session
        actor = SimpleNamespace(id=1)
        app = FastAPI()
        app.include_router(feedback.public_router, prefix="/feedback")
        app.include_router(attention.router, prefix="/attention")
        app.dependency_overrides[attention.get_db_session] = sessions
        app.dependency_overrides[feedback.get_optional_current_customer] = lambda: None
        monkeypatch.setattr(feedback, "admit_shop_subject", AsyncMock())
        monkeypatch.setattr(feedback.feedback_rate_limiter, "check", lambda *a, **kw: None)
        data = dict(name="Synthetic", email="test@example.com", text="Please help me.")
        headers = {"Idempotency-Key": str(uuid4())}
        async with AsyncClient(transport=ASGITransport(app=app), base_url="https://test") as client:
            assert (await client.get('/attention/events')).status_code == 401
            app.dependency_overrides[attention.get_superuser] = lambda: actor
            for _ in range(2):
                assert (await client.post('/feedback/email', json=data, headers=headers)).status_code == 202
            data['name'] = "Other"
            assert (await client.post('/feedback/email', json=data, headers=headers)).status_code == 409
            data.pop('email')
            data['phone'] = '+380500000000'
            assert (await client.post('/feedback/email', json=data)).status_code == 403
            events = (await client.get('/attention/events?unread=true')).json()['items']
            assert len(events) == 1 and 'text' not in events[0]
            assert (await client.patch('/attention/events/1', json={'unread':False,'state':'in_work'})).status_code == 200
            assert (await client.get('/attention/unread')).json()['unread_count'] == 0
            stamp = (await client.get('/attention/events?unread=false')).json()['items'][0]['read_at']
            assert stamp
            assert (await client.patch('/attention/events/1', json={'unread':False})).status_code == 200
            assert (await client.get('/attention/events')).json()['items'][0]['read_at'] == stamp
            actor.id = 2
            assert (await client.get('/attention/events')).json()['items'][0]['read_at'] is None
            assert (await client.get('/attention/unread')).json()['unread_count'] == 1
            assert (await client.get('/attention/events?state=in_work')).json()['items'][0]['assigned_to'] == 1
            actor.id = 1
            assert (await client.patch('/attention/events/1', json={'unread':True})).status_code == 200
            assert (await client.get('/attention/events?state=in_work')).json()['items'][0]['read_at'] is None
            for _ in range(2):
                assert (await client.post('/attention/feedback/1/reply', json={'text':'Welcome'})).status_code == 202
            detail = await client.get('/attention/feedback/1')
            assert 'no-store' in detail.headers['cache-control']
            assert len(detail.json()['deliveries']) == 3
        for k,v in dict(email_notifications_enabled=True, smtp_host='test', smtp_from_email='test@example.com',
                        feedback_recipient_email='test@example.com').items():
            monkeypatch.setattr(service.settings, k, v)
        send = AsyncMock(side_effect=[TimeoutError(), ConnectionRefusedError(), None])
        monkeypatch.setattr(service, 'send_mail', send)
        async with db() as session:
            for _ in range(3):
                assert await service.dispatch_one(session, datetime.now(UTC))
            assert not await service.dispatch_one(session, datetime.now(UTC))
            assert list(await session.scalars(select(FeedbackMail.status).order_by(FeedbackMail.id))) == ['uncertain','queued','sent']
            await service.notify(session, 'order_created', 1001)
            await service.notify(session, 'order_created', 1001)
            await service.monitor(session, datetime.now(UTC))
            assert len((await session.scalars(select(service.Attention.id).where(
                service.Attention.kind == 'order_created'))).all()) == 1


@pytest.mark.anyio
async def test_attention_migration_roundtrip(postgres_copy):
    if not os.environ.get("ATTENTION_TEST_URL"):
        pytest.skip("disposable postgres required")
    import runpy
    from pathlib import Path
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from sqlalchemy import inspect
    from sqlalchemy.ext.asyncio import create_async_engine

    migration = runpy.run_path(str(Path(__file__).parents[1] / "alembic/versions/0195_attention.py"))

    def check(conn):
        with Operations.context(MigrationContext.configure(conn)):
            migration['upgrade']()
            assert inspect(conn).has_table('shop_feedback')
            migration['downgrade']()
            assert not inspect(conn).has_table('shop_feedback')

    async def prepare(url):
        engine = create_async_engine(url)
        try:
            async with engine.begin() as conn:
                await conn.run_sync(check)
        finally:
            await engine.dispose()

    async with postgres_copy(make_url(os.environ["ATTENTION_TEST_URL"]), "attention_migration", prepare):
        pass
