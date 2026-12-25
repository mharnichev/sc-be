"""HTTP webhook, real browser auth, isolated PostgreSQL and no network transports."""
from datetime import UTC, datetime, timedelta
import re
from types import SimpleNamespace

import httpx
import pytest
from fastapi import Request, Response
from sqlalchemy import text

from app.api.v1.routes import admin_telegram as routes, messaging
from app.core.config import settings
from app.models.admin_user import AdminUser
from app.models.booking import Master
from app.services import admin_telegram as tg, attention, master_notifications as masters
from app.services.account_sessions import ADMIN_COOKIE, start_browser_session
from app.services.messaging import ProviderSendResult
from app.services.telegram_delivery import TelegramRejected
from tests.test_shop_checkout_http_integration import checkout_app, local_network_only, seed, headers, body
from tests.test_shop_fiscal_integration import database, template_database, checkout_dependencies, anyio_backend

pytestmark = pytest.mark.anyio
ROOT = "/api/v1/backoffice/admin-telegram"
ME = ROOT + "/me"
ORIGIN = "https://admin.test"
CHAT = 12345678


@pytest.fixture
async def env(database, checkout_app, local_network_only, monkeypatch, checkout_dependencies):
    for key, value in dict(admin_telegram_orders_enabled=True, shop_notices_enabled=True,
        shop_notice_key="test-only-"*5, telegram_bot_token="stub", telegram_bot_username="test_bot",
        telegram_webhook_secret="synthetic", cors_origins=[ORIGIN]).items():
        monkeypatch.setattr(settings, key, value)
    monkeypatch.setattr(routes, "limiter", routes.SlidingWindowRateLimiter())
    checkout_app.include_router(routes.router, prefix=ROOT)
    checkout_app.include_router(messaging.public_router, prefix="/api/v1/public")
    monkeypatch.setattr(masters, "AsyncSessionLocal", database)
    pid, _ = await seed(database)
    async with database() as session:
        session.add_all([AdminUser(id=2, email="ops@example.test", hashed_password="unused", can_manage_shipments=True),
                         AdminUser(id=3, email="limited@example.test", hashed_password="unused", can_record_sales=True)])
        await session.flush()
        session.add_all([Master(full_name="Dual", admin_user_id=1, telegram_chat_id=str(CHAT)),
                         Master(full_name="Limited", admin_user_id=3)])
        await session.commit()
    calls = []
    state = SimpleNamespace(calls=calls, failure=None)

    async def send(self, *, destination, body, **kwargs):
        calls.append((destination, body))
        if state.failure:
            raise state.failure
        return ProviderSendResult("synthetic", {"ok": True})

    monkeypatch.setattr(tg.TelegramMessageProvider, "send_message", send)
    transport = httpx.ASGITransport(app=checkout_app)
    async with httpx.AsyncClient(transport=transport, base_url=ORIGIN) as client, httpx.AsyncClient(
            transport=transport, base_url=ORIGIN) as guest:
        async def login(uid):
            req = Request(dict(type="http", method="POST", scheme="https", path="/", query_string=b"",
                server=("admin.test",443), headers=[(b"origin",ORIGIN.encode()),(b"host",b"admin.test")]))
            response = Response()
            async with database() as session:
                await start_browser_session(session, req, response, cookie=ADMIN_COOKIE,
                                            user=await session.get(AdminUser, uid))
            client.cookies.clear()
            client.cookies.extract_cookies(httpx.Response(200, headers=response.raw_headers,
                                                         request=httpx.Request("POST", ORIGIN)))
            client.headers.update({"Origin": ORIGIN, "X-Expected-Principal": f"admin:{uid}"})

        async def order():
            payload = body(pid, paymentMethod="cashOnDelivery")
            h = headers()
            first = await guest.post("/orders", json=payload, headers=h)
            assert first.status_code == 201
            assert first.json() == (await guest.post("/orders", json=payload, headers=h)).json()
            return first.json()["id"]

        async def start(token, number, chat=CHAT, sender=None, kind="private", secret="synthetic"):
            update = {"update_id":number,"message":{"text":"/start "+token, "chat":{"id":chat,"type":kind},
                      "from":{"id":sender or chat,"is_bot":False}}}
            return await guest.post("/api/v1/public/telegram/webhook", json=update,
                headers={"X-Telegram-Bot-Api-Secret-Token":secret})

        async def link():
            response = await client.post(ME+"/link",json={})
            assert response.status_code == 200 and "no-store" in response.headers["cache-control"]
            return response.json()["connect_link"].split("=")[1]

        async def connect(number=1, chat=CHAT):
            token = await link()
            assert (await start(token,number,chat)).status_code == 200
            code = re.search(r"Код ([0-9]{8})",calls[-1][1])[1]
            assert (await client.post(ME+"/confirm",json={"code":code})).json()["connected"]
            assert (await client.patch(ME,json={"new_orders":True})).json()["new_orders"]
            calls.clear()

        async def run():
            async with database() as session:
                return await tg.tick(session)

        async def sql(statement):
            async with database() as session:
                result = await session.execute(text(statement))
                await session.commit()
                return result.scalar() if result.returns_rows else None

        await login(1)
        state.client, state.login, state.link, state.start = client, login, link, start
        state.connect, state.order, state.run, state.sql = connect, order, run, sql
        yield state


