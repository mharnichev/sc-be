"""Disposable migrated PostgreSQL and in-process HTTP only."""
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import httpx
import pytest
from fastapi import Request, Response
from sqlalchemy import select, text

from app.api.v1.routes import master_registration, shop_notice, shop_online_payment
from app.core.config import settings
from app.core.database import get_db_session
from app.core.security import create_access_token
from app.models.admin_user import AdminUser
from app.models.booking import Master
from app.models.customer import Customer
from app.models.master_registration import MasterRegistration
from app.models.order import Order, OrderIntent
from app.models.shop_delivery import ShopDelivery
from app.models.shop_notice import ShopLink
from app.services import mono_checkbox_poll, shop_delivery
from app.services.account_sessions import CUSTOMER_COOKIE, start_browser_session
from app.services.sms_queue import SmsQueueService
from tests.test_shop_checkout_http_integration import (checkout_app, local_network_only, seed, headers, body)
from tests.test_shop_fiscal_integration import database, template_database, checkout_dependencies, anyio_backend
from tests.test_shop_online_payment_integration import online

pytestmark = pytest.mark.anyio
BOOT = "/shop-status/bootstrap"
OFF = {"status_url": None, "sms_eligible": False, "sms_state": "unavailable"}
ORIGIN = "https://checkout.test"


@pytest.fixture
async def client(checkout_app, local_network_only, monkeypatch):
    # Each ASGI test has the same loopback peer. Keep the production window
    # and thresholds, but do not consume another test's request budget.
    monkeypatch.setattr(shop_notice, "limiter", shop_notice.SlidingWindowRateLimiter())
    for key, value in dict(shop_notices_enabled=True, shop_notice_key="test-only-" * 5,
                           sms_provider="smsclub", sms_club_token="isolated", cors_origins=[ORIGIN]).items():
        monkeypatch.setattr(settings, key, value)
    checkout_app.include_router(shop_notice.router)
    checkout_app.include_router(shop_online_payment.public_router)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=checkout_app), base_url=ORIGIN) as c:
        yield c


async def login(database, client, cid):
    request = Request(dict(type="http", method="POST", scheme="https", path="/", query_string=b"",
        server=("checkout.test", 443), headers=[(b"origin", ORIGIN.encode()), (b"host", b"checkout.test")]))
    response = Response()
    async with database() as session:
        await start_browser_session(session, request, response, cookie=CUSTOMER_COOKIE,
                                    user=await session.get(Customer, cid))
    client.cookies.extract_cookies(httpx.Response(200, headers=response.raw_headers, request=httpx.Request("POST", ORIGIN)))
    assert client.cookies.get(CUSTOMER_COOKIE)
    return {"Origin": ORIGIN, "X-Expected-Principal": f"customer:{cid}"}


