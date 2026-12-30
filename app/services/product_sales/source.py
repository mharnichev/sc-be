"""Only projections needed by the report. No customer or card details."""
from itertools import groupby

from sqlalchemy import select, text
from sqlalchemy.orm import load_only, selectinload

from app.models.product import Product
from app.services.catalog_assembly import product_image_urls
from app.services.product_sales.report import Report

SALES = """
SELECT o.id AS order_id, o.channel, p.id AS payment_id, p.amount_minor,
       coalesce(c.created_at, h.created_at) AS sold_at,
       i.id AS item_id, i.product_id, coalesce(i.product_name, pr.name) AS name,
       i.quantity, (coalesce(i.total_price, i.price*i.quantity)*100)::bigint AS line_minor,
       p.method, e.proof->>'fee_minor' AS cod_fee,
       e.proof->>'net_amount_minor' AS cod_net,
       e.proof->>'gross_amount_minor' AS cod_gross,
       (e.authority = 'manual' AND e.proof->>'verified' = 'true'
        AND e.proof->>'currency' = 'UAH') AS verified_cod,
       md5(concat_ws('|', p.id, p.amount_minor, coalesce(m.proof,e.proof)->>'merchant_id',
                     coalesce(m.proof,e.proof)->>'invoice_id')) AS binding
FROM orders o
JOIN order_payments p ON p.order_id=o.id AND NOT p.simulation
JOIN order_handovers h ON h.order_id=o.id AND NOT h.simulation
JOIN order_items i ON i.order_id=o.id
JOIN products pr ON pr.id=i.product_id
LEFT JOIN shop_completions c ON c.order_id=o.id
LEFT JOIN master_mono_payments m ON m.payment_id=p.id AND m.order_id=o.id
LEFT JOIN shop_payment_evidence e ON e.payment_id=p.id AND e.order_id=o.id
WHERE NOT o.simulation AND o.status='completed' AND p.amount_minor=o.total_amount*100
  AND ((o.channel='shop' AND c.authority='production')
    OR (o.channel='backoffice_pos' AND coalesce(m.proof->>'authority','provider')='provider'))
ORDER BY o.id, i.id
"""

# Replay physical movements in posting order. Fold every correction into its
# original line, omitting the corresponding adjustment movement exactly once.
VALUATION = """
WITH corrections AS (
 SELECT DISTINCT ON (receipt_id, target_item_id) receipt_id, target_item_id,
        (after->>'quantity')::integer AS quantity,
        (after->>'purchase_unit_cost')::numeric AS unit_cost
 FROM inventory_receipt_changes WHERE operation='posted_correction'
 ORDER BY receipt_id, target_item_id, applied_revision DESC
), movements AS (
 SELECT m.* FROM inventory_movements m
 WHERE m.on_hand_delta<>0 AND NOT EXISTS (
    SELECT 1 FROM inventory_receipt_changes c WHERE c.movement_id=m.id
 )
)
SELECT p.id AS product_id, p.stock_quantity, p.reserved_quantity,p.name,
       (100*coalesce(p.supplier_purchase_unit_cost,p.purchase_unit_cost))::bigint AS replacement_price,
       p.supplier_purchase_unit_cost IS NULL AS fallback_price,
       (coalesce(p.shop_price,p.price)*100)::bigint AS retail,
       (100 * CASE WHEN p.purchase_cost_receipt_id IS NULL THEN p.purchase_unit_cost
                    ELSE p.opening_purchase_unit_cost END)::bigint AS opening_cost,
       m.id AS movement_id, m.movement_type AS kind, m.order_item_id AS item_id,
       coalesce(c.quantity,m.on_hand_delta,0) AS delta,
       (100*coalesce(c.unit_cost,r.purchase_cost))::bigint AS receipt_cost
FROM products p
LEFT JOIN movements m ON m.product_id=p.id
LEFT JOIN inventory_receipt_items r ON m.movement_type='receipt' AND r.receipt_id=m.receipt_id
 AND r.product_id=m.product_id AND m.reference_key=concat('receipt:',r.receipt_id,':item:',r.id)
LEFT JOIN corrections c ON c.receipt_id=r.receipt_id AND c.target_item_id=r.id
WHERE p.stock_quantity>0 OR m.id IS NOT NULL
ORDER BY p.id,m.id
"""


