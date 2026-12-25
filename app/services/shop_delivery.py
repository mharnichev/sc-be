"""Business transaction -> immutable encrypted intent -> shared SMSClub queue / SMTP."""
import asyncio
from datetime import UTC, datetime, timedelta
from email.message import EmailMessage
from hashlib import sha256
import json
import math
import re
import smtplib

from cryptography.fernet import InvalidToken
from fastapi import HTTPException
from pydantic import EmailStr, TypeAdapter, ValidationError
from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert

from app.core.config import settings
from app.models.shop_delivery import ShopDelivery, ShopTemplate
from app.services.sms_queue import SmsQueueService, SmsDispatchDecision, TERMINAL_STATES

NP = "https://novaposhta.ua/tracking/?cargo_number="
DEFAULTS = {
    "created": ("замовлення №{order_number} прийнято.", "order #{order_number} accepted."),
    "dispatched": ("№{order_number} відправлено. ТТН {ttn}. НП: {np_tracking_url}",
                   "#{order_number} shipped. TTN {ttn}. NP: {np_tracking_url}"),
    "paid": ("№{order_number} оплачено.", "payment confirmed for #{order_number}."),
    "receipt": ("чек №{order_number} доступний.", "receipt available for #{order_number}."),
    "pickup": ("№{order_number} готове до видачі.", "#{order_number} ready for pickup."),
    "cancelled": ("№{order_number} скасовано.", "#{order_number} cancelled."),
    "refunded": ("повернення коштів за №{order_number} підтверджено.", "refund confirmed for #{order_number}."),
    "feedback_received": ("звернення отримано.", "request received."),
    "feedback_answer": ("відповідь: {answer}", "reply: {answer}"),
}
LOCALES = ("uk", "en")


def default_body(kind, locale):
    en = locale == "en"
    text = "Soul Cuts: " + DEFAULTS[kind][int(en)]
    if not kind.startswith("feedback_"):
        text += (" Status: " if en else " Статус: ") + "{order_status_url}"
    return text


def required(kind):
    from app.services.messaging import MessagingService
    return sorted(MessagingService.template_variables(default_body(kind, "uk")))


def validate(kind, locale, body):
    if kind not in DEFAULTS or locale not in LOCALES:
        raise HTTPException(404, "Unknown scenario")
    remaining = body
    for key in required(kind):
        token = "{" + key + "}"
        if body.count(token) != 1:
            raise HTTPException(422, "Missing or repeated placeholder")
        remaining = remaining.replace(token, "")
    if not body.strip() or re.search(r"[{}]|https?://|www\.|[\x00-\x09\x0b-\x1f]", remaining, re.I):
        raise HTTPException(422, "Invalid template")


def preview(kind, locale, body, cost=None):
    validate(kind, locale, body)
    ttn = "0" * 14
    sample = body.format(order_number="123456", order_status_url="https://example.invalid/shop/status#" + "X"*32,
                         ttn=ttn, np_tracking_url=NP + ttn, answer="Test reply" if locale == "en" else "Відповідь")
    extension = "^{}\\[~]|€"
    basic = "@£$¥èéùìòÇ\nØø\rÅåΔ_ΦΓΛΩΠΨΣΘΞÆæßÉ !\"#¤%&'()*+,-./0123456789:;<=>?¡ABCDEFGHIJKLMNOPQRSTUVWXYZÄÖÑÜ§¿abcdefghijklmnopqrstuvwxyzäöñüà"
    gsm = all(char in basic + extension for char in sample)
    units = sum(1 + (char in extension) for char in sample) if gsm else len(sample.encode("utf-16-be")) // 2
    limit, multi = (160, 153) if gsm else (70, 67)
    segments = 1 if units <= limit else math.ceil(units / multi)
    return dict(sample=sample, encoding="GSM-7" if gsm else "UCS-2", units=units, segments=segments,
                cost_uah=None if cost is None else round(cost * segments, 2))