@pytest.mark.parametrize("authenticated", [False, True])
async def test_lost_checkout_response_same_sms_and_link(client, database, authenticated, monkeypatch, caplog):
    pid, users = await seed(database)
    auth = (await login(database, client, users[0][0])) if authenticated else {}
    h = {**headers(), **auth}
    data = body(pid, paymentMethod="cashOnDelivery")
    first = await client.post("/orders", json=data, headers=h)
    assert first.status_code == 201, first.text
    replay = await client.post("/orders", json=data, headers=h)
    assert first.json() == replay.json()
    oid = first.json()["id"]
    proof = {"order_id": oid}
    if not authenticated:
        proof["guest_tracking_token"] = first.json()["guest_tracking_url"].split("/")[-1]
        for bad in ("", first.json()["guest_payment_token"]):
            assert (await client.post(BOOT, json=dict(proof, guest_tracking_token=bad), headers=h)).status_code == 404
        assert (await client.post(BOOT, json=proof, headers=headers(users[1][2], key=h["Idempotency-Key"]))).status_code == 404
    else:
        assert (await client.post(BOOT, json=proof, headers={**h, "X-Expected-Principal":"customer:9999"})).status_code == 409
    for wrong in ({**h, **headers()}, auth):
        assert (await client.post(BOOT, json=proof, headers=wrong)).status_code == 404
    assert (await client.post(BOOT, json=dict(proof, order_id=oid+1), headers=h)).status_code == 404

    async def read():
        response = await client.post(BOOT, json=proof, headers=h)
        assert response.status_code == 200 and "no-store" in response.headers["cache-control"]
        return response.json()

    result = await read()
    assert result == await read() and result["sms_eligible"] and result["sms_state"] == "pending"
    url = result["status_url"]
    assert url not in first.text and url.startswith("https://soulcuts.com.ua/shop/status#")
    async with database() as session:
        assert url not in str(await session.scalar(select(OrderIntent.response_json)))
        assert len((await session.scalars(select(ShopDelivery))).all()) == 1
        await shop_delivery.tick(session, "sms")
    assert (await read())["sms_state"] == "queued"
    sent = []

    async def send(job):
        sent.append(job.payload["message"])
        return {"success_request": {"info": {"synthetic": "redacted"}}}

    queue = SmsQueueService(session_factory=database, transport=send)
    assert await queue.process_one()
    assert not await queue.process_one()
    assert len(sent) == 1 and url in sent[0]
    assert (await read())["sms_state"] == "accepted"
    assert url not in caplog.text
    if authenticated:
        history = await client.get("/orders/me", headers=auth)
        assert history.status_code == 200 and url not in history.text
        client.cookies.clear()
        other = await login(database, client, users[1][0])
        assert (await client.post(BOOT, json=proof, headers={**h, **other})).status_code == 404
    else:
        async with database() as session:
            order = await session.get(Order, oid)
            order.guest_tracking_revoked_at = datetime.now(UTC)
            await session.commit()
        assert (await client.post(BOOT, json=proof, headers=h)).status_code == 404


async def test_off_then_enable_does_not_enrol_history(client, database, monkeypatch):
    monkeypatch.setattr(settings, "shop_notices_enabled", False)
    pid, _ = await seed(database)
    h = headers()
    data = body(pid, paymentMethod="cashOnDelivery")
    checkout = (await client.post("/orders", json=data, headers=h)).json()
    proof = dict(order_id=checkout["id"], guest_tracking_token=checkout["guest_tracking_url"].split("/")[-1])
    for enabled in (False, True):
        monkeypatch.setattr(settings, "shop_notices_enabled", enabled)
        assert (await client.post("/orders", json=data, headers=h)).json() == checkout
        assert (await client.post(BOOT, json=proof, headers=h)).json() == OFF
    async with database() as session:
        assert await session.scalar(select(ShopLink.order_id)) is None
        assert await session.scalar(select(ShopDelivery.id)) is None


@pytest.mark.parametrize("authenticated", [False, True])
async def test_online_through_checkout_and_poll(online, client, database, checkout_dependencies, authenticated, monkeypatch):
    monkeypatch.setattr(settings, "shop_checkout_enabled", True)
    pid, users = await seed(database)
    auth = await login(database, client, users[0][0]) if authenticated else {}
    h = {**headers(), **auth}
    data = body(pid, paymentMethod="onlineCard", shippingMethod="pickup")
    response = await client.post("/orders", json=data, headers=h)
    assert response.status_code == 201, response.text
    order = response.json()
    oid = order["id"]
    proof = {"order_id": oid}
    payment_headers = {**headers(), **auth}
    if not authenticated:
        proof["guest_tracking_token"] = order["guest_tracking_url"].split("/")[-1]
        payment_headers["X-Order-Payment-Token"] = order["guest_payment_token"]
    link = (await client.post(BOOT, headers=h, json=proof)).json()["status_url"]

    async def status():
        return (await client.post("/shop-status", json={"token":link.split("#")[1]})).json()

    for _ in range(2):
        start = await client.post(f"/orders/{oid}/online-payment", headers=payment_headers, json={})
        assert start.status_code == 200, start.text
    assert online["posts"] == 1
    assert not (await status())["payment_confirmed"]
    online["status"] = "success"
    assert await mono_checkbox_poll.poll_once(database) == {"checked": 1, "blocked": 0}
    state = await status()
    # Mock transport has test authority. Only the payment view admits these facts.
    assert not state["payment_confirmed"] and not state["receipt_available"]
    async def payment():
        result = await client.get(f"/orders/{oid}/online-payment", headers=payment_headers)
        assert result.status_code == 200
        return result.json()
    assert (await payment())["status"] == "paid_receipt_pending"
    async with database() as session:
        await session.execute(text("UPDATE mono_checkbox_poll_state SET last_attempt_at=now()-interval '2 hours'"))
        await session.commit()
    online["checks"] = [dict(id=str(uuid4()), status="done", type="sale", fiscalizationSource="checkbox",
                             taxUrl="https://cabinet.tax.gov.ua/cashregs/check?id=synthetic")]
    assert await mono_checkbox_poll.poll_once(database) == {"checked": 1, "blocked": 0}
    assert (await payment())["status"] == "accepted"
    assert not (await status())["receipt_available"]
    async with database() as session:
        assert sorted(await session.scalars(select(ShopDelivery.kind))) == ["created"]


