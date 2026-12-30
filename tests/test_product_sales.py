from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.v1.routes import shop_balance
from app.services.product_sales.mono import reconcile
from app.services.product_sales.report import allocate, build_report

AT = '2026-12-20T10:00:00+00:00'


def sale():
    return dict(order_id=1, channel='backoffice_pos', payment_id=1, amount_minor=86900,
                sold_at=AT, item_id=1, product_id=1, name='A', quantity=1, line_minor=86900,
                method='card', verified_cod=False, binding='one')


def fixture():
    return dict(as_of=AT, sales=[sale()], returns=[], restock=[],
                stock=[dict(units=1, reserved=0, cost_minor=None, missing_cost_units=1, retail_minor=100)],
                rewards=[dict(item_id=1, master_id=2, master_name="Іван", reward_minor=8690, rate_bps=1000, needs_review=False)],
                costs=[dict(item_id=1, cost_minor=34300)],
                items=[dict(item_id=1, direct_minor=100, reward_exempt=False)],
                months=[dict(month='2026-12', overhead_minor=200, taxes_minor=300)],
                bank=[dict(payment_id=1, binding='one', checked_at=AT, refunds=[], fee_minor=1130)])


def test_rewards_grouped_by_product_and_master():
    data = fixture()
    for i, master in [(2, 2), (3, 3)]:
        data['sales'].append(dict(sale(), order_id=i, payment_id=i, item_id=i))
        data['rewards'].append(dict(data['rewards'][0], item_id=i, master_id=master,
                                    master_name=str(master), needs_review=master == 3))
    product = build_report(data).products[0]
    assert [(m.master_id, m.amount_minor) for m in product.masters] == [(2, 17380), (3, None)]
    assert product.rewards_minor is None


def test_partial_stock_value_keeps_full_cost_unknown():
    data = fixture()
    data['stock'][0].update(units=3, missing_cost_units=1, known_cost_minor=23000)
    stock = build_report(data).stock
    assert stock.known_cost_minor == 23000
    assert stock.cost_minor is None


def test_proven_costs_and_profit():
    result = build_report(fixture())
    assert result.total.after_bank_minor == 51470
    assert result.total.contribution_minor == 42680
    assert result.net_profit_minor == 42180
    assert result.products[0].reward_bps == 1000
    assert result.stock.cost_minor is None


@pytest.mark.parametrize('missing', ['bank', 'costs', 'items', 'months', 'rewards'])
def test_missing_is_not_zero(missing):
    d = fixture()
    d[missing] = []
    report = build_report(d)
    assert report.net_profit_minor is None and report.issues


def test_refund_not_counted_twice_and_no_assumed_restock():
    d = fixture()
    d['sales'][0].update(amount_minor=53900, line_minor=53900)
    d['bank'][0].update(fee_minor=701, refunds=[dict(at=AT, amount=53900)])
    d['costs'][0]['cost_minor'] = 34700
    d['returns'] = [dict(order_id=1, created_at=AT, amount_minor=53900,
                         lines=[dict(order_item_id=1, total_minor=53900, quantity=1)])]
    result = build_report(d)
    assert result.total.refunds_minor == 53900
    assert result.total.cost_minor == 34700
    assert result.total.units == 0
    assert result.total.original_fee_minor == 701
    assert result.total.fees_minor is None and result.net_profit_minor is None
    d['restock'] = [dict(item_id=1, created_at=AT, quantity=1)]
    assert build_report(d).total.cost_minor == 0


def test_partial_refund_new_kyiv_month_no_guessed_units():
    d = fixture()
    d['bank'][0]['refunds'] = [dict(at='2026-12-31T22:01:00+00:00', amount=150)]
    assert build_report(d,'2026-12').total.refunds_minor == 0
    r = build_report(d,'2027-01')
    assert r.total.units is None and r.total.gross_minor == 0
    assert r.total.refunds_minor == 150 and r.total.cost_minor == 0