def purchase_basis(movements):
    """Use corrected receipt quantities. Never count a draft, opening stock or price list."""
    amount = 0
    estimates = {}
    for product_id, group in groupby(movements, key=lambda row: row['product_id']):
        units = 0
        prices = set()
        for row in group:
            delta = row['delta']
            if row['kind'] == 'receipt' and delta > 0:
                price = row['receipt_cost']
                if price is None:
                    return {'amount': None, 'estimates': {}}
                amount += price * delta
                units += delta
                prices.add(price)
            elif delta < 0:
                # Estimate only when one documented price covers this withdrawal.
                if row['kind'] == 'shipment' and units >= -delta and len(prices) == 1:
                    estimates[row['item_id']] = (-delta, next(iter(prices)))
                units = max(0, units + delta)
                if not units:
                    prices.clear()
    return {'amount': amount, 'estimates': estimates}


def proportional(value, take, units):
    """Allocate integer kopecks, leaving any remainder in stock."""
    return (value * take * 2 + units) // (units * 2)


def value_inventory(rows):
    stock = dict(units=0, reserved=0, retail_minor=0, known_cost_minor=0, missing_cost_units=0)
    shipped = {}
    for _, group in groupby(rows, key=lambda row: row['product_id']):
        movements = list(group)
        product = movements[0]
        final = product['stock_quantity']
        stock['units'] += final
        stock['reserved'] += product['reserved_quantity']
        stock['retail_minor'] += final * product['retail']
        units = final - sum(row['delta'] for row in movements)
        opening = product['opening_cost']
        value = units * opening if units > 0 and opening is not None else 0
        unknown = units if opening is None else 0
        if units < 0:
            stock['missing_cost_units'] += final
            continue
        for row in movements:
            delta, kind, item = row['delta'], row['kind'], row['item_id']
            if not delta:
                continue
            if delta > 0:
                cost = None
                if kind == 'receipt' and row['receipt_cost'] is not None:
                    cost = delta * row['receipt_cost']
                elif kind == 'customer_return' and item in shipped:
                    remaining, amount = shipped[item]['unreturned']
                    if delta <= remaining:
                        cost = proportional(amount, delta, remaining)
                        shipped[item]['unreturned'] = (remaining - delta, amount - cost)
                        shipped[item]['returns'][row['movement_id']] = cost
                elif kind == 'opening_balance' and opening is not None:
                    cost = delta * opening
                elif kind == 'inventory_adjustment' and units and not unknown:
                    cost = proportional(value, delta, units)
                if cost is None:
                    unknown += delta
                else:
                    value += cost
            elif -delta > units:
                # Inconsistent legacy movement history cannot establish a basis.
                value, unknown = 0, final
                break
            elif unknown:
                # After a mixed withdrawal the remaining basis is unprovable.
                value, unknown = 0, units + delta
            else:
                amount = proportional(value, -delta, units)
                value -= amount
                if kind == 'shipment' and item:
                    shipped[item] = dict(item_id=item, cost_minor=amount, quantity=-delta,
                                         unreturned=(-delta, amount), returns={})
            units += delta
        stock['known_cost_minor'] += value
        stock['missing_cost_units'] += unknown
    stock['cost_minor'] = None if stock['missing_cost_units'] else stock['known_cost_minor']
    if stock['units'] and stock['missing_cost_units'] == stock['units']:
        stock['known_cost_minor'] = None
    return stock, shipped


