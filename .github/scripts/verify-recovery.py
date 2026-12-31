import asyncio
import sys
from uuid import uuid4
from alembic.script import ScriptDirectory
from alembic import command
from alembic.config import Config
from fastapi import HTTPException
from httpx import ASGITransport, AsyncClient
from sqlalchemy import create_engine, text

from app.core.config import settings
from app.core.database import AsyncSessionLocal, engine
from app.core.migration_readiness import main as readiness
from app.core.security import create_access_token
from app.main import app, configured_schedulers
from app.models.admin_user import AdminUser
from app.services.sms_queue import SmsQueueService

assert engine.url.host == "127.0.0.1" and engine.url.database == "notice_test" and settings.app_env == "test"
root = "/api/v1/backoffice/inventory"
base = root+"/receipts"
h = {"Authorization":"Bearer "+create_access_token("1"),"Idempotency-Key":"synthetic-receipt-key"}


OLD = "0202_operating_costs"
HEAD = "0203_pos_manual_cancel"
reason = "Synthetic manual cancellation"


def check_revision(expected):
    db = create_engine(settings.sqlalchemy_sync_database_uri)
    try:
        with db.connect() as conn:
            assert conn.execute(text("SELECT version_num FROM alembic_version")).scalars().all() == [expected]
    finally:
        db.dispose()


async def seed_cancellation():
    from hashlib import sha256
    from unittest.mock import patch
    import httpx
    from pydantic import SecretStr
    from app.models.product import Product
    from app.schemas.pos import CreateCheckout, ManualCancel
    from app.services import master_mono, pos

    settings.master_mono_enabled = settings.master_mono_invoice_create_enabled = True
    settings.master_mono_checkbox_link_confirmed = True
    settings.master_monobank_live_transport_enabled = False
    settings.master_mono_fiscal_policy = {"id": "approved-test-policy", "tax_codes": [7], "unit": "шт."}
    token = "synthetic-recovery-only"
    settings.master_monobank_token = SecretStr(token)
    settings.master_monobank_profile = dict(id="master-mock", merchant_id="master-mock-merchant",
        environment="production", token_sha256=sha256(token.encode()).hexdigest(), external_fiscalization_disabled=False)

    def respond(request):
        if request.url.path == "/api/merchant/details":
            return httpx.Response(200, json={"merchantId": "master-mock-merchant"})
        if request.url.path == "/api/merchant/statement":
            return httpx.Response(200, json={"list": []})
        assert request.url.path == "/api/merchant/invoice/create"
        return httpx.Response(500, json={})

    gateway = master_mono.gateway(transport=httpx.MockTransport(respond))
    with patch.object(master_mono, "gateway", return_value=gateway):
        async with AsyncSessionLocal() as session:
            product = Product(name="Recovery POS", slug="recovery-pos", price=100, stock_quantity=5)
            session.add(product)
            await session.commit()
            actor = await session.get(AdminUser, 1)
            offer = await pos.product_offer(session, product.id, actor)
            payload = CreateCheckout(intent_id=uuid4(), product_id=product.id, quantity=1,
                                     expected_amount_minor=offer["amount_minor"], currency="UAH")
            sale = await pos.create(session, actor, payload, str(uuid4()))
            assert sale["payment"]["status"] == "unknown"
        async with AsyncSessionLocal() as session:
            # Age only the synthetic request on the disposable isolated database.
            await session.execute(text("ALTER TABLE master_mono_create_requests DISABLE TRIGGER immutable_master_dispatch"))
            await session.execute(text("UPDATE master_mono_create_requests SET created_at=now()-interval '2 days' WHERE order_id=:id"),
                                  {"id": sale["order_id"]})
            await session.execute(text("ALTER TABLE master_mono_create_requests ENABLE TRIGGER immutable_master_dispatch"))
            await session.commit()
            command = ManualCancel(expected_revision=sale["revision"], reason=reason, reconciled=True)
            await pos.manual_cancel(session, await session.get(AdminUser, 1), sale["order_id"], command, str(uuid4()))


async def prepare():
    async with AsyncSessionLocal() as session:
        session.add(AdminUser(id=1,email="admin@example.com",hashed_password="unused",is_superuser=True))
        await session.commit()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        created = await c.post(base, headers=h, json={"reason":"Synthetic receipt"})
        assert created.status_code == 201, created.status_code
        assert created.json()["id"] == 1
    from app.services import shop_delivery, shop_notice
    from app.models.order import Order
    settings.shop_notices_enabled = True
    settings.shop_notice_key = "test-only-"*5
    settings.sms_club_token = "synthetic"
    async with AsyncSessionLocal() as session:
        o = Order(channel="shop", simulation=False,total_amount=100,customer_name="Synthetic",customer_phone="+380501112230")
        session.add(o)
        await session.flush()
        await shop_notice.enrol(session,o,"uk")
        await session.commit()
        assert await shop_delivery.tick(session,"sms")
    await seed_cancellation()
    check_ledger(await snapshot())
    print("PASS normal 0203 created receipt, queued synthetic job and cancelled synthetic POS")
    await engine.dispose()


