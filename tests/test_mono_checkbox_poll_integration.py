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


async def test_old_expired_shop_rechecks_and_resumes_fast_polling(database, flags, monkeypatch):
    from datetime import datetime, timedelta

    await pending(database, flags)
    monkeypatch.setattr(settings, "mono_checkbox_poll_seconds", 30)
    flags["invoice_status"] = "expired"
    hints = {}
    start = datetime.now(poll.UTC)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return start + offset

    monkeypatch.setattr(poll, "datetime", Clock)
    offset = timedelta(minutes=1)
    assert (await poll.poll_once(database, expired=hints))["checked"] == 1
    assert not hints
    offset = timedelta(days=8)
    assert (await poll.poll_once(database, expired=hints))["checked"] == 1
    assert len(hints) == 1
    calls = len(flags["calls"])
    offset += timedelta(minutes=9)
    assert await poll.poll_once(database, expired=hints) == {"checked": 0, "blocked": 0}
    assert len(flags["calls"]) == calls
    flags["invoice_status"] = "processing"
    offset += timedelta(minutes=1)
    assert (await poll.poll_once(database, expired=hints))["checked"] == 1
    assert not hints
    offset += timedelta(seconds=31)
    assert (await poll.poll_once(database, expired=hints))["checked"] == 1


async def test_signed_signal_wakes_expired_shop_for_late_payment(database, flags, monkeypatch):
    from datetime import timedelta

    identifier = await pending(database, flags)
    monkeypatch.setattr(poll, "_MIN_INTENT_AGE", timedelta(0))
    hints = {}
    flags["invoice_status"] = "expired"
    assert (await poll.poll_once(database, expired=hints))["checked"] == 1
    assert identifier in hints
    async with database() as session:
        await session.execute(text('''
            INSERT INTO shop_mono_webhook_signals(order_id, modified_at, received_at)
            VALUES (:id, now(), now())
        '''), {"id": identifier})
        await session.commit()
    flags["invoice_status"] = "success"
    assert await poll.poll_once(database, expired=hints) == {"checked": 1, "blocked": 0}
    assert not hints
    async with database() as session:
        assert await session.scalar(select(func.count()).select_from(OrderPayment)) == 1
        assert await session.scalar(select(func.count()).select_from(ShopMonoCheckboxReceipt)) == 1


@pytest.mark.parametrize("reason", ["restart", "revision", "other_owner"])
async def test_expired_hint_is_only_for_the_same_attempt_and_revision(database, flags, monkeypatch, reason):
    from datetime import timedelta

    identifier = await pending(database, flags)
    monkeypatch.setattr(poll, "_MIN_INTENT_AGE", timedelta(0))
    monkeypatch.setattr(settings, "mono_checkbox_poll_seconds", 0)
    hints = {}
    flags["invoice_status"] = "expired"
    assert (await poll.poll_once(database, expired=hints))["checked"] == 1
    assert identifier in hints
    assert (await poll.poll_once(database, expired=hints))["checked"] == 0
    if reason == "restart":
        hints = {}
    elif reason == "revision":
        async with database() as session:
            await session.execute(text("UPDATE orders SET revision=revision+1 WHERE id=:id"), {"id": identifier})
            await session.commit()
    else:
        assert (await poll.poll_once(database, expired={}))["checked"] == 1
    assert (await poll.poll_once(database, expired=hints))["checked"] == 1


@pytest.mark.parametrize("pdf", [True, False])
async def test_only_old_verified_shop_receipt_with_pdf_can_wait(database, flags, monkeypatch, pdf):
    from datetime import timedelta

    identifier = await pending(database, flags)
    flags["invoice_status"] = "success"
    if not pdf:
        flags["checks"][0].pop("file")
    hints = {}
    monkeypatch.setattr(settings, "mono_checkbox_poll_seconds", 0)
    assert (await poll.poll_once(database, expired=hints))["checked"] == 1
    assert not hints  # Newly issued receipt.
    monkeypatch.setattr(poll, "_MIN_INTENT_AGE", timedelta(0))
    assert (await poll.poll_once(database, expired=hints))["checked"] == 1
    assert (identifier in hints) == pdf
    before = len(flags["calls"])
    assert (await poll.poll_once(database, expired=hints))["checked"] == int(not pdf)
    if pdf:
        assert len(flags["calls"]) == before
    async with database() as session:
        await session.execute(text("""
            INSERT INTO shop_mono_webhook_signals(order_id, modified_at, received_at)
            VALUES (:id, now(), now())
        """), {"id": identifier})
        await session.commit()
    flags["invoice_status"] = "reversed"
    assert (await poll.poll_once(database, expired=hints))["checked"] == 1
    assert not hints
    assert (await poll.poll_once(database, expired=hints))["checked"] == 1