LEGACY_COSTS = """
WITH lines AS (
 SELECT r.id,r.product_id,r.receipt_id,
        coalesce((c.after->>'purchase_unit_cost')::numeric,r.purchase_cost) AS cost,
        coalesce((c.after->>'quantity')::integer,r.quantity) AS quantity
 FROM inventory_receipt_items r
 LEFT JOIN LATERAL (
   SELECT after FROM inventory_receipt_changes
   WHERE receipt_id=r.receipt_id AND target_item_id=r.id AND operation='posted_correction'
   ORDER BY applied_revision DESC LIMIT 1
 ) c ON true
), receipts AS (
 SELECT l.*,m.created_at FROM lines l
 JOIN (SELECT receipt_id,product_id,min(created_at) AS created_at FROM inventory_movements
       WHERE movement_type='receipt' GROUP BY receipt_id,product_id) m USING(receipt_id,product_id)
 WHERE l.quantity>0
), allocated AS (
 SELECT a.order_item_id,sum(a.quantity) qty,sum(a.quantity*l.cost) cost
 FROM inventory_receipt_allocations a JOIN receipts l ON l.id=a.receipt_item_id
 GROUP BY a.order_item_id
)
SELECT i.id AS item_id,
 CASE WHEN a.qty=i.quantity THEN (a.cost*100)::bigint
      WHEN a.qty IS NULL AND count(DISTINCT r.cost)=1 AND sum(r.quantity)>=i.quantity
      THEN (min(r.cost)*100*i.quantity)::bigint END AS cost_minor
FROM order_items i
JOIN order_handovers h ON h.order_id=i.order_id AND NOT h.simulation
LEFT JOIN allocated a ON a.order_item_id=i.id
LEFT JOIN receipts r ON r.product_id=i.product_id AND r.created_at<=h.created_at
WHERE NOT EXISTS (SELECT 1 FROM inventory_movements m WHERE m.order_item_id=i.id AND m.movement_type='shipment')
GROUP BY i.id, a.qty, a.cost
"""
RETURNS = """
SELECT r.order_id, f.created_at, f.amount_minor, r.lines
FROM shop_financial_returns r JOIN shop_refund_facts f ON f.return_id=r.id
UNION ALL
SELECT r.order_id, f.created_at, f.amount_minor, r.lines
FROM shop_checkbox_returns r JOIN shop_checkbox_refund_facts f ON f.return_id=r.id
"""
MASTER_RETURNS = """
SELECT r.order_id, CAST(r.bank_proof->>'modified_at' AS timestamptz) AS created_at,
       p.amount_minor, '[]'::json AS lines
FROM master_mono_refunds r
JOIN master_mono_payments m ON m.order_id=r.order_id
JOIN order_payments p ON p.id=m.payment_id AND NOT p.simulation
WHERE r.bank_proof->>'invoice_id'=m.proof->>'invoice_id'
  AND r.bank_proof->>'amount_minor'=CAST(p.amount_minor AS text)
  AND r.bank_proof->>'remaining_minor'='0'
  AND r.bank_proof->>'modified_at' IS NOT NULL
"""
RESTOCK = """
SELECT id AS movement_id, order_item_id AS item_id, created_at, on_hand_delta AS quantity
FROM inventory_movements WHERE movement_type='customer_return' AND on_hand_delta>0
"""
REWARDS = """
SELECT r.order_item_id AS item_id, r.reward_minor, r.rate_bps, r.needs_review,
       r.master_id, r.master_name, coalesce(m.avatar_url, m.photo_url) AS avatar_url
FROM master_reward_entries r
LEFT JOIN masters m ON m.id = r.master_id
"""
BANK = "SELECT payment_id, binding, fee_minor, refunds, checked_at FROM product_sales_bank"
ITEMS = "SELECT order_item_id AS item_id, direct_minor, reward_exempt FROM product_sales_item_costs"
MONTHS = "SELECT to_char(period, 'YYYY-MM') AS month, overhead_minor, taxes_minor FROM product_sales_month_costs"