def test_two_channels_discount_cod_pagination():
    d = fixture()
    d['sales'].append(dict(sale(), channel='shop', item_id=2, order_id=2, payment_id=2,
                           verified_cod=True, cod_gross='200', cod_fee='7', cod_net='193',
                           line_minor=300, amount_minor=200))
    r = build_report(d, page=2, limit=1)
    assert r.product_count == 2 and r.products[0].channel == 'shop'
    assert r.total.fees_minor == 1137 and r.total.gross_minor == 87100
    assert sum(c.gross_minor for c in r.channels) == r.total.gross_minor
    assert build_report(d,'2026-10').product_count == 0
    assert allocate(10,[1,1,1]) == [4,3,3]


def test_binding_and_staleness():
    d = fixture()
    d['bank'][0]['binding'] = 'unrelated'
    assert build_report(d).total.original_fee_minor is None
    d = fixture()
    d['as_of'] = '2026-12-22T10:00:00+00:00'
    assert build_report(d).net_profit_minor is None


def test_verified_mono_reversal():
    row = dict(sale(), invoice='i', amount_minor=53900)
    s = dict(invoiceId='i', status='reversed', ccy=980, amount=53900, finalAmount=0,
             paymentInfo={'fee':701}, cancelList=[dict(status='success',amount=53900,modifiedDate=AT)])
    entry = dict(invoiceId='i', status='success', ccy=980, amount=53900, profit=53199,
                 cancelList=[dict(amount=53900)])
    assert reconcile(row,s,{'list':[entry]})['refunds'] == [dict(at=AT,amount=53900)]
    for changes in [dict(ccy=840),dict(profit=53900),dict(invoiceId='other'),dict(cancelList=[])]:
        with pytest.raises(ValueError):
            reconcile(row,s,{'list':[dict(entry,**changes)]})


def test_authorization_and_cache(monkeypatch):
    app = FastAPI()
    app.include_router(shop_balance.backoffice_router)
    user = SimpleNamespace(id=1,email='other@example.com',is_active=True)
    async def scalar(statement):
        return -7500 if 'sum(' in str(statement) else None
    async def products(_):
        return [SimpleNamespace(id=1, image_url="/shampoo.jpg", attributes_json={})]
    async def source(_):
        return fixture()
    async def journal(_):
        from datetime import date
        return [SimpleNamespace(kind='expense', amount_minor=7500, entry_date=date.min),
                SimpleNamespace(kind='income', amount_minor=7500, entry_date=date.min, review_reason='pending')]
    monkeypatch.setattr(shop_balance, 'journal', journal)
    monkeypatch.setattr(shop_balance, 'read_source', source)
    app.dependency_overrides[shop_balance.get_current_admin_user] = lambda: user
    app.dependency_overrides[shop_balance.get_db_session] = lambda: SimpleNamespace(scalar=scalar, scalars=products)
    client = TestClient(app)
    path = '/shop-balance/product-sales'
    assert client.get(path).status_code == 403
    user.email = 'admin.generated@example.com'
    assert client.get(path+'?month=2026-13').status_code == 422
    response = client.get(path)
    assert response.headers['cache-control'] == 'private, no-store'
    assert response.json()['net_profit_minor'] == 42180
    assert response.json()['journal_balance_minor'] == -7500
    assert client.get(path+'?month=2026-11').json()['journal_balance_minor'] == -7500
    assert response.json()['products'][0]['display_image_url'] == '/shampoo.jpg'
    assert 'binding' not in response.text


def test_verified_pos_refund_survives_missing_bank_cache_and_deduplicates():
    data = fixture()
    data['returns'] = [dict(order_id=1, created_at=AT, amount_minor=86900, lines=[])]
    data['bank'][0]['refunds'] = [dict(at=AT, amount=86900)]
    assert build_report(data).total.refunds_minor == 86900
    data['bank'] = []
    assert build_report(data).total.refunds_minor == 86900
    assert build_report(data).total.fees_minor is None


