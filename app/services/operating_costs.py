"""Project due expenses separately from cash. No payment initiation."""
import calendar
from datetime import date, datetime, time
from uuid import NAMESPACE_URL, uuid5
from zoneinfo import ZoneInfo

from sqlalchemy import text

from app.core.config import settings

KYIV = ZoneInfo('Europe/Kyiv')
INSERT_COST = text("""
    INSERT INTO balance_costs(source_key,label,amount_minor,paid_on,order_id,actor_id)
    VALUES (:key,:label,:amount,:paid,:order_id,:actor)
    ON CONFLICT DO NOTHING RETURNING source_key
""")


def due(plan, month):
    first = plan['first_due']
    day = min(first.day, calendar.monthrange(month.year, month.month)[1])
    target = month.replace(day=day)
    if (target < first or (plan['annual'] and month.month != first.month)
            or (plan['stopped_from'] and target >= plan['stopped_from'])):
        return None
    return dict(key=f"plan/{plan['id']}/{target:%Y-%m}", label=plan['label'], day=target,
                currency=plan['currency'], amount=plan['expected_minor'], order_id=None)


def fixed_charges(plans, recorded, today):
    """One deterministic charge per due period. An explicit amount replaces it."""
    for plan in plans:
        if plan['currency'] != 'UAH' or not plan['expected_minor']:
            continue
        month = plan['first_due'].replace(day=1)
        while month <= today and (not plan['stopped_from'] or month < plan['stopped_from']):
            item = due(plan, month)
            if item and item['day'] <= today and item['key'] not in recorded:
                yield expense(item['key'], item['label'], item['day'], item['amount'], None, scheduled=True)
            step = 12 if plan['annual'] else 1
            year, index = divmod(month.month - 1 + step, 12)
            month = month.replace(year=month.year + year, month=index + 1)


async def cost_events(session):
    rows = await session.execute(text("""
        SELECT source_key,label,paid_on,amount_minor,order_id FROM balance_costs
    """))
    recorded = set()
    for key, label, day, amount, order in rows:
        recorded.add(key)
        yield expense(key, label, day, amount, order)
    today = datetime.now(KYIV).date()
    plans = (await session.execute(text('SELECT * FROM balance_plans'))).mappings()
    for item in fixed_charges(plans, recorded, today):
        yield item
    for day, amount, verified in await session.execute(text(SMS), dict(start=date(2000, 1, 1), end=today,
                                                                      account=settings.sms_club_account_key)):
        if verified:
            yield expense(f'sms/{day}', 'SMS Club · використано за день', day, int(amount), None)
    if await session.scalar(text("SELECT to_regclass('master_reward_settlements') IS NOT NULL")):
        for row in await session.execute(text("SELECT id,master_name,paid_at,total_minor FROM master_reward_settlements")):
            yield expense(f"settlement/{row.id}", f"Виплата за косметику · {row.master_name}",
                          row.paid_at.astimezone(KYIV).date(), row.total_minor, None)


def expense(key, label, day, amount, order, *, scheduled=False):
    return dict(id=uuid5(NAMESPACE_URL, 'soulcuts/operating/' + key), automatic=True,
                order_id=order, description=label, amount_minor=amount, kind='expense',
                entry_date=day, created_at=datetime.combine(day, time.min, KYIV),
                author_email='За графіком' if scheduled else 'Автоматично', scheduled=scheduled)


SMS = """
WITH observations AS (
    SELECT accepted_at, (result_json->>'balance_minor')::bigint AS amount
    FROM sms_queue_jobs WHERE operation='balance' AND account_key=:account
      AND status='accepted' AND result_json->>'balance_minor' IS NOT NULL
), changes AS (
    SELECT (accepted_at AT TIME ZONE 'Europe/Kyiv')::date AS day,
           accepted_at, lag(accepted_at) OVER (ORDER BY accepted_at) AS previous_at,
           lag(amount) OVER (ORDER BY accepted_at) - amount AS cost
    FROM observations
), daily AS (
    SELECT day, sum(greatest(cost,0)) AS amount,
        bool_and(cost=0 OR (cost>0 AND accepted_at-previous_at <= interval '30 minutes' AND EXISTS (
            SELECT FROM sms_queue_jobs j WHERE j.operation='send' AND j.account_key=:account
              AND j.provider_message_id IS NOT NULL AND j.accepted_at>changes.previous_at
              AND j.accepted_at<=changes.accepted_at))) AS verified
    FROM changes WHERE day>=:start AND day<:end GROUP BY day
)
SELECT day,amount,verified FROM daily WHERE amount>0 AND NOT EXISTS (
    SELECT FROM balance_costs c WHERE c.source_key='sms/' || to_char(day,'YYYY-MM-DD')
)
"""
DELIVERY = """
SELECT s.id,s.order_id,s.sender_delivery_minor,
    (coalesce(s.provider_event_at,s.last_checked_at) AT TIME ZONE 'Europe/Kyiv')::date AS day
FROM order_shipments s JOIN orders o ON o.id=s.order_id
WHERE NOT s.simulation AND NOT o.simulation AND s.carrier='nova_poshta'
  AND s.return_of_shipment_id IS NULL AND s.tracking_status='delivered'
  AND s.sender_delivery_minor>0 AND s.active
"""


async def schedule(session, start, end):
    from app.services.product_sales.source import local_rewards
    plans = (await session.execute(text('SELECT * FROM balance_plans ORDER BY id'))).mappings().all()
    today = datetime.now(KYIV).date()
    items = []
    for plan in plans:
        item = due(plan, start)
        if item:
            item['scheduled'] = bool(item['currency'] == 'UAH' and item['amount'] and item['day'] <= today)
            items.append(item)
    for day, amount, verified in await session.execute(text(SMS), dict(start=start, end=min(today, end),
                                                            account=settings.sms_club_account_key)):
        if verified:
            continue
        items.append(dict(key=f'sms/{day}', label='SMS Club · зменшення балансу', day=day,
                          currency='UAH', amount=int(amount), order_id=None))
    for row in await session.execute(text(DELIVERY)):
        if row.day and start <= row.day < end:
            items.append(dict(key=f'np/{row.id}', label=f'Нова пошта · замовлення №{row.order_id}',
                              day=row.day, currency='UAH', amount=row.sender_delivery_minor, order_id=row.order_id))
    rewards = {}
    external = bool(await session.scalar(text("SELECT to_regclass('master_reward_entries') IS NOT NULL")))
    # Estimated commissions affect product profit only. In the presence of the
    # masters ledger only its recorded settlements can reduce cash.
    for r in ([] if external else await local_rewards(session)):
        if r['needs_review'] or not r['reward_minor']:
            continue
        order_id = r['order_id']
        item = rewards.setdefault(order_id, dict(key=f'reward/{order_id}', order_id=order_id,
            label=f"Винагорода · {r['master_name']} · №{order_id}", day=r['day'], amount=0, currency='UAH'))
        item['amount'] += r['reward_minor']
    items.extend(r for r in rewards.values() if start <= r['day'] < end)
    paid = set(await session.scalars(text('SELECT source_key FROM balance_costs')))
    return dict(items=[item for item in items if item['key'] not in paid],
                plans=[dict(p) for p in plans if not p['stopped_from']],
                external_rewards=external)