async def test_private_one_time_originating_session(env, caplog):
    c = env.client
    token = await env.link()
    assert (await env.start(token,1,secret="bad")).status_code == 401
    await env.start(token,2,kind="group")
    await env.start(token,3,sender=5)
    assert not env.calls
    assert (await c.get(ME)).json()["pending"] == "start"
    await env.start(token,4)
    await env.start(token,4)
    await env.start(token,5,chat=555)
    assert len(env.calls) == 1
    code = re.search(r"Код ([0-9]{8})",env.calls[0][1])[1]
    assert (await c.get(ME)).json()["pending"] == "confirm"
    cookies = httpx.Cookies(c.cookies)
    await env.login(1)
    assert (await c.post(ME+"/confirm",json={"code":code})).status_code == 400
    c.cookies = cookies
    wrong = str((int(code)+1)%100000000).zfill(8)
    assert (await c.post(ME+"/confirm",json={"code":wrong})).status_code == 400
    result = await c.post(ME+"/confirm",json={"code":code})
    assert result.json()["connected"] and not result.json()["new_orders"]
    assert (await c.post(ME+"/confirm",json={"code":code})).status_code == 400
    assert (await c.post(ME+"/link")).status_code == 409
    assert (await c.get(ROOT+"/users")).json()[0] == dict(admin_id=1,connected=True,new_orders=False)
    assert not await env.sql("SELECT count(*) FROM telegram_delivery_attempts")
    assert token not in caplog.text and code not in caplog.text
    assert not (await c.delete(ME)).json()["connected"]
    assert not (await c.delete(ME)).json()["connected"]
    await env.login(3)
    assert (await c.post(ME+"/link")).status_code == 403
    assert (await c.get(ROOT+"/users")).status_code == 403


async def test_same_chat_distinct_booking_order_no_backfill(env, database):
    before = await env.order()
    assert not await env.run()
    await env.connect()
    await env.login(2)
    await env.connect(2)
    oid = await env.order()
    async with database() as session:
        for identity in (before, oid):
            await attention.notify(session, "order_created", identity)
        await session.commit()
    assert await env.run() and not await env.run()
    assert env.calls == [(str(CHAT), f"🛒 Нове замовлення #{oid} · 100.00 грн\nhttps://admin.soulcuts.com.ua/orders/{oid}")]
    now = datetime.now(UTC)
    async def booking(bid):
        await masters.MasterTelegramNotificationService().send_new_booking_to_master(
            masters.NewBookingTelegram(bid, 1, "Synthetic", str(CHAT), "Service", "Synthetic",
                "synthetic", None, now, now+timedelta(minutes=30)))
    await booking(1)
    await booking(1)
    assert len(env.calls)==2 and "Новий запис" in env.calls[1][1] and env.calls[1][0]==str(CHAT)
    assert not await env.sql("SELECT count(*) FROM admin_attention_read")
    await env.client.delete(ME)
    await env.login(1)
    await env.client.delete(ME)
    assert await env.sql("SELECT telegram_chat_id FROM masters WHERE admin_user_id=1") == str(CHAT)
    await booking(2)
    assert len(env.calls)==3


@pytest.mark.parametrize("change", ["disable","relink","permission","inactive","lock","switch"])
async def test_stale_jobs_never_sent(env, change, monkeypatch):
    await env.login(2)
    await env.connect()
    await env.order()
    if change == "disable":
        for enabled in (False,True):
            assert (await env.client.patch(ME,json={"new_orders":enabled})).status_code == 200
    elif change == "relink":
        await env.client.delete(ME)
        await env.connect(2, 4444)
    elif change == "switch":
        monkeypatch.setattr(settings,"admin_telegram_orders_enabled",False)
    else:
        assignment = {"permission":"can_manage_shipments=false","inactive":"is_active=false",
                      "lock":"security_locked_at=now()"}[change]
        await env.sql("UPDATE admin_users SET "+assignment+" WHERE id=2")
    assert await env.run() and not env.calls


@pytest.mark.parametrize("error", [TelegramRejected, TimeoutError])
async def test_delivery_outcome(env, error):
    await env.connect()
    await env.order()
    env.failure = error()
    assert await env.run()
    expected = "pending" if error is TelegramRejected else "uncertain"
    assert await env.sql("SELECT state FROM admin_telegram_orders") == expected
    await env.sql("UPDATE admin_telegram_orders SET due=now()")
    env.failure = None
    await env.client.delete(ME)
    await env.run()
    assert len(env.calls)==1


