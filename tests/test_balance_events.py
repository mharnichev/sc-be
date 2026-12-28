from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from fastapi import Response
from fastapi.exceptions import HTTPException
from sqlalchemy import text

from app.api.v1.routes.shop_balance import list_entries, review_entry, Review
from app.models.order import Order, OrderPayment, OrderHandover, OrderStatus
from app.models.shop_balance import ShopBalanceEntry
from app.services.balance_events import payment_events, reconcile, KYIV
from app.services.product_sales.mono import BATCH
from tests.test_inventory_integration import anyio_backend, database

AT = datetime(2026, 10, 31, 23, tzinfo=UTC)


def card(**kw):
    return dict(dict(channel='shop', method='card', amount_minor=10000, created_at=AT,
                     order_id=9, payment_id=11, fee_minor=130, refunds=[], local_refunds=[],
                     proof=dict(verified=True, currency='UAH', transport='https', authority='provider',
                                status='success', amount_minor=10000, invoice_id='i', merchant_id='m')), **kw)


@pytest.mark.parametrize('channel', ['shop', 'backoffice_pos'])
def test_mono(channel):
    event = dict(amount=5000, at=AT.isoformat())
    row = card(channel=channel, refunds=[event, event], local_refunds=[event])
    events = list(payment_events(row))
    assert [r['amount_minor'] for r in events] == [10000, 130, 5000, 5000]
    assert len({r['id'] for r in events}) == 4
    assert events[0]['entry_date'].month == 11
    assert list(payment_events(row)) == events
    row['proof']['authority'] = 'test'
    assert not list(payment_events(row))


def test_cod_and_cutoff():
    row = card(method='cod', proof=dict(verified=True, currency='UAH', gross_amount_minor=10000,
                                       net_amount_minor=9800, fee_minor=200))
    events = list(reconcile([], [row], AT + timedelta(seconds=1), {}))
    assert [e.amount_minor for e in events] == [10000, 200]
    assert all(e.review_reason for e in events)
    row['proof']['fee_minor'] = 201
    assert not list(payment_events(row))


@pytest.mark.anyio
async def test_journal_review(database):
    import runpy
    from pathlib import Path

    def migrate(conn):
        with Operations.context(MigrationContext.configure(conn)):
            conn.execute(text("ALTER TABLE shop_balance_entries DROP COLUMN capital"))
            conn.execute(text("ALTER TABLE order_shipments DROP COLUMN sender_delivery_minor"))
            for file in ('0199_product_sales', '0201_balance_review', '0202_operating_costs'):
                runpy.run_path(str(Path(__file__).parents[1] / f'alembic/versions/{file}.py'))['upgrade']()

    async with database.kw['bind'].begin() as conn:
        await conn.run_sync(migrate)
    async with database() as session:
        user = SimpleNamespace(id=1)
        now = datetime.now(UTC)
        month = now.astimezone(KYIV).strftime('%Y-%m')
        for simulation in (False, True, False):
            order = Order(customer_name='Test', total_amount=100, status=OrderStatus.completed,
                          channel='backoffice_pos', simulation=simulation)
            session.add(order)
            await session.flush()
            details = dict(order_id=order.id, operator_id=1, created_at=now, simulation=simulation, evidence='cash')
            session.add_all([OrderPayment(**details, method='cash', source='pos_cash', amount_minor=10000),
                             OrderHandover(**details)])
        await session.commit()
        assert not list(await session.scalars(text(BATCH)))
        async def read(review=False):
            return await list_entries(user, session, Response(), month, review)
        assert len(await read()) == len(await read()) == 2
        session.add(ShopBalanceEntry(id=uuid4(), kind='income', amount_minor=10000, description='Manual',
                                     author_id=1, author_email='test@example.com'))
        await session.commit()
        assert len(await read()) == 1
        a, b = [e for e in await read(True) if e.review_reason]
        for e, include in [(a, False), (b, True)]:
            payload = Review(include=include, previous=None, amount_minor=10000)
            await review_entry(e.id, payload, user, session)
            with pytest.raises(HTTPException) as error:
                await review_entry(e.id, payload, user, session)
            assert error.value.status_code == 409
            await session.rollback()
        assert len(await read()) == 2
        assert [r.id for r in await read() if r.order_id] == [b.id]

        # A real provider approval can precede handover. Reconciliation
        # adds the fee and two partial refunds without duplicating income.
        from app.models.shop_payments import ShopPaymentIntent, ShopPaymentEvidence
        from app.models.shop_sales import ShopPaymentConfirmation
        from app.services.product_sales.mono import CANDIDATES, UPSERT
        from app.services.balance_events import journal
        import json
        order = Order(customer_name='Web', total_amount=100, status=OrderStatus.paid,
                      channel='shop', simulation=False)
        session.add(order)
        await session.flush()
        details = dict(order_id=order.id, operator_id=1, created_at=now)
        payment = OrderPayment(**details, simulation=False, source='shop_provider', method='card',
                               evidence='i', amount_minor=10000)
        intent = ShopPaymentIntent(**details, id='web', mode='prepayment', reference='r', amount_minor=10000,
                                   profile_id='p', profile={}, profile_hash='h', authority='provider',
                                   transport='https', invoice_id='i')
        session.add_all([payment, intent])
        await session.flush()
        details.update(payment_id=payment.id, authority='provider')
        session.add_all([
            ShopPaymentEvidence(**details, intent_id=intent.id, identity='web', proof=card()['proof'],
                                proof_hash='h', proof_canonical='{}'),
            ShopPaymentConfirmation(**details, namespace='shop_r2_monobank:p', external_reference='i',
                                    source='provider', snapshot={}, snapshot_hash='h'),
        ])
        await session.commit()
        assert list(await session.scalars(text(BATCH))) == [payment.id]
        assert not list(await session.scalars(text(BATCH)))
        query = text(CANDIDATES + " AND s.payment_id = ANY(:ids)")
        candidate = (await session.execute(query, {'ids': [payment.id]})).one()
        await session.execute(text(UPSERT), dict(payment_id=payment.id, binding=candidate.binding,
                              fee_minor=130, checked_at=now,
                              refunds=json.dumps([dict(amount=5000, at=now.isoformat())] * 2)))
        rows = [r for r in await journal(session) if getattr(r, 'order_id', None) == order.id]
        assert [r.amount_minor for r in rows] == [10000, 130, 5000, 5000]
        assert rows[0].review_reason


def test_net_manual_entry_suspends_both_card_income_and_fee():
    manual = ShopBalanceEntry(id=uuid4(), amount_minor=9870, kind='income', description='Виписка',
                              created_at=AT, entry_date=AT.astimezone(KYIV).date())
    rows = list(reconcile([manual], [card()], AT, {}))
    assert rows[0] is manual
    assert all(row.review_reason for row in rows[1:])


def test_grouped_manual_entry_and_backdated_purchase():
    manual = ShopBalanceEntry(id=uuid4(), amount_minor=20000, kind='income', description='Каса',
                              created_at=AT, entry_date=AT.astimezone(KYIV).date())
    receipt = ShopBalanceEntry(id=uuid4(), receipt_id=3, amount_minor=30000, kind='expense',
                               created_at=AT, entry_date=AT.date())
    rows = list(reconcile([manual, receipt], [card(fee_minor=0), card(payment_id=12, fee_minor=0)], AT, {}))
    assert len(rows) == 4
    assert all(row.review_reason for row in rows[1:])
