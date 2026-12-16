"""Bounded, opt-in reconciliation of existing invoices. Never creates bank invoices.

The scheduler uses the original operator's current permissions. Provider requests
are GET-only; existing ledgers own locking, provenance and idempotency.
"""
from app.core.job_metrics import job_iteration, record_items
from app.core import error_reporting
from app.models.pos import POSCheckoutIntent
from app.schemas.pos import RevisionCommand
from app.services import monobank_provider
import asyncio
import logging
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import select, text
from sqlalchemy.orm import joinedload, raiseload, selectinload

from app.core.config import settings
from app.core.poll_lease import poll_lease
from app.models.order import Order
from app.models.shop_payments import ShopPaymentEvidence
from app.schemas.shop_mono_checkbox import RefreshReceiptCommand
from app.schemas.shop_payments import VerifyInvoiceCommand
from app.services import shop_payments as payments, shop_sales as sales, shop_mono_checkbox as direct, master_mono, sales_access
from app.services import master_mono_refunds, order_archive_payments, pos

logger = logging.getLogger(__name__)


async def _payment_order(session, order_id):
    # Only the evidence used by canonical_payment. The commands reload the
    # complete order, permissions and revision before acting on this snapshot.
    order = (await session.scalars(select(Order).where(Order.id == order_id).options(
        raiseload("*"),
        joinedload(Order.shop_payment_intent),
        joinedload(Order.shop_payment_confirmation),
        joinedload(Order.shop_payment_evidence).joinedload(ShopPaymentEvidence.correction),
        selectinload(Order.payments),
    ).execution_options(populate_existing=True))).one_or_none()
    if order is None:
        raise HTTPException(404, "Order not found")
    return order


# Only a scheduling hint. Restart, eviction or another owner writing the
# durable attempt timestamp restores normal polling. Never cache bank data.
_HINT_LIMIT = 1024
_SHOP_INTERVAL = timedelta(minutes=10)
_MISSING_INTERVAL = timedelta(minutes=5)
_MIN_INTENT_AGE = timedelta(days=7)


def _defer(hints, row, revision, attempted_at):
    if len(hints) >= _HINT_LIMIT:
        hints.pop(next(iter(hints)))
    hints[row["order_id"]] = (revision, attempted_at, row["kind"])


async def _missing_receipt(session, order_id, cutoff):
    # Both a newly settled old invoice and a check that is processing need
    # prompt follow-up. Only slow down repeated, explicitly empty replies.
    return await session.scalar(text("""
        SELECT EXISTS (SELECT 1 FROM master_mono_payments
                       WHERE order_id=:id AND created_at<=:cutoff)
          AND NOT EXISTS (SELECT 1 FROM master_mono_receipts WHERE order_id=:id)
          AND NOT EXISTS (SELECT 1 FROM master_mono_refunds WHERE order_id=:id)
          AND (SELECT count(*) FROM (
                 SELECT status, proof FROM master_mono_observations
                 WHERE order_id=:id ORDER BY id DESC LIMIT 2
               ) recent WHERE status='mono_checkbox_receipt_pending'
                 AND proof->'payment'->>'status'='success'
                 AND (proof->'fiscal'->'checks')::jsonb='[]'::jsonb) = 2
    """), {"id": order_id, "cutoff": cutoff})


