"""One read-only capability per enrolled checkout. No history sweep or token reissue."""
import asyncio
import base64
import calendar
from collections import Counter
from datetime import datetime, UTC
import hmac
import logging
import re
import secrets
from zoneinfo import ZoneInfo

from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy import func, select
from sqlalchemy.orm import lazyload, selectinload

from app.core.config import settings
from app.core.job_metrics import job_iteration
from app.models.order import Order, OrderItem
from app.models.shipment import Shipment, ShipmentItem, TrackingEvent
from app.models.shop_notice import ShopLink


def derive(label):
    if len(settings.shop_notice_key) < 32:
        raise RuntimeError("SHOP_NOTICE_KEY is required")
    return hmac.digest(settings.shop_notice_key.encode(), label, "sha256")


def fernet():
    return Fernet(base64.urlsafe_b64encode(derive(b"shop-notices:v1:payload")))


def lookup(token):
    return hmac.digest(derive(b"shop-notices:v1:index"), token.encode(), "sha256")


def expiry(terminal):
    local = terminal.astimezone(ZoneInfo("Europe/Kyiv"))
    month = local.month % 12 + 1
    year = local.year + int(month == 1)
    day = min(local.day, calendar.monthrange(year, month)[1])
    return local.replace(year=year, month=month, day=day).astimezone(UTC)


async def status_url(session, order_id):
    link = await session.get(ShopLink, order_id)
    if not link or (link.expires_at and link.expires_at <= datetime.now(UTC)):
        return None
    try:
        token = fernet().decrypt(link.sealed).decode("ascii")
    except (InvalidToken, UnicodeDecodeError):
        return None
    if not hmac.compare_digest(lookup(token), link.digest):
        return None
    return "https://soulcuts.com.ua/shop/status#" + token


async def enrol(session, order, locale):
    if not settings.shop_notices_enabled or order.simulation or order.channel != "shop":
        return
    from app.services import attention, shop_delivery
    token = secrets.token_urlsafe(24)
    order.locale = "en" if locale == "en" else "uk"
    session.add(ShopLink(order_id=order.id, locale=order.locale, digest=lookup(token),
                         sealed=fernet().encrypt(token.encode())))
    await session.flush()
    await shop_delivery.queue_order(session, order, "created")
    await attention.notify(session, "order_created", order.id)


async def locked(session, order_id):
    await session.flush()
    link = await session.get(ShopLink, order_id, with_for_update=True, populate_existing=True)
    if link and (not link.expires_at or link.expires_at > datetime.now(UTC)):
        return link


async def record(session, order_id, kind, *, event_key="", shipment_id=None, ttn=None):
    link = await locked(session, order_id)
    if not link:
        return
    from app.services import attention, shop_delivery
    order = await session.scalar(select(Order).where(Order.id == order_id).options(
        lazyload("*"), selectinload(Order.items).lazyload("*")))
    if order.simulation or order.channel != "shop":
        return
    order.locale = link.locale
    if kind == "cancelled" and not link.expires_at:
        link.expires_at = expiry(datetime.now(UTC))
    # Public milestones come from the same verified fact, independent of delivery outcome.
    if kind == "paid":
        link.payment_confirmed = True
    elif kind == "receipt":
        link.receipt_available = True
    elif kind == "refunded":
        link.refund_confirmed = True
    if kind in {"paid", "cancelled"}:
        await attention.notify(session, "order_" + kind, order_id)
    await shop_delivery.queue_order(session, order, kind, event_key=event_key, shipment_id=shipment_id, ttn=ttn)


async def observed(session, shipment, at, previous):
    if (shipment.return_of_shipment_id or not shipment.active
            or shipment.simulation or shipment.carrier != "nova_poshta"
            or not re.fullmatch("[0-9]{14}", shipment.tracking_number or "")):
        return
    oid = shipment.order_id
    link = await locked(session, oid)
    if not link or link.expires_at:
        return
    status = shipment.tracking_status
    shipped = {"handed_over", "in_transit", "ready_for_pickup", "delivered", "refused"}
    if status in shipped and previous not in shipped:
        await record(session, oid, "dispatched", shipment_id=shipment.id, ttn=shipment.tracking_number)
    elif status == "ready_for_pickup" and previous != status:
        await record(session, oid, "pickup", shipment_id=shipment.id, ttn=shipment.tracking_number)
    if not at or status not in {"delivered", "refused"}:
        return
    # A cancelled label is not a cancelled order. Return waybills never count
    # towards outbound quantities or extend a customer's access.
    await session.flush()
    # An undated observation can retain an older nonterminal watermark.
    # Only use evidence explicitly dated in the terminal state.
    verified_at = select(func.min(TrackingEvent.event_at)).where(
        TrackingEvent.shipment_id == Shipment.id,
        TrackingEvent.normalized_status == Shipment.tracking_status).correlate(Shipment).scalar_subquery()
    rows = (await session.execute(select(Shipment.tracking_status, verified_at,
        ShipmentItem.order_item_id, ShipmentItem.quantity).outerjoin(
        ShipmentItem, ShipmentItem.shipment_id == Shipment.id).where(
        Shipment.order_id == oid, Shipment.active, ~Shipment.simulation,
        Shipment.carrier == "nova_poshta", Shipment.return_of_shipment_id.is_(None),
        Shipment.tracking_status.is_distinct_from("cancelled")))).all()
    expected = dict((await session.execute(select(OrderItem.id, OrderItem.quantity)
                                           .where(OrderItem.order_id == oid))).all())
    covered = Counter()
    for state, when, item, quantity in rows:
        if state not in {"delivered", "refused"} or not when or not item:
            return
        covered[item] += quantity
    if expected and covered == expected:
        link.expires_at = expiry(max(row[1] for row in rows))


async def cleanup(session):
    from app.services.shop_delivery import purge
    from sqlalchemy import text
    await session.execute(text("DELETE FROM admin_telegram WHERE expires_at<=now()"))
    due = await session.scalars(select(ShopLink).where(ShopLink.expires_at <= datetime.now(UTC))
                                .order_by(ShopLink.expires_at).limit(50).with_for_update(skip_locked=True))
    for link in due:
        await purge(session, link.order_id)
        await session.delete(link)
    await session.commit()


async def scheduler():
    from app.core.database import AsyncSessionLocal
    from app.services import attention, shop_delivery

    async def loop(stage, operation, interval):
        while True:
            try:
                with job_iteration("shop-notices-" + stage):
                    async with AsyncSessionLocal() as session:
                        await operation(session)
            except Exception:
                logging.getLogger(__name__).warning("shop_notice_iteration_failed stage=%s", stage)
            await asyncio.sleep(interval)

    async def drain(session, channel):
        for _ in range(10):
            if not await shop_delivery.tick(session, channel):
                break

    async with asyncio.TaskGroup() as group:
        group.create_task(loop("cleanup", cleanup, 60))
        group.create_task(loop("attention", attention.tick, 30))
        if settings.admin_telegram_orders_enabled:
            from app.services import admin_telegram
            group.create_task(loop("admin-telegram", admin_telegram.tick, 3))
        if settings.shop_notices_enabled:
            for channel in ("sms", "email"):
                group.create_task(loop(channel, lambda session, c=channel: drain(session, c), 10))
