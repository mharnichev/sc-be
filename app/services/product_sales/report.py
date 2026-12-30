"""Product ledger. All amounts are in integer UAH minor units."""
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from itertools import groupby
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel

KYIV = ZoneInfo('Europe/Kyiv')
Channel = Literal['shop', 'backoffice_pos']
CHANNELS = ('shop', 'backoffice_pos')


class Amounts(BaseModel):
    units: int | None
    gross_minor: int
    refunds_minor: int
    cost_minor: int | None
    original_fee_minor: int | None
    fees_minor: int | None
    after_bank_minor: int | None
    rewards_minor: int | None
    direct_expenses_minor: int | None
    contribution_minor: int | None


class ByChannel(Amounts):
    channel: Channel


class MasterReward(BaseModel):
    master_id: int
    name: str
    avatar_url: str | None
    amount_minor: int | None


class ByProduct(ByChannel):
    display_image_url: str | None = None
    masters: list[MasterReward]
    product_id: int
    name: str
    reward_bps: int | None
    issues: list[str]


class Stock(BaseModel):
    units: int
    reserved: int
    cost_minor: int | None
    known_cost_minor: int | None = None
    retail_minor: int | None
    missing_cost_units: int


class Replacement(BaseModel):
    product_id: int
    name: str
    units: int
    amount_minor: int | None
    estimate: bool


class Report(BaseModel):
    purchased_minor: int | None = None
    recovered_minor: int | None = None
    recovered_estimated: bool = False
    owner_capital_minor: int = 0
    replenishment: list[Replacement] = []
    journal_balance_minor: int | None = None
    as_of: datetime
    total: Amounts
    channels: list[ByChannel]
    products: list[ByProduct]
    product_count: int
    issues: list[str]
    overhead_minor: int | None
    taxes_minor: int | None
    net_profit_minor: int | None
    stock: Stock


def date_time(value):
    return value if isinstance(value, datetime) else datetime.fromisoformat(value)


def period(value):
    return date_time(value).astimezone(KYIV).strftime('%Y-%m')


