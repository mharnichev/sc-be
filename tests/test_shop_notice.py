from datetime import datetime, timedelta, UTC
from uuid import uuid4
from zoneinfo import ZoneInfo
import pytest
from sqlalchemy import select, func
from app.api.v1.routes import shop_notice
from app.core.config import settings
from app.models.attention import Attention
from app.models.order import Order, OrderItem
from app.models.product import Product
from app.models.shipment import Shipment, ShipmentItem
from app.models.shop_delivery import ShopDelivery
from app.models.shop_notice import ShopLink
from app.services.shop_notice import expiry, cleanup, status_url, record
from app.services.np_tracking import Observation, apply_observation
from tests.test_shop_checkout_http_integration import (database, anyio_backend, checkout_app, checkout_client,
    local_network_only, body, headers, seed)


def test_one_kyiv_calendar_month():
    zone = ZoneInfo("Europe/Kyiv")
    for start, expected in [((2024, 1, 31), (2024, 2, 29)), ((2025, 1, 31), (2025, 2, 28)),
                            ((2025, 12, 31), (2026, 1, 31)), ((2026, 3, 1), (2026, 4, 1))]:
        assert expiry(datetime(*start, 14, tzinfo=zone)) == datetime(*expected, 14, tzinfo=zone)


@pytest.mark.anyio
async def test_checkout_capability_and_split_shipment(database, checkout_client, checkout_app, monkeypatch, caplog):
    monkeypatch.setattr(settings, "shop_notice_key", "test-only-" * 5)
    monkeypatch.setattr(settings, "shop_notices_enabled", True)
    checkout_app.include_router(shop_notice.router)
    pid, customers = await seed(database)
    ids = []
    for auth in (None, customers[0][2]):
        data = body(pid, paymentMethod="cashOnDelivery", **({"email": "buyer@example.com"} if auth else {}))
        data["items"][0]["quantity"] = 2
        h = headers(auth)
        response = await checkout_client.post("/orders", json=data, headers=h)
        assert response.status_code == 201, response.text
        assert (await checkout_client.post("/orders", json=data, headers=h)).json() == response.json()
        ids.append(response.json()["id"])
    async with database() as session:
        oid = ids[0]
        assert await session.scalar(select(func.count()).select_from(ShopLink)) == 2
        assert await session.scalar(select(func.count()).select_from(Attention)) == 2
        assert await session.scalar(select(func.count()).select_from(ShopDelivery)) == 3
        url = await status_url(session, oid)
        token = url.split("#")[1]
        assert len(token) == 32 and url != await status_url(session, ids[1])
        async def read(value):
            return await checkout_client.post("/shop-status", json={"token": value})
        assert (await read(str(oid))).status_code == 404
        # A lost response must not change the basket or issue a fresh capability.
        first = await read(token)
        product = await session.get(Product, pid)
        product.name, product.price = "new-private-catalog-value", 999
        await session.commit()
        result = await read(token)
        assert first.json() == result.json()
        assert result.json()["order_number"] == str(oid)
        assert result.json()["items"] == [{"name": "Checkout product", "quantity": 2, "line_total_minor": 20000}]
        assert result.json()["total_minor"] == 20000 and result.json()["currency"] == "UAH"
        assert result.headers["referrer-policy"] == "no-referrer"
        assert (await checkout_client.post("/shop-status", json={"token": token, "order_id": ids[1]})).json() == result.json()
        assert result.status_code == 200 and "no-store" in result.headers["cache-control"]
        assert set(result.json()) == {"status", "parcels", "expires_at", "order_number", "items",
                                      "total_minor", "currency", "shipments",
                                      "payment_confirmed", "receipt_available", "refund_confirmed"}
        assert not result.json()["payment_confirmed"] and not result.json()["receipt_available"]
        item = await session.scalar(select(OrderItem.id).where(OrderItem.order_id == oid))
        now = datetime.now(UTC)
        parcels = []
        for i in range(2):
            parcel = Shipment(order_id=oid, simulation=False, carrier="nova_poshta", source="attach",
                operation_uuid=str(uuid4()), tracking_number=str(20000000000000+i),
                provider_reference=str(20000000000000+i), status="requires_review", raw_status="",
                address_snapshot={}, packaging={}, created_at=now)
            session.add(parcel)
            await session.flush()
            session.add(ShipmentItem(shipment_id=parcel.id, order_item_id=item, quantity=1))
            parcels.append(parcel)
        async def observe(parcel, code, offset):
            at = now + timedelta(minutes=offset)
            await apply_observation(session, parcel, Observation(parcel.tracking_number, code, at), at)
            await session.commit()
        for parcel in parcels:
            await observe(parcel, "1", 0)
        assert await session.scalar(select(func.count()).select_from(ShopDelivery)) == 3
        assert (await read(token)).json()["shipments"] == [
            {"status": "preparing", "ttn": None, "np_tracking_url": None}] * 2
        for parcel in parcels:
            await observe(parcel, "4", 1)
            await observe(parcel, "4", 1)
        assert await session.scalar(select(func.count()).select_from(ShopDelivery)) == 5
        tracked = (await read(token)).json()
        assert tracked["shipments"] == [
            {"status": "in_transit", "ttn": p.tracking_number,
             "np_tracking_url": "https://novaposhta.ua/tracking/?cargo_number=" + p.tracking_number}
            for p in parcels]
        assert not (await read((await status_url(session, ids[1])).split("#")[1])).json()["shipments"]
        for value in [token, parcels[0].tracking_number, customers[0][1], "buyer@example.com", "Checkout product"]:
            assert value not in caplog.text
        parcels[0].tracking_number = "30000000000001"
        await session.commit()
        changed = (await read(token)).json()["shipments"]
        assert changed[0]["ttn"] is None and changed[0]["np_tracking_url"] is None
        assert changed[1] == tracked["shipments"][1]
        parcels[0].tracking_number = parcels[0].provider_reference
        await session.commit()
        await observe(parcels[0], "9", 2)
        assert (await read(token)).json()["expires_at"] is None
        await observe(parcels[1], "103", 3)
        link = await session.get(ShopLink, oid)
        assert link.expires_at == expiry(now + timedelta(minutes=3))
        await observe(parcels[1], "102", 4)
        assert link.expires_at == expiry(now + timedelta(minutes=3))
        await record(session, ids[1], "paid")
        await record(session, ids[1], "paid")
        auth_token = (await status_url(session, ids[1])).split("#")[1]
        await session.commit()
        assert (await read(auth_token)).json()["payment_confirmed"]
        assert not (await read(auth_token)).json()["receipt_available"]
        assert not (await read(token)).json()["payment_confirmed"]
        assert await session.scalar(select(func.count()).select_from(ShopDelivery)) == 6
        await record(session, ids[1], "receipt")
        await record(session, ids[1], "refunded", event_key="synthetic")
        await session.commit()
        assert (await read(auth_token)).json()["receipt_available"]
        assert (await read(auth_token)).json()["refund_confirmed"]
        link.expires_at = now - timedelta(minutes=1)
        await session.commit()
        assert (await read(token)).json() == (await read("A" * 32)).json() == {"detail": "Not found"}
        assert (await read(token)).status_code == 404
        await cleanup(session)
        await cleanup(session)
        await record(session, oid, "paid")
        assert await status_url(session, oid) is None
        assert await session.scalar(select(Order.id).where(Order.id == oid)) == oid
        assert not await session.scalar(select(ShopDelivery.id).where(
            ShopDelivery.order_id == oid, ShopDelivery.encrypted.is_not(None)))