async def test_registration_detail_after_master_removal(client, checkout_app, database):
    checkout_app.include_router(master_registration.backoffice_router, prefix="/backoffice")
    path = "/backoffice/master-registrations"
    admin = {"Authorization": "Bearer " + create_access_token("1")}
    now = datetime.now(UTC)
    async with database() as session:
        row = MasterRegistration(token_digest=uuid4().hex, email="application@example.com",
            expires_at=now+timedelta(days=1), submitted_at=now, verified_at=now,
            profile=dict(first_name="Test", last_name="User", first_name_en="Test",
                         last_name_en="User", phone="+380501112233", description="Synthetic",
                         start_date="2026-01-01"))
        user = AdminUser(email="synthetic@example.test", hashed_password="not-used")
        session.add_all([row, user])
        await session.flush()
        session.add(Master(full_name="Synthetic", admin_user_id=user.id))
        master = {"Authorization": "Bearer " + create_access_token(str(user.id))}
        rid = row.id
        await session.commit()
    detail = f"{path}/{rid}"
    assert (await client.get(detail)).status_code in (401, 403)
    for url in (path, detail):
        assert (await client.get(url, headers=master)).status_code == 403
    first = (await client.get(detail, headers=admin)).json()
    assert first["id"] == rid and not first["approved"]
    assert (await client.get(path, headers=admin)).json() == [first]
    async with database() as session:
        (await session.get(MasterRegistration, rid)).approved_at = now
        await session.commit()
    assert (await client.get(path, headers=admin)).json() == []
    result = (await client.get(detail, headers=admin)).json()
    assert result["approved"] and result["master_id"] is None
    assert (await client.delete(detail, headers=admin)).status_code == 409
    assert (await client.get(f"{path}/{rid+1}", headers=admin)).status_code == 404