def test_collection_matches_only_bound_merchant_and_reuses_statement(monkeypatch):
    import asyncio
    from app.services.product_sales.mono import collect
    from app.services import master_mono

    calls = []
    row = dict(sale(), invoice='i', issued=AT, merchant='m')

    class Session:
        async def execute(self, _):
            return SimpleNamespace(mappings=lambda: SimpleNamespace(all=lambda: [row, dict(row, merchant='other')]))

        async def rollback(self):
            pass

    class Gateway:
        available, test_only = True, False
        profile = {'merchant_id': 'm'}

        async def readiness(self):
            pass

        async def _get(self, path, params):
            calls.append(path)
            base = dict(invoiceId='i', status='success', amount=86900, ccy=980)
            if path.endswith('statement'):
                return {'list': [dict(base, profit=85770)]}
            return dict(base, paymentInfo={'fee':1130}, finalAmount=86900)

    monkeypatch.setattr(master_mono, 'gateway', Gateway)
    observations, failures = asyncio.run(collect(Session(), pause=0))
    assert len(observations) == failures == 1
    assert observations[0]['fee_minor'] == 1130
    assert calls == ['/api/merchant/statement', '/api/merchant/invoice/status']


def test_average_cost_tracks_opening_stock_shipments_returns_and_rounding():
    from app.services.product_sales.source import value_inventory

    def row(mid, kind, delta, price=None):
        return dict(product_id=1, stock_quantity=4, reserved_quantity=0, retail=900,
                    opening_cost=100, movement_id=mid, kind=kind, delta=delta,
                    item_id=8, receipt_cost=price)

    # Two opening units, one purchase, two sold, two bought, one returned.
    rows = [row(1, 'receipt', 1, 101), row(2, 'shipment', -2),
            row(3, 'receipt', 2, 300), row(4, 'customer_return', 1)]
    stock, shipped = value_inventory(rows)
    assert shipped[8]['cost_minor'] == 201
    assert shipped[8]['returns'][4] == 101
    assert stock['cost_minor'] == 801
    data = fixture()
    data['sales'][0]['quantity'] = 2
    data['costs'][0]['cost_minor'] = 201
    data['restock'] = [dict(item_id=1, created_at=AT, quantity=1, cost_minor=101)]
    assert build_report(data).total.cost_minor == 100
    rows[0]['opening_cost'] = None
    stock, shipped = value_inventory(rows)
    assert stock['cost_minor'] is None
    assert 8 not in shipped


def test_receipt_capital_is_separate_from_cash_and_profit():
    from app.services.product_sales.source import purchase_basis
    d = fixture()
    d['costs'] = []
    d['purchases'] = purchase_basis([
        dict(product_id=1, kind='receipt', delta=1, receipt_cost=34300),
        dict(product_id=1, kind='shipment', delta=-1, item_id=1),
        dict(product_id=2, kind='receipt', delta=0, receipt_cost=65100),
        dict(product_id=3, kind='receipt', delta=1, receipt_cost=55000),
        dict(product_id=3, kind='shipment', delta=-1, item_id=2),
    ])
    d['sales'].append(dict(sale(), order_id=2, item_id=2, product_id=3, method='cash',
                           payment_id=2, amount_minor=122900, line_minor=122900))
    r = build_report(d, '2026-10')
    assert r.purchased_minor == r.recovered_minor == 89300
    assert r.recovered_estimated and r.total.gross_minor == 0
    assert build_report(d).total.cost_minor is None
    d['bank'][0]['refunds'] = [dict(at=AT, amount=86900)]
    assert build_report(d).recovered_minor == 55000
    d['purchases']['estimates'].clear()
    assert build_report(d).recovered_minor is None


def test_capital_recovery_cannot_exceed_net_payment():
    d = fixture()
    d['costs'][0]['cost_minor'] = 90000
    result = build_report(d)
    assert result.recovered_minor == 85770 and not result.recovered_estimated