@pytest.mark.anyio
async def test_verified_phone_feedback_uses_real_principal(database, checkout_app, checkout_client, monkeypatch):
    from unittest.mock import AsyncMock
    from app.api.v1.routes import feedback
    from app.models.customer import Customer
    from app.models.attention import Feedback
    monkeypatch.setattr(feedback, "admit_shop_subject", AsyncMock())
    monkeypatch.setattr(feedback.feedback_rate_limiter, "check", lambda *a, **kw: None)
    monkeypatch.setattr(settings, "shop_notice_key", "private-test-" * 4)
    monkeypatch.setattr(settings, "shop_notices_enabled", True)
    checkout_app.include_router(feedback.public_router, prefix="/feedback")
    _, customers = await seed(database)
    cid, phone, token = customers[0]
    data = dict(name="Synthetic", phone=phone, text="Please help with order.")
    path = "/feedback/email"
    h = headers(token)
    assert (await checkout_client.post(path, json=data)).status_code == 403
    assert (await checkout_client.post(path, json=data, headers=h)).status_code == 403
    async with database() as session:
        customer = await session.get(Customer, cid)
        customer.phone_verified_at = datetime.now(UTC)
        await session.commit()
    assert (await checkout_client.post(path, json=dict(data, phone=customers[1][1]), headers=h)).status_code == 403
    for _ in range(2):
        assert (await checkout_client.post(path, json=data, headers=h)).status_code == 202
    async with database() as session:
        assert await session.scalar(select(func.count()).select_from(Feedback)) == 1
        row = (await session.scalars(select(ShopDelivery))).one()
        assert row.kind == "feedback_received" and row.channel == "sms" and phone not in row.encrypted


def test_capability_not_logged_or_traced():
    import logging
    from app.core import sentry
    from app.core.logging import RegistrationAccessFilter, MonobankQueryFilter

    path = "/api/v1/public/shop-status"
    secret = "sensitive-synthetic-test"
    url = path + "?token=" + secret
    access = logging.LogRecord("uvicorn.access", logging.INFO, "", 1, "%s %s %s %s %s",
                               ("ip", "POST", url, "1.1", 200), None)
    http = logging.LogRecord("httpx", logging.INFO, "", 1, 'HTTP Request: %s %s "%s %d %s"',
                             ("POST", "https://example.invalid" + url, "HTTP/1.1", 200, "OK"), None)
    assert not RegistrationAccessFilter().filter(access)
    assert not MonobankQueryFilter().filter(http)
    event = {"transaction": path, "request": {"data": {"token": secret}},
             "extra": {"items": [{"name": secret}], "ttn": secret}}
    assert sentry.before_send(event, {}) is None
    assert sentry.before_send_transaction(event, {}) is None
    assert sentry.before_breadcrumb({"data": {"url": "/shop/status#" + secret}}, {}) is None
    assert sentry.traces_sampler({"asgi_scope": {"path": path, "method": "POST"}}) == 0


def test_shop_notice_writers_default_off(monkeypatch):
    from app import main
    from app.core.config import Settings

    for flag in ("SHOP_NOTICE_SCHEDULER_ENABLED", "SHOP_NOTICES_ENABLED", "ADMIN_TELEGRAM_ORDERS_ENABLED"):
        monkeypatch.delenv(flag, raising=False)
    config = Settings(_env_file=None)
    assert config.shop_notice_scheduler_enabled is False
    assert config.shop_notices_enabled is False
    assert config.admin_telegram_orders_enabled is False
    monkeypatch.setattr(main, "settings", config)
    assert "shop-notices" not in dict(main.configured_schedulers())
