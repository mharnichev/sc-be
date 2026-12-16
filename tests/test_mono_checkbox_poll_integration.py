"""Automatic reconciliation against migrated local PG and injected GET mocks."""
import asyncio
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import event, select, func, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.config import settings
from app.models.admin_user import AdminUser
from app.models.order import OrderPayment
from app.models.shop_mono_checkbox import ShopMonoCheckboxReceipt
from app.schemas import shop_payments as dto
from app.services import shop_payments as payments, mono_checkbox_poll as poll
from tests.test_shop_mono_checkbox_integration import (
    flags, database, template_database, checkout_dependencies, seed, call, assertion,
)

pytestmark = pytest.mark.anyio


@pytest.fixture(scope="module")
def anyio_backend():
    return "asyncio"


@pytest.fixture(autouse=True)
def auto_enabled(monkeypatch):
    monkeypatch.setattr(settings, "mono_checkbox_auto_enabled", True)


async def pending(database, flags):
    identifier, _ = await seed(database)
    intent = await call(database, payments.command, identifier,
        dto.InvoiceIntentCommand(expected_revision=1, **assertion()), str(uuid4()), "invoice_intent")
    flags['reference'] = intent.intent.reference
    flags['invoice_status'] = 'processing'
    await call(database, payments.command, identifier,
        dto.VerifyInvoiceCommand(expected_revision=intent.revision, invoice_id='syntheticAutoInvoice', **assertion()), str(uuid4()), 'verify')
    return identifier


async def due(database):
    async with database() as session:
        await session.execute(text("UPDATE mono_checkbox_poll_state SET last_attempt_at=now()-interval '2 hours'"))
        await session.commit()


async def test_background_payment_then_late_receipt_once_only_and_durable_cooldown(database, flags):
    await pending(database, flags)
    assert await poll.poll_once(database) == {'checked':1,'blocked':0}
    before = len(flags['calls'])
    assert await poll.poll_once(database) == {'checked':0,'blocked':0}
    assert len(flags['calls']) == before
    flags['invoice_status'] = 'success'
    flags['checks'][0]['status'] = 'process'
    await due(database)
    assert await poll.poll_once(database) == {'checked':1,'blocked':0}
    async with database() as session:
        assert await session.scalar(select(func.count()).select_from(OrderPayment)) == 1
        assert await session.scalar(select(func.count()).select_from(ShopMonoCheckboxReceipt)) == 0
    flags['checks'][0]['status'] = 'done'
    await due(database)
    assert await poll.poll_once(database) == {'checked':1,'blocked':0}
    await due(database)
    assert await poll.poll_once(database) == {'checked':1,'blocked':0}
    async with database() as session:
        assert await session.scalar(select(func.count()).select_from(OrderPayment)) == 1
        assert await session.scalar(select(func.count()).select_from(ShopMonoCheckboxReceipt)) == 1


async def test_concurrent_batches_share_lease_and_cooldown(database, flags):
    await pending(database, flags)
    results = await asyncio.gather(poll.poll_once(database), poll.poll_once(database))
    assert sum(result['checked'] for result in results) == 1


async def test_invoice_bound_after_preflight_is_rechecked_under_lock(database, flags, monkeypatch):
    identifier, _ = await seed(database)
    intent = await call(database, payments.command, identifier,
        dto.InvoiceIntentCommand(expected_revision=1, **assertion()), str(uuid4()), "invoice_intent")
    original = payments.sales.load_order
    bound = False

    async def bind_before_lock(session, order_id, **kwargs):
        nonlocal bound
        if kwargs.get("lock") and not bound:
            async with database() as concurrent:
                await concurrent.execute(text("""
                    UPDATE shop_payment_intents SET invoice_id='firstInvoice'
                    WHERE order_id=:order_id AND invoice_id IS NULL
                """), {"order_id": identifier})
                await concurrent.commit()
            bound = True
        return await original(session, order_id, **kwargs)

    monkeypatch.setattr(payments.sales, "load_order", bind_before_lock)
    with pytest.raises(HTTPException) as error:
        await call(database, payments.command, identifier, dto.VerifyInvoiceCommand(
            expected_revision=intent.revision, invoice_id="differentInvoice", **assertion()),
            str(uuid4()), "verify")
    assert bound and error.value.detail["code"] == "invoice_binding_conflict"
    assert not flags["calls"]


async def test_cutover_lease_blocks_poll_without_advancing_cooldown(database, flags, monkeypatch):
    await pending(database, flags)
    calls = len(flags["calls"])
    outcomes = []
    monkeypatch.setattr(poll, "record_items", lambda outcome, n: outcomes.append((outcome, n)))

    async def snapshot():
        async with database() as session:
            return (await session.execute(text("""
                SELECT (SELECT count(*) FROM order_intents),
                       (SELECT count(*) FROM mono_checkbox_poll_state)
            """))).one()

    before = await snapshot()
    async with database.kw["bind"].connect() as owner:
        await owner.execute(text("SELECT pg_advisory_lock(1396919372, 13)"))
        try:
            await owner.commit()
            assert await poll.poll_once(database) == {"checked": 0, "blocked": 0}
            assert len(flags["calls"]) == calls
            assert outcomes == [("lease_busy", 1)]
            assert await snapshot() == before
        finally:
            assert await owner.scalar(text("SELECT pg_advisory_unlock(1396919372, 13)"))
            await owner.commit()
    assert await poll.poll_once(database) == {"checked": 1, "blocked": 0}
    assert len(flags["calls"]) > calls


async def test_poll_needs_only_one_pool_connection(database, flags):
    await pending(database, flags)
    engine = create_async_engine(database.kw["bind"].url, pool_size=1, max_overflow=0, pool_timeout=1)
    try:
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        statements = []
        event.listen(engine.sync_engine, "before_cursor_execute",
                     lambda conn, cursor, sql, *args: statements.append(sql))
        assert await poll.poll_once(sessions) == {"checked": 1, "blocked": 0}
        # A repeated pending invoice used to hydrate the full order five times.
        assert len(statements) < 125
        assert engine.pool.checkedout() == 0
        assert await poll.poll_once(sessions) == {"checked": 0, "blocked": 0}
    finally:
        await engine.dispose()


async def test_revoked_operator_no_provider_reads_and_no_payments(database, flags):
    await pending(database, flags)
    async with database() as session:
        actor = await session.get(AdminUser, 1)
        actor.is_active = False
        await session.commit()
    before = len(flags['calls'])
    assert await poll.poll_once(database) == {'checked':0,'blocked':1}
    assert len(flags['calls']) == before
    async with database() as session:
        assert await session.scalar(select(func.count()).select_from(OrderPayment)) == 0


async def test_disabled_or_production_never_polls(database, flags, monkeypatch):
    await pending(database, flags)
    before = len(flags['calls'])
    monkeypatch.setattr(settings,'mono_checkbox_auto_enabled',False)
    assert await poll.poll_once(database) == {'checked':0,'blocked':0}
    monkeypatch.setattr(settings,'mono_checkbox_auto_enabled',True)
    monkeypatch.setattr(settings,'app_env','production')
    assert await poll.poll_once(database) == {'checked':0,'blocked':0}
    assert len(flags['calls']) == before
