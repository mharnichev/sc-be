"""Project money movements once per payment, independently of shipment or stock."""
from collections import defaultdict
from datetime import datetime
from types import SimpleNamespace
from uuid import NAMESPACE_URL, uuid5
from zoneinfo import ZoneInfo

from sqlalchemy import select, text

from app.models.shop_balance import ShopBalanceEntry
from app.services.product_sales.source import MASTER_RETURNS

KYIV = ZoneInfo("Europe/Kyiv")

# Keep the bank binding identical to the product report. Payment and handover
# can occur in different months, so a completed sale is not a prerequisite.
PAYMENTS = """
SELECT p.id AS payment_id, p.order_id, o.channel, p.method, p.amount_minor, p.created_at,
       coalesce(m.proof,e.proof) AS proof,
       md5(concat_ws('|', p.id, p.amount_minor, coalesce(m.proof,e.proof)->>'merchant_id',
                     coalesce(m.proof,e.proof)->>'invoice_id')) AS binding
FROM order_payments p JOIN orders o ON o.id=p.order_id
LEFT JOIN master_mono_payments m ON m.payment_id=p.id AND m.order_id=o.id
LEFT JOIN shop_payment_evidence e ON e.payment_id=p.id AND e.order_id=o.id
LEFT JOIN shop_payment_confirmations c ON c.payment_id=p.id AND c.order_id=o.id
WHERE NOT o.simulation AND NOT p.simulation AND p.amount_minor=o.total_amount*100
AND (
 (o.channel='backoffice_pos' AND p.method='cash' AND p.source='pos_cash'
    AND o.status='completed' AND EXISTS (
        SELECT FROM order_handovers h WHERE h.order_id=o.id AND NOT h.simulation))
 OR (o.channel='backoffice_pos' AND p.method='card' AND p.source='master_mono_provider'
     AND m.id IS NOT NULL)
 OR (o.channel='shop' AND c.authority=e.authority AND (
      (p.source='shop_provider' AND p.method='card' AND e.authority='provider')
      OR (p.source='shop_manual' AND p.method='cod' AND e.authority='manual')))
)
"""

MOVEMENTS = """
SELECT s.*, b.fee_minor, b.refunds,
 (SELECT json_agg(json_build_object('amount',f.amount_minor,'at',f.created_at) ORDER BY f.id)
  FROM shop_checkbox_refund_facts f JOIN shop_checkbox_returns r ON r.id=f.return_id
  WHERE r.order_id=s.order_id AND f.authority='manual' AND s.channel='shop') AS local_refunds
FROM (""" + PAYMENTS + """) s
LEFT JOIN product_sales_bank b ON b.payment_id=s.payment_id AND b.binding=s.binding
"""


def payment_events(row):
    amount, method = row['amount_minor'], row['method']
    proof = row['proof'] or {}
    shop = row['channel'] == 'shop'
    label = 'Магазин' if shop else 'Барбершоп'
    fee = 0
    if method != 'cash':
        if proof.get('verified') is not True or proof.get('currency') != 'UAH':
            return
        if method == 'cod':
            fee = proof.get('fee_minor')
            net = proof.get('net_amount_minor')
            if (type(fee) is not int or type(net) is not int or min(fee, net) < 0
                    or fee + net != amount or proof.get('gross_amount_minor') != amount):
                return
        else:
            if (proof.get('authority') != 'provider' or proof.get('transport') != 'https'
                    or proof.get('status') != 'success' or proof.get('amount_minor') != amount
                    or not proof.get('invoice_id') or not proof.get('merchant_id')):
                return
            fee = row['fee_minor']
    source = {'cash': 'Готівка', 'cod': 'Післяплата', 'card': 'Monobank'}[method]

    def event(key, title, value, at):
        return dict(id=uuid5(NAMESPACE_URL, f"soulcuts/payment/{row['payment_id']}/{key}"),
                    order_id=row['order_id'], kind='income' if key == 'payment' else 'expense',
                    description=f"{title} · {label} · {source} · №{row['order_id']}",
                    amount_minor=value, created_at=at, entry_date=at.astimezone(KYIV).date(),
                    author_email='Автоматично')

    confirmed = proof.get('settled_at' if method == 'cod' else 'accepted_at')
    paid_at = datetime.fromisoformat(confirmed) if confirmed else row['created_at']
    sale = event('payment', 'Оплата', amount, paid_at)
    sale['fee_pending'] = fee is None
    sale['net'] = amount - (fee or 0)
    yield sale
    if fee and 0 < fee <= amount:
        commission = event('fee', 'Комісія', fee, paid_at)
        commission['settled_net'] = sale['net']
        yield commission

    # Match by multiplicity, preserving two legitimate equal partial refunds.
    # Keep the same identity when bank confirmation arrives after a local fact.
    local = list(row['local_refunds'] or [])
    refunds = list(row['refunds'] or [])
    for refund in refunds:
        match = next((r for r in local if r['amount'] == refund['amount']), None)
        if match:
            local.remove(match)
    if refunds and local:
        # Conflicting splits cannot be safely added to the bank total.
        sale['refund_conflict'] = True
    elif not refunds:
        refunds = local
    if sum(r['amount'] for r in refunds) > amount:
        sale['refund_conflict'] = True
        return
    counts = defaultdict(int)
    for refund in sorted(refunds, key=lambda r: datetime.fromisoformat(r['at'])):
        value = refund['amount']
        counts[value] += 1
        yield event(f'refund/{value}/{counts[value]}', 'Повернення', value, datetime.fromisoformat(refund['at']))


