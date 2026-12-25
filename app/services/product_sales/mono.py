"""Run separately with python -m app.services.product_sales.mono."""
import asyncio
import json
from datetime import UTC, datetime

from sqlalchemy import text

from app.services.product_sales.source import SALES

CANDIDATES = """
SELECT DISTINCT s.payment_id, s.binding, s.channel, s.amount_minor,
       coalesce(m.proof,e.proof)->>'merchant_id' AS merchant,
       coalesce(m.proof,e.proof)->>'invoice_id' AS invoice,
       coalesce(m.proof,e.proof)->>'created_at' AS issued
FROM (""" + SALES + """) s
LEFT JOIN master_mono_payments m ON m.payment_id=s.payment_id
LEFT JOIN shop_payment_evidence e ON e.payment_id=s.payment_id
WHERE coalesce(m.proof,e.proof)->>'authority'='provider'
 AND coalesce(m.proof,e.proof)->>'transport'='https'
 AND coalesce(m.proof,e.proof)->>'currency'='UAH'
 AND coalesce(m.proof,e.proof)->>'status'='success'
ORDER BY s.payment_id
"""
UPSERT = """
INSERT INTO product_sales_bank (payment_id, binding, fee_minor, refunds, checked_at)
VALUES (:payment_id, :binding, :fee_minor, CAST(:refunds AS jsonb), :checked_at)
ON CONFLICT (payment_id) DO UPDATE SET
 binding=excluded.binding, fee_minor=excluded.fee_minor, refunds=excluded.refunds,
 checked_at=excluded.checked_at
WHERE product_sales_bank.checked_at < excluded.checked_at
"""


def instant(value):
    result = datetime.fromisoformat(value)
    if not result.tzinfo:
        raise ValueError('Missing bank time zone')
    return result


def reconcile(row, status, statement):
    amount = row['amount_minor']
    hits = [i for i in statement['list'] if i.get('invoiceId') == row['invoice']]
    if len(hits) != 1:
        raise ValueError('Statement not unique')
    entry = hits[0]
    fee = (status.get('paymentInfo') or {}).get('fee')
    if (not row['invoice'] or status.get('invoiceId') != row['invoice']
            or status.get('status') not in ('success', 'reversed')
            or entry.get('status') != 'success'
            or any(x.get('ccy') != 980 or x.get('amount') != amount for x in (status, entry))
            or type(fee) is not int or not 0 <= fee <= amount
            or entry.get('profit') != amount - fee):
        raise ValueError('Payment does not reconcile')
    refunds = []
    for cancel in status.get('cancelList') or []:
        if cancel.get('status') == 'failure':
            continue
        if (cancel.get('status') != 'success' or type(cancel.get('amount')) is not int
                or cancel['amount'] <= 0):
            raise ValueError('Unsettled refund')
        refunds.append({'amount': cancel['amount'], 'at': instant(cancel['modifiedDate']).isoformat()})
    final = amount - sum(r['amount'] for r in refunds)
    if (final < 0 or final != status.get('finalAmount')
            or (status['status'] == 'reversed' and final != 0)
            or sorted(c['amount'] for c in entry.get('cancelList') or []) != sorted(r['amount'] for r in refunds)):
        raise ValueError('Refund mismatch')
    return dict(payment_id=row['payment_id'], binding=row['binding'], fee_minor=fee,
                refunds=refunds, checked_at=datetime.now(UTC))


async def collect(session, pause=2):
    from app.services import master_mono, shop_payments
    from app.services.monobank_provider import MonobankError

    candidates = (await session.execute(text(CANDIDATES))).mappings().all()
    # Release the database connection while waiting for the bank.
    await session.rollback()
    observations, failures = [], 0
    gateways, statements, blocked = {}, {}, set()
    for row in candidates:
        try:
            channel = row['channel']
            if channel in blocked:
                failures += 1
                continue
            if channel not in gateways:
                gateway = master_mono.gateway() if channel == 'backoffice_pos' else shop_payments.gateway()
                if not gateway.available or gateway.test_only:
                    raise ValueError('Live merchant unavailable')
                await gateway.readiness()
                gateways[channel] = gateway
            gateway = gateways[channel]
            if row['merchant'] != gateway.profile['merchant_id']:
                raise ValueError('Merchant mismatch')
            start = int(instant(row['issued']).timestamp()) // 86400 * 86400
            key = (channel, start)
            if key not in statements:
                await asyncio.sleep(pause)
                statements[key] = await gateway._get('/api/merchant/statement', params={
                    'from': start, 'to': min(start + 172800, int(datetime.now(UTC).timestamp()))})
            await asyncio.sleep(pause)
            status = await gateway._get('/api/merchant/invoice/status', params={'invoiceId': row['invoice']})
            observations.append(reconcile(row, status, statements[key]))
        except MonobankError as error:
            failures += 1
            if error.code == 'monobank_unavailable':
                blocked.add(channel)
        except (KeyError, ValueError, TypeError, AttributeError):
            failures += 1
    return observations, failures


async def main():
    from app.core.database import AsyncSessionLocal
    async with AsyncSessionLocal() as session:
        rows, failures = await collect(session)
        for row in rows:
            await session.execute(text(UPSERT), {**row, 'refunds': json.dumps(row['refunds'])})
        await session.commit()
    print(f'Checked {len(rows)}, unresolved {failures}')
    if failures:
        raise SystemExit(1)


if __name__ == '__main__':
    asyncio.run(main())