async def test_disabled_expired_lost_access_and_replaced_link(env, monkeypatch):
    await env.login(2)
    c = env.client
    monkeypatch.setattr(settings, "admin_telegram_orders_enabled", False)
    assert not (await c.get(ME)).json()["available"]
    assert (await c.post(ME+"/link")).status_code == 503
    monkeypatch.setattr(settings, "admin_telegram_orders_enabled", True)
    old = await env.link()
    token = await env.link()
    await env.start(old,1)
    await env.sql("UPDATE admin_telegram SET expires_at=now()-interval '1 second'")
    await env.start(token,2)
    assert not env.calls
    token = await env.link()
    await env.sql("UPDATE admin_users SET can_manage_shipments=false WHERE id=2")
    await env.start(token,3)
    assert not env.calls
    await env.sql("UPDATE admin_users SET can_manage_shipments=true WHERE id=2")
    assert (await c.post(ME+"/link")).status_code == 401
    await env.login(2)
    await env.start(token,4)
    assert not env.calls
    await env.start(await env.link(),5)
    code = re.search(r"Код ([0-9]{8})",env.calls[0][1])[1]
    await env.sql("UPDATE admin_users SET can_manage_shipments=false WHERE id=2")
    assert (await c.post(ME+"/confirm",json={"code":code})).status_code in (401,403)
    assert not await env.sql("SELECT count(*) FROM admin_telegram WHERE chat IS NOT NULL")


async def test_rejected_bounded_and_ambiguous_recovery(env):
    await env.connect()
    await env.order()
    env.failure = TelegramRejected("synthetic")
    for attempt in range(3):
        assert await env.run()
        assert not await env.run()
        await env.sql("UPDATE admin_telegram_orders SET due=now()")
    assert not await env.run()
    assert await env.sql("SELECT state FROM admin_telegram_orders") == "failed"
    env.failure = TimeoutError()
    await env.order()
    assert await env.run()
    await env.sql("UPDATE admin_telegram_orders SET state='sending', due=now() WHERE state='uncertain'")
    env.failure = None
    assert await env.run()
    assert len(env.calls)==4
    assert await env.sql("SELECT count(*) FROM admin_telegram_orders WHERE state='uncertain'")==1


async def test_no_test_or_pos_and_rollback(env, database):
    from app.models.order import Order
    await env.connect()
    async with database() as session:
        for channel, simulation in [("shop", True), ("backoffice_pos", False)]:
            order = Order(customer_name="Synthetic", channel=channel, simulation=simulation, total_amount=50)
            session.add(order)
            await session.flush()
            await attention.notify(session, "order_created", order.id)
        assert not await session.scalar(text("SELECT count(*) FROM admin_telegram_orders"))
        real = Order(customer_name="Synthetic", channel="shop", simulation=False, total_amount=50)
        session.add(real)
        await session.flush()
        from app.services.shop_notice import enrol
        await enrol(session, real, "uk")
        assert await session.scalar(text("SELECT count(*) FROM admin_telegram_orders")) == 1
        await session.rollback()
    assert not await env.run() and not env.calls


async def test_frozen_destination_mismatch_and_last_moment_revocation(env, monkeypatch):
    await env.connect()
    await env.order()
    env.failure = TelegramRejected()
    assert await env.run()
    await env.sql("UPDATE telegram_delivery_attempts SET destination='9999'")
    await env.sql("UPDATE admin_telegram_orders SET due=now()")
    env.failure = None
    assert await env.run() and len(env.calls)==1
    assert await env.sql("SELECT state FROM admin_telegram_orders") == "failed"
    original = tg.authorized
    checks = []
    async def revoke_after_claim(session, job):
        if checks:
            await env.client.delete(ME)
        checks.append(job.id)
        return await original(session, job)
    monkeypatch.setattr(tg,"authorized",revoke_after_claim)
    await env.order()
    assert await env.run() and len(env.calls)==1 and len(checks)==2


def test_telemetry_excludes_telegram():
    from app.core import sentry
    for route in (ME+"/confirm", "/api/v1/public/telegram/webhook"):
        assert sentry.before_send({"request":{"url":route,"data":{"code":"synthetic"}}}, {}) is None
        assert sentry.before_breadcrumb({"data":{"url":route}}, {}) is None


async def test_dual_role_loses_web_access_after_claim_keeps_own_booking(env):
    from asyncio import gather
    await env.connect()
    await env.order()
    assert sorted(await gather(env.run(), env.run())) == [False, True]
    assert len(env.calls) == 1
    await env.order()
    await env.sql("UPDATE admin_users SET is_superuser=true WHERE id=2")
    await env.sql("UPDATE admin_users SET is_superuser=false WHERE id=1")
    assert await env.run() and len(env.calls) == 1
    await env.login(1)
    assert not (await env.client.get(ME)).json()["eligible"]
    assert (await env.client.patch(ME,json={"new_orders":True})).status_code == 403
    destination = await env.sql("SELECT telegram_chat_id FROM masters WHERE admin_user_id=1")
    now = datetime.now(UTC)
    await masters.MasterTelegramNotificationService().send_new_booking_to_master(
        masters.NewBookingTelegram(7, 1, "Synthetic", destination, "Service", "Synthetic",
            "synthetic", None, now, now+timedelta(minutes=30)))
    assert len(env.calls)==2 and env.calls[1][0]==str(CHAT) and "Новий запис" in env.calls[1][1]