def channels(kind, address):
    if address:
        try:
            address = TypeAdapter(EmailStr).validate_python(address)
        except ValidationError:
            address = None
    if not address:
        return {"sms": None}
    return {"sms": None, "email": address} if kind in ("created", "dispatched") else {"email": address}


async def _insert(session, identity, order_id, kind, locale, channel, data):
    from app.services.shop_notice import fernet
    key = sha256(json.dumps([identity, kind, channel]).encode()).hexdigest()
    template = await session.get(ShopTemplate, (kind, locale)) if channel == "sms" else None
    body = template.body if template else default_body(kind, locale)
    data.update(body=body, key=key)
    await session.execute(insert(ShopDelivery).values(
        id=key, order_id=order_id, kind=kind, locale=locale, channel=channel,
        version=template.version if template else 0, attempts=0, state="pending", due=datetime.now(UTC),
        encrypted=fernet().encrypt(json.dumps(data).encode()).decode()
    ).on_conflict_do_nothing(index_elements=[ShopDelivery.id]))
    return key


async def queue_order(session, order, kind, *, shipment_id=None, ttn=None, event_key=""):
    if not settings.shop_notices_enabled or order.simulation or order.channel != "shop":
        return
    if kind == "dispatched" and (not shipment_id or not re.fullmatch("[0-9]{14}", ttn or "")):
        return
    locale = "en" if getattr(order, "locale", None) == "en" else "uk"
    for channel, address in channels(kind, order.customer_email).items():
        data = dict(target=address or order.customer_phone, ttn=ttn)
        if kind == "created" and channel == "email":
            from app.models.order import OrderItem
            rows = (await session.execute(select(OrderItem.product_name, OrderItem.quantity)
                                           .where(OrderItem.order_id == order.id))).all()
            data["summary"] = "\n".join(f"{name} × {qty}" for name, qty in rows) + f"\n{order.total_amount} UAH"
        await _insert(session, [order.id, shipment_id, event_key], order.id, kind, locale, channel, data)


async def queue_support(session, feedback_id, phone, text=None):
    if not settings.shop_notices_enabled:
        raise HTTPException(503, "SMS unavailable")
    if text is not None and not 1 <= len(text.strip()) <= 480:
        raise HTTPException(422, "Invalid reply length")
    kind = "feedback_received" if text is None else "feedback_answer"
    return await _insert(session, ["feedback", feedback_id], None, kind, "uk", "sms",
                         dict(target=phone, answer=text))


async def _render(session, row):
    from app.services.shop_notice import fernet, status_url
    data = json.loads(fernet().decrypt(row.encrypted.encode()))
    if data["key"] != row.id:
        raise ValueError("Invalid intent")
    link = await status_url(session, row.order_id) if row.order_id else ""
    if row.order_id and not link:
        return None
    body = data["body"].format(order_number=row.order_id, order_status_url=link, ttn=data.get("ttn"),
                               np_tracking_url=NP + (data.get("ttn") or ""), answer=data.get("answer"))
    if "summary" in data:
        body += "\n" + data["summary"]
    return data["target"], body


async def sms_payload(session, claimed):
    """Only populate the detached transport object. Never persist the rendered link."""
    from app.services.sms import DEFAULT_SMS_SENDER_NAME
    row = await session.get(ShopDelivery, claimed.context_json["shop_delivery_id"], with_for_update=True)
    if not row or row.job_id != claimed.id or row.state != "queued" or not row.encrypted:
        return SmsDispatchDecision("skip", "shop_revoked")
    if not settings.shop_notices_enabled or settings.sms_provider != "smsclub" or not settings.sms_club_token:
        return SmsDispatchDecision("defer", "shop_disabled")
    try:
        rendered = await _render(session, row)
    except (InvalidToken, ValueError, TypeError, KeyError):
        return SmsDispatchDecision("skip", "shop_invalid")
    if not rendered:
        return SmsDispatchDecision("skip", "shop_expired")
    phone, message = rendered
    if not phone or not re.fullmatch(r"\+?[0-9]{10,15}", phone):
        return SmsDispatchDecision("skip", "shop_phone")
    claimed.payload = {"phone": [phone.lstrip("+")], "message": message,
                       "src_addr": settings.sms_sender_name or DEFAULT_SMS_SENDER_NAME}
    return None