def allocate(amount, weights):
    """Largest remainder, in stable item-id order."""
    total = sum(weights)
    if total <= 0 or min(weights) < 0 or amount < 0:
        raise ValueError('Invalid sale amounts')
    parts = [amount * w // total for w in weights]
    for i in sorted(range(len(weights)), key=lambda i: -(amount * weights[i] % total))[:amount-sum(parts)]:
        parts[i] += 1
    return parts


def subtract(amount, *expenses):
    return None if None in expenses or amount is None else amount - sum(expenses)


def master_rewards(lines):
    grouped = {}
    for line in lines:
        reward = line.get('reward')
        if not reward:
            continue
        master = grouped.setdefault(reward['master_id'], MasterReward(
            master_id=reward['master_id'], name=reward['master_name'],
            avatar_url=reward.get('avatar_url'), amount_minor=0))
        amount = line['rewards_minor']
        if amount is None:
            master.amount_minor = None
        elif master.amount_minor is not None:
            master.amount_minor += amount
    return list(grouped.values())


def combine(lines):
    result = {}
    for key in Amounts.model_fields:
        values = [line[key] for line in lines]
        result[key] = None if None in values else sum(values)
    return result


def payment(row, observations, now):
    if row['method'] == 'cash':
        return 0, [], None
    if row['verified_cod']:
        try:
            gross, fee, net = (int(row[k]) for k in ('cod_gross', 'cod_fee', 'cod_net'))
            if gross == row['amount_minor'] == fee + net and min(fee, net) >= 0:
                return fee, [], None
        except (ValueError, TypeError):
            pass
    bank = observations.get(row['payment_id'])
    if not bank or bank['binding'] != row['binding']:
        return None, [], 'Немає звірки платежу'
    stale = now - date_time(bank['checked_at']) > timedelta(hours=24)
    return bank['fee_minor'], bank['refunds'], 'Звірка старша за добу' if stale else None


def refund_events(rows, local, bank, bases):
    """A matched local refund supplies item detail for a bank event, never a second debit."""
    pending = list(local)
    events = []
    mismatch = False
    for event in bank:
        match = next((r for r in pending if r['amount_minor'] == event['amount']), None)
        if match:
            pending.remove(match)
        events.append((event['at'], event['amount'], match))
    for r in pending:
        if bank:
            mismatch = True
        else:
            events.append((r['created_at'], r['amount_minor'], r))
    by_item = defaultdict(list)
    for at, amount, detail in events:
        if detail and detail.get('lines') and sum(x['total_minor'] for x in detail['lines']) == amount and all(
                x['order_item_id'] in bases for x in detail['lines']):
            for line in detail['lines']:
                by_item[line['order_item_id']].append((at, line['total_minor'], line['quantity']))
        elif amount == rows[0]['amount_minor']:
            for row in rows:
                by_item[row['item_id']].append((at, bases[row['item_id']], row['quantity']))
        elif len(rows) == 1:
            by_item[rows[0]['item_id']].append((at, amount, None))
        else:
            # Preserve the exact order total without assigning it to an arbitrary SKU.
            by_item[None].append((at, amount, None))
    return by_item, mismatch


def build_report(data, month=None, page=1, limit=25):
    now = date_time(data.get('as_of') or datetime.now(UTC))
    def included(at):
        return not month or period(at) == month

    def index(key, field='item_id'):
        return {row[field]: row for row in data[key]}

    costs, rewards, items = index('costs'), index('rewards'), index('items')
    bank = index('bank', 'payment_id')
    returns, restocked = defaultdict(list), defaultdict(list)
    for refund in data['returns']:
        returns[refund['order_id']].append(refund)
    for movement in data['restock']:
        restocked[movement['item_id']].append(movement)

    purchases = data.get('purchases', {})
    recovered = 0
    estimated = False
    groups = defaultdict(list)
    issues = set()
    for order_id, group in groupby(data['sales'], key=lambda row: row['order_id']):
        rows = list(group)
        first = rows[0]
        sold = included(first['sold_at'])
        gross = [r['line_minor'] for r in rows]
        discounts = allocate(sum(gross) - first['amount_minor'], gross)
        bases = {r['item_id']: r['line_minor']-disc for r, disc in zip(rows, discounts)}
        fee, cancellations, problem = payment(first, bank, now)
        fees = allocate(fee, list(bases.values())) if fee is not None else [None]*len(rows)
        refunds, mismatch = refund_events(rows, returns[order_id], cancellations, bases)
        if refunds[None] or mismatch:
            recovered = None
        if refunds[None]:
            amounts = [a for at, a, _ in refunds[None] if included(at)]
            if amounts:
                groups[(0, first['channel'])].append(dict(
                    name='Повернення без розподілу', units=None, gross_minor=0,
                    refunds_minor=sum(amounts), cost_minor=0, original_fee_minor=0,
                    fees_minor=None, after_bank_minor=None, rewards_minor=None,
                    direct_expenses_minor=0, contribution_minor=None, reward_bps=None,
                    issues={'Потрібен розподіл повернення за товарами'}))
        for row, item_fee in zip(rows, fees):
            key = row['item_id']
            # Lifetime capital recovery is independent of the sales filter and stock returns.
            if recovered is not None:
                paid = bases[key] - sum(a for _, a, _ in refunds[key])
                if paid < 0 or (paid and (problem or item_fee is None)):
                    recovered = None
                elif paid:
                    qty = row['quantity']
                    returned = sum(q or 0 for _, _, q in refunds[key])
                    cost = costs.get(key, {}).get('cost_minor')
                    estimate = purchases.get('estimates', {}).get(key)
                    if cost is None and estimate and estimate[0] == qty:
                        cost = qty * estimate[1]
                        estimated = True
                    if (cost is None or returned > qty or any(q is None for _, _, q in refunds[key])
                            or (returned and item_fee)):
                        recovered = None
                    else:
                        basis = (cost * (qty - returned) + qty // 2) // qty
                        recovered += min(basis, max(0, paid - item_fee))
            events = [(a, q) for at, a, q in refunds[key] if included(at)]
            restocks = [m for m in restocked[key] if included(m['created_at'])]
            back = sum(m['quantity'] for m in restocks)
            if not (sold or events or back):
                continue
            flags = set()
            if problem:
                flags.add(problem)
            if mismatch:
                flags.add('Повернення в банку та обліку не збігаються')
            amount = bases[key] if sold else 0
            qty = row['quantity']
            refunded = sum(a for a, _ in events)
            unknown_qty = any(q is None for _, q in events)
            units = None if unknown_qty else (qty if sold else 0)-sum(q for _, q in events)
            if unknown_qty:
                flags.add('Уточніть кількість повернених одиниць')
            if events and sum(m['quantity'] for m in restocked[key]) < sum(q or 0 for _, _, q in refunds[key]):
                flags.add('Повернення на склад не підтверджено')
            cost = costs.get(key, {}).get('cost_minor')
            if not sold and not back:
                cost = 0
            elif cost is not None and back and all(m.get('cost_minor') is not None for m in restocks):
                cost = (cost if sold else 0) - sum(m['cost_minor'] for m in restocks)
            elif cost is not None and back:
                cost = ((cost if sold else 0) - cost * back // qty
                        if back <= qty and cost * back % qty == 0 else None)
            if cost is None:
                flags.add('Собівартість партії невідома')
            original = item_fee if sold else 0
            actual_fee = original
            if events and item_fee != 0:
                flags.add('Повернення комісії не підтверджено')
                actual_fee = None
            if problem or mismatch:
                actual_fee = None
            reward = rewards.get(key)
            verified = items.get(key, {})
            rate = reward['rate_bps'] if reward else None
            accrued = reward['reward_minor'] if reward else (0 if verified.get('reward_exempt') else None)
            if not sold:
                accrued = 0
            if (reward and reward['needs_review']) or (events and not verified.get('reward_exempt')):
                accrued = None
            if accrued is None:
                flags.add('Потрібна звірка винагороди майстра')
            direct = verified.get('direct_minor') if sold else 0
            if direct is None:
                flags.add('Прямі витрати не звірені')
            after = subtract(amount-refunded, cost, actual_fee)
            if refunds[None] and any(included(at) for at, _, _ in refunds[None]):
                flags.add('Потрібен розподіл повернення за товарами')
                after = None
            contribution = subtract(after, accrued, direct)
            groups[(row['product_id'], row['channel'])].append(dict(
                name=row['name'], units=units, gross_minor=amount, refunds_minor=refunded,
                cost_minor=cost, original_fee_minor=original, fees_minor=actual_fee,
                after_bank_minor=after, rewards_minor=accrued, direct_expenses_minor=direct,
                contribution_minor=None if flags else contribution, reward_bps=rate, reward=reward, issues=flags))

    products = []
    for (product_id, channel), lines in groups.items():
        rates = {line['reward_bps'] for line in lines}
        flags = set.union(*(line['issues'] for line in lines))
        issues.update(flags)
        products.append(dict(product_id=product_id, channel=channel, name=lines[-1]['name'],
                             reward_bps=rates.pop() if len(rates)==1 else None, issues=sorted(flags),
                             masters=master_rewards(lines), **combine(lines)))
    products.sort(key=lambda p: (-p['gross_minor'], p['product_id'], p['channel']))
    channels = [dict(channel=c, **combine([p for p in products if p['channel']==c])) for c in CHANNELS]
    total = combine(channels)
    months = index('months', 'month')
    if month:
        required = {month}
    else:
        end = period(now)
        start = min([end, *months, *(period(row['sold_at']) for row in data['sales'])])
        required = {f'{y}-{m:02}' for y in range(int(start[:4]), int(end[:4])+1)
                    for m in range(1,13) if start <= f'{y}-{m:02}' <= end}
    overhead = taxes = None
    if required <= months.keys():
        overhead = sum(months[m]['overhead_minor'] for m in required)
        taxes = sum(months[m]['taxes_minor'] for m in required)
    else:
        issues.add('Загальні витрати та податки не звірені за весь період')
    return Report(purchased_minor=purchases.get('amount'), recovered_minor=recovered,
                  recovered_estimated=estimated and recovered is not None,
                  as_of=now, replenishment=data.get("replenishment", []), stock=data['stock'][0], channels=channels, total=total,
                  products=products[(page-1)*limit:page*limit], product_count=len(products),
                  overhead_minor=overhead, taxes_minor=taxes, issues=sorted(issues),
                  net_profit_minor=subtract(total['contribution_minor'], overhead, taxes))
