"""Transactional attention events and feedback delivery. No historical backfill."""
import asyncio
from datetime import UTC, datetime, timedelta, time
from email.message import EmailMessage
from smtplib import SMTPRecipientsRefused, SMTPDataError, SMTPConnectError
from typing import Literal, get_args
from zoneinfo import ZoneInfo

from sqlalchemy import select, text, update
from sqlalchemy.dialects.postgresql import insert

from app.core.config import settings
from app.models.attention import Attention, Feedback, FeedbackMail
from app.models.local_editorial import LocalEditorialLocation
from app.models.order import Order, OrderStatus
from app.services.email_notifications import FeedbackEmail, email_notification_service
from app.services.shop_operations_watch import ISSUES, watch_parameters

Kind = Literal['order_created', 'order_paid', 'order_cancelled', 'feedback', 'master_verified', 'overdue',
               'payment_without_sale', 'refund_stale', 'payment_resolution_pending', 'financial_exception',
               'fiscal_unknown', 'fiscal_stale', 'payment_stale', 'tracking_stale', 'np_return_pending', 'delivery_attention']
KYIV = ZoneInfo('Europe/Kyiv')


async def notify(session, kind: Kind, entity_id: int):
    if kind not in get_args(Kind):
        raise ValueError('invalid attention kind')
    priority = ('normal' if kind in ('order_cancelled', 'master_verified') else
                'high' if kind in ('order_created', 'order_paid', 'feedback') else 'critical')
    event_id = await session.scalar(insert(Attention).values(kind=kind, entity_id=entity_id, priority=priority)
        .on_conflict_do_nothing(index_elements=['kind', 'entity_id']).returning(Attention.id))
    if event_id and kind == 'order_created' and settings.admin_telegram_orders_enabled:
        from app.services.admin_telegram import enqueue
        await enqueue(session, event_id, entity_id)


async def queue_contact(session, feedback, reply=False):
    if feedback.email:
        session.add(FeedbackMail(feedback_id=feedback.id, purpose='reply' if reply else 'ack'))
    else:
        from app.services.shop_delivery import queue_support
        await queue_support(session, feedback.id, feedback.phone, feedback.reply if reply else None)


def overdue(start, now, hours):
    """Accumulate only opening intervals. Never emit outside an open interval."""
    local = now.astimezone(KYIV)
    start = start.astimezone(UTC)
    remaining = timedelta(hours=2)
    # Weekly schedules repeat. Cap lookback even on malformed input.
    for offset in range(850):
        day = local.date() - timedelta(days=offset)
        end = now.astimezone(UTC)
        windows = sorted(((time.fromisoformat(h['opens']), time.fromisoformat(h['closes']))
                          for h in hours if day.isoweekday() in h['day_of_week']), reverse=True)
        if offset == 0 and not any(a <= local.time() < b for a, b in windows):
            return False
        for opening, closing in windows:
            a = datetime.combine(day, opening, KYIV).astimezone(UTC)
            b = datetime.combine(day, closing, KYIV).astimezone(UTC)
            remaining -= max(timedelta(), min(end, b) - max(a, start))
            end = min(end, a)
        if remaining <= timedelta():
            return True
        if day <= start.astimezone(KYIV).date():
            return False
    return False


