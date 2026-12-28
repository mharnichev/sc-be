from datetime import date, datetime, UTC, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import text

from app.api.v1.routes.shop_balance import PaidCost, record_cost, month_range, product_sales
from app.models.admin_user import AdminUser
from app.models.booking import Master
from app.models.order import Order, OrderStatus, OrderPayment, OrderHandover, OrderItem
from app.models.shop_balance import ShopBalanceEntry
from app.services.balance_events import journal, KYIV
from app.services.np_tracking import sender_cost
from app.services.operating_costs import schedule, fixed_charges, due
from app.services.product_sales.source import replenish, read_source
from app.services.sms import SmsService
from tests.test_inventory_integration import database, anyio_backend, add_product


def test_sender_only():
    assert sender_cost(dict(PayerType='Sender', DocumentCost='98.50', AnnouncedPrice='2000')) == 9850
    assert sender_cost(dict(PayerType='Recipient', CostOnSite=98)) is None
    assert sender_cost(dict(PayerType='Sender', AnnouncedPrice=2000)) is None


def test_fixed_charges():
    plan = dict(first_due=date(2027, 1, 10), annual=False, stopped_from=None, id=1,
                currency='UAH', expected_minor=35282, label='Hosting')
    today = date(2027, 3, 9)
    charges = list(fixed_charges([plan], set(), today))
    assert [r['entry_date'] for r in charges] == [date(2027, 1, 10), date(2027, 2, 10)]
    assert list(fixed_charges([plan], set(), today)) == charges
    assert list(fixed_charges([plan], {'plan/1/2027-01'}, today)) == charges[1:]
    assert list(fixed_charges([dict(plan, stopped_from=date(2027, 2, 10))], set(), today)) == charges[:1]
    assert list(fixed_charges([dict(plan, annual=True)], set(), today)) == charges[:1]
    assert not list(fixed_charges([dict(plan, currency='EUR'), dict(plan, expected_minor=None)], set(), today))
    assert due(dict(plan, annual=True), date(2027, 2, 1)) is None
    assert due(dict(plan, first_due=date(2027, 1, 31)), date(2027, 2, 1))['day'].day == 28


def test_replacement():
    def move(kind, delta):
        return dict(name='A', product_id=1, item_id=2, kind=kind, delta=delta,
                    replacement_price=200, fallback_price=False)
    movements = [move('receipt', 20), move('shipment', -4), move('customer_return', 1), move('receipt', 2)]
    assert replenish(movements, {2})[0]['amount_minor'] == 200
    assert not replenish(movements + [move('receipt', 1)], {2})
    assert not replenish(movements, set())


@pytest.mark.anyio
async def test_sms_response(monkeypatch):
    from app.core.config import settings
    monkeypatch.setattr(settings, 'sms_club_token', 'fixture')
    monkeypatch.setattr(SmsService, '_post_json', lambda *_: {
        'success_request': {'info': [{'money': '12.4500', 'currency': 'UAH'}]}})
    job = SimpleNamespace(operation='balance', payload={})
    assert await SmsService()._execute_queue_job(job) == {'balance_minor': 1245}