async def poll_once(session_factory, *, expired: dict[int, tuple[int, datetime, str]] | None = None):
    """One bounded provider batch, serialized across processes with a session lease."""
    if not settings.mono_checkbox_auto_enabled:
        return {"checked": 0, "blocked": 0}
    provider = payments.gateway()
    shop_available = provider.available and provider.external_checkbox and (
        provider.test_only and settings.app_env in {"local", "test"}
        or not provider.test_only and settings.app_env in {"production", "staging"}
        and settings.shop_online_payment_enabled and settings.shop_online_payment_link_confirmed)
    master_provider = master_mono.gateway()
    master_available = settings.master_mono_enabled and master_provider.available and master_provider.external_checkbox
    if not shop_available and not master_available:
        return {"checked": 0, "blocked": 0}
    checked = blocked = 0
    if (shop_available and provider.test_only) or (master_available and master_provider.test_only):
        async with session_factory() as check:
            await sales.require_test_database(check, "mono_auto_test_unsafe")
    async with poll_lease(session_factory, 1396919372, 13) as lease:
        if lease is None:
            record_items("lease_busy", 1)
            return {"checked": 0, "blocked": 0}
        now = datetime.now(UTC)
        cutoff = now - timedelta(seconds=settings.mono_checkbox_poll_seconds)
        archive_cutoff = now - timedelta(seconds=max(settings.mono_checkbox_poll_seconds, 300))
        # Keep the original expired keyword for callers. Hints now cover both kinds.
        hints = expired if expired is not None else {}
        candidates = (await lease.execute(text("""
          WITH invoices AS (
            SELECT 'shop' AS kind,b.order_id,b.operator_id,b.created_at,o.revision,o.status::text='cancelled' AS archived
            FROM shop_payment_intents b JOIN orders o ON o.id=b.order_id
            WHERE :shop_available AND b.mode='prepayment' AND b.invoice_id IS NOT NULL
              AND b.profile->>'external_fiscalization_disabled'='false'
              AND (o.status::text NOT IN ('completed','cancelled') OR (o.status::text='cancelled'
                AND EXISTS (SELECT 1 FROM shop_operation_audits a WHERE a.order_id=o.id AND a.operation='owner_cancel_order')
                AND NOT EXISTS (SELECT 1 FROM order_payments p WHERE p.order_id=o.id)))
            UNION ALL
            SELECT 'master',q.order_id,q.operator_id,COALESCE(b.created_at,q.created_at),o.revision,o.status::text='cancelled'
            FROM master_mono_create_requests q JOIN orders o ON o.id=q.order_id
            LEFT JOIN master_mono_bindings b ON b.create_request_id=q.id
            WHERE :master_available AND NOT o.simulation
              AND (b.id IS NOT NULL AND o.status::text NOT IN ('completed','cancelled') OR (o.status::text='cancelled'
                AND EXISTS (SELECT 1 FROM shop_operation_audits a WHERE a.order_id=o.id AND a.operation='owner_cancel_order')
                AND NOT EXISTS (SELECT 1 FROM order_payments p WHERE p.order_id=o.id)
                AND NOT EXISTS (SELECT 1 FROM shop_operation_audits a WHERE a.order_id=o.id AND a.operation='owner_cancel_late_payment')
                AND (b.id IS NOT NULL OR EXISTS (SELECT 1 FROM master_mono_create_candidates c WHERE c.request_id=q.id)
                  OR EXISTS (SELECT 1 FROM shop_operation_audits a WHERE a.order_id=o.id AND a.operation='owner_cancel_pos_invoice'))))
            UNION ALL
            SELECT 'master_refund',r.order_id,r.operator_id,r.created_at,NULL,false
            FROM master_mono_refunds r JOIN orders o ON o.id=r.order_id
            WHERE :master_available AND NOT o.simulation
              AND (r.bank_proof IS NULL OR r.receipt_id IS NULL)
          ) SELECT i.kind,i.order_id,i.operator_id,i.created_at FROM invoices i
          LEFT JOIN unnest(CAST(:ids AS integer[]), CAST(:revisions AS integer[]),
                           CAST(:attempts AS timestamptz[]), CAST(:kinds AS text[]))
              h(order_id, revision, attempt, kind)
            ON h.order_id=i.order_id AND h.revision=i.revision AND h.kind=i.kind
          LEFT JOIN mono_checkbox_poll_state p ON p.kind=i.kind AND p.order_id=i.order_id
          LEFT JOIN master_mono_webhook_signals w ON i.kind IN ('master','master_refund') AND w.order_id=i.order_id
          LEFT JOIN shop_mono_webhook_signals sw ON i.kind='shop' AND sw.order_id=i.order_id
          WHERE p.last_attempt_at IS NULL OR COALESCE(w.received_at,sw.received_at) > p.last_attempt_at
            OR p.last_attempt_at<=CASE WHEN i.archived THEN CAST(:archive_cutoff AS timestamptz)
              WHEN h.attempt=p.last_attempt_at AND i.kind='master' THEN CAST(:missing_cutoff AS timestamptz)
              WHEN h.attempt=p.last_attempt_at THEN CAST(:shop_cutoff AS timestamptz)
              ELSE CAST(:cutoff AS timestamptz) END
          ORDER BY (COALESCE(w.received_at,sw.received_at) > COALESCE(p.last_attempt_at,i.created_at)) DESC NULLS LAST,
                   COALESCE(p.last_attempt_at,i.created_at),i.kind,i.order_id LIMIT :limit
        """), {"ids":list(hints), "revisions":[v[0] for v in hints.values()],
            "attempts":[v[1] for v in hints.values()], "kinds":[v[2] for v in hints.values()],
            "shop_cutoff":min(cutoff, now - _SHOP_INTERVAL),
            "missing_cutoff":min(cutoff, now - _MISSING_INTERVAL),
            "cutoff":cutoff, "archive_cutoff":archive_cutoff, "limit":settings.mono_checkbox_poll_batch_size,
            "shop_available":shop_available, "master_available":master_available})).mappings().all()
        await lease.commit()
        for row in candidates:
            if lease.bind.invalidated:
                raise RuntimeError("Provider poll lease lost")
            attempted_at = datetime.now(UTC)
            if row["kind"] in ("shop", "master"):
                hints.pop(row["order_id"], None)
            telemetry_token = error_reporting.poll_context.set(True)
            try:
                # The candidate read is committed. Reuse the pinned connection
                # sequentially, with a fresh identity map and transaction per order.
                async with session_factory(bind=lease.bind) as session:
                    actor = await sales_access.load_active_poller_operator(session, row["operator_id"])
                    if row['kind'] == 'master_refund':
                        await master_mono_refunds.reconcile(session, actor, row['order_id'])
                    elif row['kind'] == 'master':
                        order = (await session.execute(
                            select(Order.id, Order.status, Order.revision).where(Order.id == row['order_id'])
                        )).one_or_none()
                        if order is None:
                            raise HTTPException(404, "Order not found")
                        if order.status.value == "cancelled":
                            await master_mono.refresh_archived(session, actor, order.id)
                            checked += 1
                            continue
                        from app.schemas.master_mono import MasterMonoCommand
                        refreshed = await master_mono.refresh(session, actor, order.id,
                            MasterMonoCommand(expected_revision=order.revision), str(uuid4()))
                        if (expired is not None and refreshed.enabled and refreshed.paid
                                and refreshed.status == "mono_checkbox_receipt_pending"
                                and row["created_at"] <= now - _MIN_INTENT_AGE
                                and await _missing_receipt(session, order.id, now - _MIN_INTENT_AGE)):
                            _defer(hints, row, refreshed.revision, attempted_at)
                        if refreshed.status == "expired":
                            root = await session.scalar(select(POSCheckoutIntent).where(
                                POSCheckoutIntent.order_id == row["order_id"],
                                POSCheckoutIntent.created_at <= now - timedelta(seconds=monobank_provider.MASTER_INVOICE_VALIDITY),
                            ))
                            if root:
                                await pos.close_checkout(session, actor, root.id,
                                    RevisionCommand(expected_revision=refreshed.revision), str(uuid4()))
                    else:
                        order = await _payment_order(session, row['order_id'])
                        if order.status.value == "cancelled":
                            # Archived reconciliation also checks fiscal conflicts
                            # outside the narrow payment evidence snapshot.
                            order = await sales.load_order(session, order.id)
                            await order_archive_payments.refresh(session, actor, order)
                            checked += 1
                            continue
                        binding = order.shop_payment_intent
                        if not sales.canonical_payment(order):
                            from app.services.shop_payment_resolutions import effective_invoice
                            invoice, _ = await effective_invoice(session, binding)
                            result = await payments.command(session, actor, order.id, VerifyInvoiceCommand(
                                expected_revision=order.revision, expected_profile_id=binding.profile_id,
                                expected_profile_hash=binding.profile_hash, invoice_id=invoice), str(uuid4()), 'verify')
                            if not result.payment:
                                if (expired is not None and result.verification_status == "expired"
                                        and row["created_at"] <= now - _MIN_INTENT_AGE):
                                    _defer(hints, row, result.revision, attempted_at)
                                checked += 1
                                continue
                            order = await _payment_order(session, order.id)
                            binding = order.shop_payment_intent
                        receipt = await direct.refresh(session, actor, order.id, RefreshReceiptCommand(
                            expected_revision=order.revision, expected_profile_id=binding.profile_id,
                            expected_profile_hash=binding.profile_hash), str(uuid4()))
                        if (expired is not None and receipt.enabled and receipt.paid and receipt.accepted
                                and receipt.receipt and receipt.receipt.get("pdf_available")
                                and datetime.fromisoformat(receipt.receipt["imported_at"]) <= now - _MIN_INTENT_AGE):
                            _defer(hints, row, receipt.revision, attempted_at)
                    checked += 1
            except HTTPException:
                # Current permissions, profile pins and revisions fail closed.
                blocked += 1
            except Exception as error:
                if lease.bind.invalidated:
                    # Reconnecting would continue the batch without its lock.
                    raise
                if not getattr(error, "_technical_reported", False):
                    error_reporting.report("poll", "poll_failed", order_id=row["order_id"], repeated=True)
                # Do not log tokens, provider payloads or bank error bodies.
                blocked += 1
                logger.warning("mono_checkbox_poll_failed order_id=%s", row['order_id'])
            finally:
                error_reporting.poll_context.reset(telemetry_token)
                if not lease.bind.invalidated:
                    await lease.execute(text("""INSERT INTO mono_checkbox_poll_state(kind,order_id,last_attempt_at)
                        VALUES(:kind,:order_id,:now) ON CONFLICT(kind,order_id)
                        DO UPDATE SET last_attempt_at=EXCLUDED.last_attempt_at"""),
                        {"kind":row['kind'],"order_id":row['order_id'],"now":attempted_at})
                    await lease.commit()
    return {"checked": checked, "blocked": blocked}


async def run_mono_checkbox_scheduler():
    from app.core.database import AsyncSessionLocal
    deferred = {}
    while True:
        try:
            with job_iteration("mono-checkbox-payment-receipt-scheduler"):
                await poll_once(AsyncSessionLocal, expired=deferred)
        except asyncio.CancelledError:
            raise
        except Exception:
            error_reporting.report("poll", "poll_failed", repeated=True)
            logger.warning("mono_checkbox_poll_batch_failed")
        await asyncio.sleep(settings.mono_checkbox_poll_seconds)