async def sms_outcome(session, job):
    if job.status in TERMINAL_STATES:
        await session.execute(update(ShopDelivery).where(
            ShopDelivery.id == job.context_json["shop_delivery_id"], ShopDelivery.job_id == job.id,
            ShopDelivery.state.in_(("queued", "accepted"))
        ).values(state=job.status, encrypted=None))


async def purge(session, order_id):
    await session.execute(update(ShopDelivery).where(
        ShopDelivery.order_id == order_id, ShopDelivery.state.in_(("pending", "queued"))
    ).values(state="expired", encrypted=None))
    await session.execute(update(ShopDelivery).where(
        ShopDelivery.order_id == order_id, ShopDelivery.encrypted.is_not(None)
    ).values(encrypted=None))


def _retry(row):
    row.state = "failed" if row.attempts >= 5 else "pending"
    row.due = datetime.now(UTC) + timedelta(minutes=2 ** row.attempts)


async def tick(session, channel=None):
    """One claim per iteration. Mark SMTP uncertainty before crossing the boundary."""
    if not settings.shop_notices_enabled:
        return
    query = select(ShopDelivery)
    if channel:
        query = query.where(ShopDelivery.channel == channel)
    row = await session.scalar(query.where(
        ShopDelivery.state == "pending", ShopDelivery.due <= datetime.now(UTC)
    ).order_by(ShopDelivery.due, ShopDelivery.created_at).limit(1).with_for_update(skip_locked=True))
    if not row:
        await session.commit()
        return
    row.attempts += 1
    if row.channel == "sms":
        if settings.sms_provider != "smsclub" or not settings.sms_club_token:
            _retry(row)
        else:
            job = await SmsQueueService().enqueue(
                "send", {"phone": ["redacted"], "message": "[redacted]"},
                context={"shop_delivery_id": row.id}, idempotency_key="shop:" + row.id,
                external_session=session)
            row.job_id, row.state = job.id, "queued"
        await session.commit()
        return True
    if not settings.email_notifications_enabled or not settings.smtp_from_email or not settings.smtp_host:
        _retry(row)
        await session.commit()
        return True
    try:
        rendered = await _render(session, row)
        if rendered is None:
            row.state, row.encrypted = "expired", None
            await session.commit()
            return
        target, body = rendered
        message = EmailMessage()
        message["Subject"] = "Soul Cuts — " + ("Order update" if row.locale == "en" else "Ваше замовлення")
        message["From"] = settings.smtp_from_email
        message["To"] = target
        message.set_content(body)
    except (ValueError, TypeError, KeyError, InvalidToken):
        row.state = "failed"
        await session.commit()
        return
    from app.services.email_notifications import email_notification_service
    row.state = "uncertain"
    identity = row.id
    await session.commit()
    try:
        await asyncio.to_thread(email_notification_service._send_message, message)
    except (smtplib.SMTPConnectError, smtplib.SMTPRecipientsRefused, smtplib.SMTPSenderRefused,
            smtplib.SMTPAuthenticationError, smtplib.SMTPDataError, ConnectionRefusedError):
        current = await session.get(ShopDelivery, identity, with_for_update=True, populate_existing=True)
        if current.state == "uncertain" and current.encrypted:
            _retry(current)
    except Exception:
        return
    else:
        await session.execute(update(ShopDelivery).where(
            ShopDelivery.id == identity, ShopDelivery.state == "uncertain"
        ).values(state="accepted", encrypted=None))
    await session.commit()
    return True