@pytest.mark.anyio
@pytest.mark.parametrize('external', [True, False])
async def test_expense_ledger(database, external):
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from pathlib import Path
    from fastapi import Response
    import runpy

    def migrate(conn):
        # Exercise the fallback installation without a separate masters ledger.
        if not external:
            conn.execute(text("ALTER TABLE master_reward_entries RENAME TO disabled_reward_entries"))
        with Operations.context(MigrationContext.configure(conn)):
            conn.execute(text("ALTER TABLE shop_balance_entries DROP COLUMN capital"))
            conn.execute(text("ALTER TABLE order_shipments DROP COLUMN sender_delivery_minor"))
            for file in ('0199_product_sales', '0201_balance_review', '0202_operating_costs'):
                runpy.run_path(str(Path(__file__).parents[1] / f'alembic/versions/{file}.py'))['upgrade']()

    async with database.kw['bind'].begin() as conn:
        await conn.run_sync(migrate)
    product = await add_product(database, stock=1)
    now = datetime.now(UTC)
    day = now.astimezone(KYIV).date()
    admin = SimpleNamespace(id=1, is_active=True)
    async with database() as session:
        session.add(AdminUser(id=2, email='seller@example.test', hashed_password='unused'))
        await session.flush()
        session.add(Master(full_name='Test', admin_user_id=2))
        order = Order(channel='backoffice_pos', total_amount=80, customer_name='Test', status=OrderStatus.completed,
                      created_by_user_id=2)
        session.add(order)
        await session.flush()
        info = dict(order_id=order.id, operator_id=2, evidence='paid', simulation=False, created_at=now)
        session.add_all([OrderItem(order_id=order.id, quantity=1, quantity_from_stock=1, price=100, product_id=product.id),
                         OrderPayment(**info, method='cash', source='pos_cash', amount_minor=8000),
                         OrderHandover(**info),
                         ShopBalanceEntry(id=uuid4(), kind='income', capital=True, amount_minor=20000,
                                          description='Owner', author_id=1, author_email='admin@example.test')])
        await session.commit()
        data = await read_source(session)
        assert data['rewards'][0]['reward_minor'] == 800
        result = await schedule(session, *month_range(day))
        assert result['external_rewards'] is external
        assert len(await journal(session)) == 2
        command = PaidCost(key=f'reward/{order.id}', paid=day, day=day, amount=800)
        if external:
            assert not any(i['key'].startswith('reward/') for i in result['items'])
            from app.models.master_rewards import RewardSettlement
            session.add(RewardSettlement(master_id=await session.scalar(text("SELECT id FROM masters WHERE admin_user_id=2")),
                        beneficiary_user_id=2, master_name='Test', total_minor=800, paid_at=now, created_at=now, created_by=2))
            await session.commit()
        else:
            assert next(i for i in result['items'] if i['key'] == command.key)['amount'] == 800
            await record_cost(command, admin, session)
        assert len(await journal(session)) == 3
        report = await product_sales(admin, session, Response(), None, 1, 25)
        assert report.owner_capital_minor == 20000
        assert report.total.rewards_minor == 800
        assert report.journal_balance_minor == 27200
        with pytest.raises(HTTPException):
            await record_cost(command, admin, session)
        await session.rollback()
        from app.core.config import settings
        from app.models.sms_queue import SmsQueueJob
        from app.models.shipment import Shipment
        from app.services.operating_costs import SMS
        when = (now.astimezone(KYIV) - timedelta(days=1)).replace(hour=12, minute=0)
        for offset, value in [(0, 2000), (1, None), (15, 1900)]:
            session.add(SmsQueueJob(account_key=settings.sms_club_account_key, idempotency_key=str(uuid4()),
                        operation='send' if value is None else 'balance', status='accepted',
                        provider_message_id='sms' if value is None else None, payload={},
                        result_json={'balance_minor': value}, available_at=when, accepted_at=when+timedelta(minutes=offset)))
        await session.commit()
        sms = (await session.execute(text(SMS), dict(account=settings.sms_club_account_key,
                             start=when.date(), end=day))).one()
        assert sms.verified and sms.amount == 100
        assert sum(e.amount_minor for e in await journal(session) if e.description.startswith('SMS')) == 100
        oid = await session.scalar(text("SELECT id FROM orders LIMIT 1"))
        session.add(Shipment(order_id=oid, simulation=False, carrier='nova_poshta', active=True, source='attach',
                   operation_uuid=str(uuid4()), tracking_number='20450000000001', provider_reference='np1',
                   status='created', raw_status='9', tracking_status='delivered', provider_event_at=now,
                   sender_delivery_minor=9550, address_snapshot={}, packaging={}, created_at=now))
        await session.commit()
        delivery = next(r for r in (await schedule(session, *month_range(day)))['items'] if r['key'].startswith('np/'))
        assert delivery['amount'] == 9550
        await record_cost(PaidCost(key=delivery['key'], day=day, paid=day, amount=9550), admin, session)
        assert sum(e.amount_minor for e in await journal(session) if e.description.startswith('Нова пошта')) == 9550

        from app.api.v1.routes.shop_balance import ExpensePlan, add_plan, stop_plan
        await add_plan(ExpensePlan(label='Fixed', annual=False, expected_minor=12345, first_due=day), admin, session)
        scheduled = next(e for e in await journal(session) if e.description == 'Fixed')
        assert scheduled.scheduled and scheduled.amount_minor == 12345
        pending = await schedule(session, *month_range(day))
        item = next(i for i in pending['items'] if i['label'] == 'Fixed')
        assert item['scheduled']
        await record_cost(PaidCost(key=item['key'], day=day, paid=day, amount=12000), admin, session)
        await stop_plan(int(item['key'].split('/')[1]), admin, session)
        final = [e for e in await journal(session) if e.description == 'Fixed']
        assert len(final) == 1 and final[0].amount_minor == 12000 and final[0].id == scheduled.id
        with pytest.raises(HTTPException):
            await add_plan(ExpensePlan(label='Fixed', annual=False, expected_minor=12345, first_due=day), admin, session)
        await session.rollback()
        pid = await session.scalar(text("""INSERT INTO balance_plans(label,first_due,annual,currency)
            VALUES('Variable',:day,false,'UAH') RETURNING id"""), dict(day=day))
        await record_cost(PaidCost(key=f'plan/{pid}/{day:%Y-%m}', day=day, paid=day, amount=40000,
                                   repeat=True), admin, session)
        assert [e.amount_minor for e in await journal(session) if e.description == 'Variable'] == [40000]
        following = await schedule(session, *month_range(month_range(day)[1]))
        assert next(i for i in following['items'] if i['label'] == 'Variable')['amount'] == 40000