def reconcile(entries, payments, launch, reviews, costs=()):
    manual = defaultdict(list)
    by_day = {}
    automatic = list(costs)
    for entry in entries:
        day = entry.entry_date or entry.created_at.astimezone(KYIV).date()
        if entry.receipt_id is None:
            if entry.capital:
                yield entry
                continue
            manual[entry.kind, entry.amount_minor].append((day, entry.description))
            by_day[entry.kind, day] = entry.description
            yield entry
        elif entry.created_at < launch:
            # Existing linked purchases are already in the opening journal.
            yield entry
        else:
            automatic.append({**{c.name: getattr(entry, c.name) for c in ShopBalanceEntry.__table__.columns},
                              'entry_date': day})
    for payment in payments:
        automatic.extend(payment_events(payment))
    for item in automatic:
        decision = reviews.get(item['id'])
        if decision and decision.amount_minor == item['amount_minor']:
            item['decision'] = decision.include
            if not decision.include:
                item['review_reason'] = 'Уже враховано вручну'
        else:
            day = item['entry_date']
            # A single manual row can cover the whole day's takings or a
            # settlement after commission. Never silently merge those rows.
            candidates = [(item['kind'], item['amount_minor'])]
            for key in ('net', 'settled_net'):
                if item.get(key):
                    candidates.append(('income', item[key]))
            for candidate in candidates:
                for when, description in manual.get(candidate, ()):
                    if abs((when - day).days) <= 7 or when.replace(day=1) == day.replace(day=1):
                        item['review_reason'] = f"Можливий збіг · {when} · {description}"
                        break
                if 'review_reason' in item:
                    break
            if (item['kind'], day) in by_day:
                item.setdefault('review_reason', f"Ручний запис за цей день · {by_day[item['kind'], day]}")
            if (item['created_at'] < launch and not item.get('automatic')) or day < launch.astimezone(KYIV).date():
                item.setdefault('review_reason', 'Операція до запуску автоматизації')
        yield SimpleNamespace(**item)


async def journal(session):
    launch = await session.scalar(text("SELECT started_at FROM balance_launch"))
    reviews = {r.event_id: r for r in await session.execute(text("SELECT * FROM balance_reviews"))}
    entries = (await session.scalars(select(ShopBalanceEntry))).all()
    payments = (await session.execute(text(MOVEMENTS))).mappings()
    if await session.scalar(text("SELECT to_regclass('master_mono_refunds') IS NOT NULL")):
        # Some deployments also have local, bank-verified POS reversals.
        pos = {r.order_id: [{'amount': r.amount_minor, 'at': r.created_at.isoformat()}]
               for r in await session.execute(text(MASTER_RETURNS))}
        payments = (dict(row, local_refunds=pos[row.order_id]) if row.order_id in pos else row
                    for row in payments)
    from app.services.operating_costs import cost_events
    costs = [item async for item in cost_events(session)]
    return list(reconcile(entries, payments, launch, reviews, costs))