async def test_cod_carrier_batch_retry_split_and_expiry(client, database, monkeypatch):
    import json
    from zoneinfo import ZoneInfo
    from sqlalchemy import update
    from app.services import np_tracking
    from app.services.shop_notice import cleanup, expiry
    from app.models.order import OrderItem
    from app.models.shipment import Shipment, ShipmentItem, TrackingPollState

    pid, _ = await seed(database)
    h = headers()
    payload = body(pid, paymentMethod="cashOnDelivery", items=[{"productId": pid, "quantity": 2}])
    order = (await client.post("/orders", json=payload, headers=h)).json()
    oid = order["id"]
    proof = dict(order_id=oid, guest_tracking_token=order["guest_tracking_url"].split("/")[-1])
    link = (await client.post(BOOT, json=proof, headers=h)).json()["status_url"]
    token = {"token": link.split("#")[1]}
    numbers = ["20000000000001", "20000000000002"]
    now = datetime.now(UTC).replace(microsecond=0) - timedelta(minutes=10)
    async with database() as session:
        item = await session.scalar(select(OrderItem.id).where(OrderItem.order_id == oid))
        for number in numbers:
            parcel = Shipment(order_id=oid, simulation=False, carrier="nova_poshta", source="attach",
                operation_uuid=str(uuid4()), tracking_number=number, provider_reference=number,
                status="requires_review", raw_status="", address_snapshot={}, packaging={}, created_at=now)
            session.add(parcel)
            await session.flush()
            session.add(ShipmentItem(shipment_id=parcel.id, order_item_id=item, quantity=1))
        await session.commit()

    original = httpx.AsyncClient
    monkeypatch.setattr(settings, "np_tracking_enabled", True)
    monkeypatch.setattr(settings, "nova_poshta_api_key", "synthetic")
    calls = []
    def respond(request):
        data = json.loads(request.content)
        assert data["modelName"] == "TrackingDocumentGeneral"
        assert data["calledMethod"] == "getStatusDocuments"
        assert data["methodProperties"]["Documents"] == [{"DocumentNumber": n} for n in numbers]
        calls.append(codes)
        if not codes:
            return httpx.Response(429)
        stamp = at.astimezone(ZoneInfo("Europe/Kyiv")).strftime("%Y-%m-%d %H:%M:%S")
        return httpx.Response(200, json={"success": True, "data": [
            dict(Number=n, StatusCode=c, DateScan=stamp) for n, c in zip(numbers, codes)]})

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: original(transport=httpx.MockTransport(respond), **kw))
    for i, codes in enumerate([None, ("1","1"), ("4","4"), ("4","4"), ("9","4"), ("9","103")]):
        at = now + timedelta(minutes=i)
        async with database() as session:
            await session.execute(update(Shipment).values(next_poll_at=None))
            await session.execute(update(TrackingPollState).values(next_request_at=None))
            await session.commit()
        assert await np_tracking.poll_once(database) == 2
        assert await np_tracking.poll_once(database) == 0
        assert len(calls) == i+1
        result = (await client.post("/shop-status", json=token)).json()
        assert not result["payment_confirmed"]
        assert bool(result["expires_at"]) == (i == 5)
        if i == 1:
            assert all(not p["ttn"] for p in result["shipments"])
        if i == 2:
            assert [p["ttn"] for p in result["shipments"]] == numbers
        async with database() as session:
            assert len((await session.scalars(select(ShopDelivery.id))).all()) == (1 if i < 2 else 3)
    async with database() as session:
        row = await session.get(ShopLink, oid)
        assert row.expires_at == expiry(at)
        row.expires_at = now
        await session.commit()
    for _ in range(2):
        assert (await client.post(BOOT, json=proof, headers=h)).json() == OFF
        assert (await client.post("/shop-status", json=token)).status_code == 404
        async with database() as session:
            await cleanup(session)
            await session.commit()
            assert await session.get(ShopLink, oid) is None
            assert await session.get(Order, oid)


async def test_sms_state_evidence_and_invalid_link(client, database):
    from app.models.sms_queue import SmsQueueJob
    from app.services.shop_notice import fernet, status_url

    pid, _ = await seed(database)
    h = headers()
    order = (await client.post("/orders", json=body(pid, paymentMethod="cashOnDelivery"), headers=h)).json()
    oid = order["id"]
    proof = dict(order_id=oid, guest_tracking_token=order["guest_tracking_url"].split("/")[-1])
    async with database() as session:
        await shop_delivery.tick(session, "sms")
        delivery = await session.scalar(select(ShopDelivery))
        job = await session.get(SmsQueueJob, delivery.job_id)
        for raw, expected in [("delivered","delivered"), ("failed","failed"), ("uncertain","uncertain"),
                              ("skipped","failed"), ("cancelled","failed")]:
            job.status = raw
            await session.flush()
            assert await shop_notice.creation_sms_state(session, oid) == expected
        job.status = "accepted"
        job.context_json = {"shop_delivery_id": "different"}
        await session.flush()
        assert await shop_notice.creation_sms_state(session, oid) == "uncertain"
        await session.rollback()
        link = await session.get(ShopLink, oid)
        link.sealed = fernet().encrypt(b"A"*32)
        assert await status_url(session, oid) is None
        link.sealed = b"corrupt"
        await session.commit()
    assert (await client.post(BOOT, json=proof, headers=h)).json() == OFF