async def read_source(session):
    async def query(sql):
        return [dict(row) for row in (await session.execute(text(sql))).mappings()]

    data = {}
    for key, sql in [('sales', SALES),
                     ('returns', RETURNS), ('restock', RESTOCK)]:
        data[key] = await query(sql)
    movements = await query(VALUATION)
    stock, shipped = value_inventory(movements)
    data['purchases'] = purchase_basis(movements)
    data['replenishment'] = replenish(movements, {s['item_id'] for s in data['sales']})
    data['stock'] = [stock]
    for movement in data['restock']:
        if movement['item_id'] in shipped:
            movement['cost_minor'] = shipped[movement['item_id']]['returns'].get(movement['movement_id'])
    data['costs'] = [dict(item_id=row['item_id'], cost_minor=shipped[row['item_id']]['cost_minor'])
                     for row in data['sales'] if row['item_id'] in shipped
                     and shipped[row['item_id']]['quantity'] == row['quantity']]
    if any(row['item_id'] not in shipped for row in data['sales']):
        data['costs'].extend(await query(LEGACY_COSTS))
    for key, table, sql in [('rewards', 'master_reward_entries', REWARDS),
                            ('bank', 'product_sales_bank', BANK),
                            ('items', 'product_sales_item_costs', ITEMS),
                            ('months', 'product_sales_month_costs', MONTHS)]:
        exists = await session.scalar(text("SELECT to_regclass(:name) IS NOT NULL"), {'name': table})
        data[key] = await query(sql) if exists else []
    if await session.scalar(text("SELECT to_regclass('master_mono_refunds') IS NOT NULL")):
        data['returns'].extend(await query(MASTER_RETURNS))
    known = {r['item_id'] for r in data['rewards']}
    data['rewards'].extend(r for r in await local_rewards(session) if r['item_id'] not in known)
    return data


async def attach_product_images(session, report: Report) -> None:
    ids = {row.product_id for row in report.products if row.product_id}
    if not ids:
        return
    products = await session.scalars(select(Product).where(Product.id.in_(ids)).options(
        load_only(Product.id, Product.image_url, Product.attributes_json),
        selectinload(Product.images), selectinload(Product.image_variants),
    ))
    photos = {product.id: next(iter(product_image_urls(product)), None) for product in products}
    for row in report.products:
        row.display_image_url = photos.get(row.product_id)


async def local_rewards(session):
    """Use the rate and seller frozen at handover. Round once per discounted order."""
    from app.services.product_sales.report import allocate, KYIV
    from app.services.balance_events import MOVEMENTS
    if not await session.scalar(text("SELECT to_regclass('balance_sellers') IS NOT NULL")):
        return []
    query = """
        SELECT s.*,seller.master_name,seller.master_id,seller.rate_bps,
               b.refunds, EXISTS (SELECT FROM inventory_movements mv
                   WHERE mv.order_id=s.order_id AND mv.movement_type='customer_return') AS restocked
        FROM (""" + SALES + """) s
        JOIN balance_sellers seller USING (order_id)
        JOIN (""" + MOVEMENTS + """) b ON b.payment_id=s.payment_id
        ORDER BY s.order_id,s.item_id
    """
    held = set()
    if await session.scalar(text("SELECT to_regclass('master_mono_refunds') IS NOT NULL")):
        held.update(await session.scalars(text("SELECT order_id FROM master_mono_refunds")))
    result = []
    for order, group in groupby(await session.execute(text(query)), key=lambda r: r.order_id):
        rows = list(group)
        row = rows[0]
        lines = [r.line_minor for r in rows]
        total = (row.amount_minor * row.rate_bps + 5000) // 10000
        if not sum(lines):
            continue
        for line, amount in zip(rows, allocate(total, lines)):
            result.append(dict(item_id=line.item_id, order_id=order, reward_minor=amount,
                               rate_bps=row.rate_bps, master_id=row.master_id, master_name=row.master_name,
                               avatar_url=None, day=row.sold_at.astimezone(KYIV).date(),
                               needs_review=bool(row.refunds or row.restocked or order in held)))
    return result


def replenish(movements, sold_items):
    """Restore sold units, consuming later receipts and physical returns per SKU."""
    result = []
    for product_id, group in groupby(movements, key=lambda r: r['product_id']):
        missing = 0
        for row in group:
            if row['kind'] == 'shipment' and row['item_id'] in sold_items:
                missing -= row['delta']
            elif row['kind'] == 'receipt' or (row['kind'] == 'customer_return' and row['item_id'] in sold_items):
                missing = max(0, missing - row['delta'])
        if missing:
            price = row['replacement_price']
            result.append(dict(product_id=product_id, name=row['name'], units=missing,
                               amount_minor=price * missing if price else None,
                               estimate=row['fallback_price']))
    return result