async def snapshot():
    async with AsyncSessionLocal() as session:
        return {t:(await session.execute(text(f"SELECT to_jsonb(r) FROM {t} r ORDER BY 1"))).scalars().all()
                for t in ("inventory_receipts","inventory_receipt_items","inventory_movements",
                          "pos_manual_cancellations","pos_stock_closures","orders","products","master_mono_create_requests",
                          "shop_balance_entries","shop_deliveries","sms_queue_jobs","alembic_version")}


def check_ledger(rows):
    [entry] = rows["pos_manual_cancellations"]
    assert entry["reason"] == reason and entry["actor_id"] == 1 and entry["reconciled"]
    assert rows["pos_stock_closures"] == [{k: entry[k] for k in ("order_id", "actor_id", "expected_revision")}]
    [order] = [o for o in rows["orders"] if o["id"] == entry["order_id"]]
    assert order["status"] == "cancelled" and order["revision"] == entry["expected_revision"] + 1
    [request] = rows["master_mono_create_requests"]
    assert request["id"] == entry["request_id"] and request["order_id"] == order["id"]
    [product] = [p for p in rows["products"] if p["slug"] == "recovery-pos"]
    assert product["stock_quantity"] == 5 and product["reserved_quantity"] == 0
    moves = [m for m in rows["inventory_movements"] if m["order_id"] == order["id"]]
    assert len(moves) == 2 and sum(m["reserved_delta"] for m in moves) == 0
    [release] = [m for m in moves if m["movement_type"] == "reservation_release"]
    assert release["reserved_delta"] == -1 and release["on_hand_delta"] == 0
    return order


async def verify():
    before = await snapshot()
    assert len(before["sms_queue_jobs"]) == 1 and before["sms_queue_jobs"][0]["status"] == "queued"
    assert before["alembic_version"] == [{"version_num": HEAD}]
    order = check_ledger(before)
    assert settings.sms_provider == "smsclub"
    assert not settings.sms_queue_worker_enabled and not settings.sms_delivery_status_scheduler_enabled
    names = {n for n,_ in configured_schedulers()}
    assert "sms-queue-worker" not in names and "sms-delivery-status-scheduler" not in names
    async def forbidden(*args):
        raise AssertionError("unexpected SMS transport")
    q = SmsQueueService(session_factory=AsyncSessionLocal,transport=forbidden)
    assert not await q.process_one()
    try:
        await q.request("send",{"phone":["synthetic"],"message":"fixture"})
    except HTTPException as exc:
        assert exc.status_code==503 and exc.detail["code"]=="sms_dispatch_paused"
    else:
        raise AssertionError("synchronous dispatch allowed")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        assert (await c.get("/api/v1/public/health")).status_code==200
        assert (await c.post(base,json={})).status_code==401
        sale = f"/api/v1/backoffice/pos/sales/{order['id']}"
        detail = await c.get(sale, headers=h)
        assert detail.status_code == 200 and detail.json()["manual_cancel_reason"] == reason
        assert detail.json()["stock_outcome"] == "reserve_released"
        paused = await c.post(sale + "/cancel", headers=h, json={
            "expected_revision": order["revision"], "reason": reason, "reconciled": True})
        assert paused.status_code == 503 and paused.json()["detail"]["code"] == "pos_manual_cancel_paused"
        for path in (base,base+"/1",base+"/1/changes"):
            response=await c.get(path,headers=h)
            assert response.status_code==200,(path,response.status_code)
        for method,path in [("POST",base),("POST",base+"/1/items"),("PUT",base+"/1/items/1"),
                            ("DELETE",base+"/1/items/1"),("POST",base+"/1/items/1/corrections"),
                            ("POST",base+"/1/post"),("PUT",base+"/1/payment"),("POST",root+"/operations/receipt")]:
            result=await c.request(method,path,headers=h,json={"reason":"Synthetic receipt"})
            assert result.status_code==503 and result.json()["detail"]["code"]=="receipt_writes_paused",(path,result.status_code)
    assert before==await snapshot()
    print("PASS recovery 0203 POS ledger preserved, manual cancellation paused, exact head, health, auth, 3 GET, 8 writes denied, SMS scheduler and inline dispatch stopped, unchanged rows")
    await engine.dispose()


mode=sys.argv[1]
if mode in {"prepare", "verify"}:
    assert settings.shop_notice_scheduler_enabled is False
    assert settings.shop_notices_enabled is False
    assert settings.admin_telegram_orders_enabled is False
    assert "shop-notices" not in dict(configured_schedulers())
    print("PASS notice writers default off")
cfg = Config("alembic.ini")
assert ScriptDirectory.from_config(cfg).get_heads() == [OLD if mode in {"compatible", "previous"} else HEAD]
if mode == "baseline":
    command.upgrade(cfg, "0198_admin_telegram")
    assert readiness() == 1
    command.upgrade(cfg, OLD)
    check_revision(OLD)
    assert readiness() == 1
elif mode == "compatible":
    check_revision(OLD)
    assert readiness() == 0
    print("PASS previous image accepts 0202")
elif mode == "prepare":
    check_revision(OLD)
    command.upgrade(cfg, "head")
    check_revision(HEAD)
    assert readiness() == 0
    asyncio.run(prepare())
elif mode == "previous":
    check_revision(HEAD)
    assert readiness() == 1
    print("PASS previous 0202 image refused on 0203")
elif mode == "verify":
    check_revision(HEAD)
    assert readiness() == 0
    asyncio.run(verify())
else:
    raise ValueError("Unknown proof mode")