async def monitor(session, now):
    if not await session.scalar(select(Attention.id).where(Attention.kind == 'order_created').limit(1)):
        await session.commit()
        return
    hours = await session.scalar(select(LocalEditorialLocation.opening_hours).where(LocalEditorialLocation.slug == 'odesa'))
    if hours:
        rows = await session.scalars(select(Attention).join(Order, Order.id == Attention.entity_id).where(
            Attention.kind == 'order_created', Order.status.in_([OrderStatus.pending, OrderStatus.paid]),
            ~Order.simulation,
            Attention.state == 'new', ~Attention.escalated, Attention.created_at <= now - timedelta(hours=2))
            .order_by(Attention.id).limit(50).with_for_update(of=Attention, skip_locked=True))
        for row in rows:
            if overdue(row.created_at, now, hours):
                await notify(session, 'overdue', row.entity_id)
                row.escalated = True
    # An uncertain send needs operator reconciliation, never automatic replay.
    from app.models.shop_delivery import ShopDelivery
    unresolved = select(Attention.id).where(Attention.kind == "delivery_attention",
        Attention.entity_id == ShopDelivery.order_id).exists()
    failed = await session.scalars(select(ShopDelivery.order_id).where(
        ShopDelivery.state.in_(("failed", "uncertain", "skipped")), ShopDelivery.order_id.is_not(None),
        ShopDelivery.due < now - timedelta(minutes=10), ~unresolved
    ).distinct().limit(50))
    for order_id in failed:
        await notify(session, "delivery_attention", order_id)
    # Reuse the operational projection, restricted to post-launch orders.
    rows = await session.execute(text(ISSUES + """
        SELECT DISTINCT i.reason,i.order_id FROM issues i
        JOIN admin_attention a ON a.entity_id=i.order_id AND a.kind='order_created'
        WHERE i.authority <> 'test' AND i.reason IN ('payment_without_sale','refund_stale',
          'payment_resolution_pending','financial_exception','fiscal_stale','fiscal_unknown','payment_stale',
          'tracking_stale','np_return_pending')
        AND NOT EXISTS (SELECT 1 FROM admin_attention e WHERE e.entity_id=i.order_id AND e.kind=i.reason)
        ORDER BY i.order_id,i.reason LIMIT :limit"""), watch_parameters(50, 60))
    for kind, entity in rows:
        await notify(session, kind, entity)
    await session.commit()


async def send_mail(item, purpose):
    service = email_notification_service
    if purpose == 'inbox' and item.email:
        await service.send_feedback(FeedbackEmail(item.name, item.email, item.topic, item.text, item.order_id))
        return
    message = EmailMessage()
    message['From'] = settings.smtp_from_email
    message['To'] = settings.feedback_recipient_email if purpose == 'inbox' else item.email
    message['Subject'] = 'Soul Cuts — звернення'
    message.set_content({'inbox': 'Нове звернення в Backoffice.', 'reply': item.reply,
                         'ack': 'Ваше звернення отримано. Дякуємо!'}[purpose])
    await asyncio.to_thread(service._send_message, message)


async def dispatch_one(session, now):
    mail = await session.scalar(select(FeedbackMail).where(FeedbackMail.status == 'queued',
        FeedbackMail.due <= now).order_by(FeedbackMail.due, FeedbackMail.id).limit(1)
        .with_for_update(skip_locked=True))
    if mail is None:
        await session.commit()
        return False
    item = await session.get(Feedback, mail.feedback_id)
    mail.attempts += 1
    mail.status = 'sending'
    mail.due = now + timedelta(minutes=10)
    await session.commit()
    result = 'sent'
    if not (settings.email_notifications_enabled and settings.smtp_from_email and settings.smtp_host
            and (mail.purpose != 'inbox' or settings.feedback_recipient_email)):
        result = 'queued'
    else:
        try:
            await send_mail(item, mail.purpose)
        except (ConnectionRefusedError, SMTPConnectError):
            result = 'queued'
        except SMTPDataError as exc:
            result = 'queued' if 400 <= exc.smtp_code < 500 else 'failed'
        except SMTPRecipientsRefused:
            result = 'failed'
        except Exception:
            # Disconnect after DATA can mean accepted. Never replay automatically.
            result = 'uncertain'
    if result == 'queued' and mail.attempts >= 4:
        result = 'failed'
    mail.status = result
    mail.due = now + timedelta(minutes=2 ** mail.attempts)
    await session.commit()
    return True


_next_watch = None


async def tick(session):
    global _next_watch
    now = datetime.now(UTC)
    await session.execute(update(FeedbackMail).where(FeedbackMail.status == 'sending',
        FeedbackMail.due < now).values(status='uncertain'))
    await session.commit()
    for _ in range(5):
        if not await dispatch_one(session, datetime.now(UTC)):
            break
    if _next_watch is None or now >= _next_watch:
        _next_watch = now + timedelta(minutes=10)
        await monitor(session, now)
