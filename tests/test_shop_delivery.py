from types import SimpleNamespace

import pytest
from fastapi import FastAPI, HTTPException
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from app.api.v1.routes import shop_delivery as api
from app.core.config import settings
from app.models.shop_delivery import ShopDelivery
from app.models.sms_queue import SmsQueueJob
from app.services import shop_delivery as delivery, shop_notice
from app.services.email_notifications import email_notification_service
from app.services.sms_queue import SmsQueueService
from test_segments_integration import anyio_backend, database


@pytest.mark.parametrize("kind", delivery.DEFAULTS)
@pytest.mark.parametrize("locale", delivery.LOCALES)
def test_preview(kind, locale):
    body = delivery.default_body(kind, locale)
    sample = delivery.preview(kind, locale, body, 2.5)
    assert sample["cost_uah"] == sample["segments"] * 2.5
    assert "soulcuts.com.ua" not in sample["sample"]
    if kind == "dispatched":
        assert "https://novaposhta.ua/tracking/?cargo_number=" in sample["sample"]
    for token in delivery.required(kind):
        with pytest.raises(HTTPException):
            delivery.preview(kind, locale, body.replace("{" + token + "}", ""))
    for invalid in ("{answer.x}", "{secret}", "https://example.org/"):
        with pytest.raises(HTTPException):
            delivery.preview(kind, locale, body + invalid)


@pytest.mark.parametrize("kind", ["created", "dispatched", "paid", "receipt", "cancelled", "pickup", "refunded"])
def test_channel_contract(kind):
    assert list(delivery.channels(kind, None)) == ["sms"]
    assert list(delivery.channels(kind, "invalid")) == ["sms"]
    assert set(delivery.channels(kind, "buyer@example.com")) == (
        {"sms", "email"} if kind in ("created", "dispatched") else {"email"})


@pytest.mark.anyio
async def test_scenarios_api(database):
    app = FastAPI()
    app.include_router(api.router)

    async def db():
        async with database() as session:
            yield session

    app.dependency_overrides[api.get_db_session] = db
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://isolated.test") as client:
        assert (await client.get("/templates")).status_code == 401
        app.dependency_overrides[api.get_superuser] = lambda: object()
        templates = (await client.get("/templates")).json()
        assert len(templates) == 18
        path = "/templates/created/en"
        assert (await client.post(path + "/preview", json={"body": "invalid"})).status_code == 422
        edit = {"body": "Order #{order_number} accepted {order_status_url}", "version": 0}
        assert (await client.put(path, json=edit)).json()["version"] == 1
        assert (await client.put(path, json=edit)).status_code == 409


@pytest.mark.anyio
async def test_replay_encrypted_queue_smtp_quarantine(database, monkeypatch):
    for name, value in dict(shop_notices_enabled=True, shop_notice_key="synthetic-"*6,
                            sms_club_token="isolated", sms_provider="smsclub",
                            smtp_from_email="info@example.com", smtp_host="invalid",
                            email_notifications_enabled=True).items():
        monkeypatch.setattr(settings, name, value)
    link = "https://example.invalid/#private-capability"

    async def status_url(session, order_id):
        return link

    monkeypatch.setattr(shop_notice, "status_url", status_url)
    sent = []

    async def transport(job):
        sent.append(job.payload)
        return {"success_request": {"info": {"test": "redacted"}}}

    mail = []

    def fail(message):
        mail.append(message)
        raise TimeoutError()

    monkeypatch.setattr(email_notification_service, "_send_message", fail)
    order = SimpleNamespace(id=42, channel="shop", simulation=False, customer_email="buyer@example.com",
                            customer_phone="+380500000000")
    async with database() as session:
        for _ in range(2):
            await delivery.queue_order(session, order, "dispatched", shipment_id=4, ttn="20000000000000")
        await session.commit()
        for _ in range(4):
            await delivery.tick(session)
        job = (await session.scalars(select(SmsQueueJob))).one()
        assert link not in str(job.payload) and order.customer_phone not in str(job.payload)
    queue = SmsQueueService(session_factory=database, transport=transport)
    assert await queue.process_one()
    assert len(sent) == len(mail) == 1
    assert link in sent[0]["message"] and link in mail[0].get_content()
    assert delivery.NP + "20000000000000" in sent[0]["message"]
    async with database() as session:
        rows = (await session.scalars(select(ShopDelivery))).all()
        assert len(rows) == 2
        assert {r.state for r in rows} == {"uncertain", "accepted"}
        await delivery.purge(session, 42)
        await session.commit()
        assert not any(r.encrypted for r in rows)


@pytest.mark.anyio
async def test_no_backfill_no_replay_after_purge(database, monkeypatch):
    for name, value in dict(shop_notices_enabled=True, shop_notice_key="synthetic-"*6,
                            sms_club_token="isolated", sms_provider="smsclub").items():
        monkeypatch.setattr(settings, name, value)
    sent = []

    async def transport(job):
        sent.append(job.id)
        return {}

    order = SimpleNamespace(id=18, channel="shop", simulation=True, customer_email=None,
                            customer_phone="+380500000000")
    async with database() as session:
        await delivery.queue_order(session, order, "created")
        order.simulation = False
        await delivery.queue_order(session, order, "dispatched", shipment_id=2, ttn="test-label")
        assert await session.scalar(select(ShopDelivery)) is None
        await delivery.queue_order(session, order, "paid")
        await session.rollback()
        assert await session.scalar(select(ShopDelivery)) is None
        await delivery.queue_order(session, order, "paid")
        await session.commit()
        await delivery.tick(session)
        await delivery.purge(session, order.id)
        await delivery.purge(session, order.id)
        await delivery.queue_order(session, order, "paid")
        await session.commit()
        row = (await session.scalars(select(ShopDelivery))).one()
        assert row.state == "expired" and row.encrypted is None
    queue = SmsQueueService(session_factory=database, transport=transport)
    assert await queue.process_one()
    assert sent == []
