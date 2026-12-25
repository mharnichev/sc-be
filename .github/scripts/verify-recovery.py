import asyncio
import sys
from pathlib import Path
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
    print("PASS normal 0200 created receipt + queued synthetic v4 job")
    await engine.dispose()


async def snapshot():
    async with AsyncSessionLocal() as session:
        return {t:(await session.execute(text(f"SELECT to_jsonb(r) FROM {t} r"))).scalars().all()
                for t in ("inventory_receipts","inventory_receipt_items","inventory_movements",
                          "shop_balance_entries","shop_deliveries","sms_queue_jobs","alembic_version")}


async def verify():
    before = await snapshot()
    assert len(before["sms_queue_jobs"]) == 1 and before["sms_queue_jobs"][0]["status"] == "queued"
    assert before["alembic_version"] == [{"version_num":"0200_receipt_expenses"}]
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
        for path in (base,base+"/1",base+"/1/changes"):
            response=await c.get(path,headers=h)
            assert response.status_code==200,(path,response.status_code)
        for method,path in [("POST",base),("POST",base+"/1/items"),("PUT",base+"/1/items/1"),
                            ("DELETE",base+"/1/items/1"),("POST",base+"/1/items/1/corrections"),
                            ("POST",base+"/1/post"),("PUT",base+"/1/payment"),("POST",root+"/operations/receipt")]:
            result=await c.request(method,path,headers=h,json={"reason":"Synthetic receipt"})
            assert result.status_code==503 and result.json()["detail"]["code"]=="receipt_writes_paused",(path,result.status_code)
    assert before==await snapshot()
    print("PASS recovery 0200 exact head, health, auth, 3 GET, 8 writes denied, SMS scheduler and inline dispatch stopped, unchanged rows")
    await engine.dispose()


mode=sys.argv[1]
if mode in {"prepare", "verify"}:
    assert settings.shop_notice_scheduler_enabled is False
    assert settings.shop_notices_enabled is False
    assert settings.admin_telegram_orders_enabled is False
    assert "shop-notices" not in dict(configured_schedulers())
    print("PASS notice writers default off")
if mode=="prepare":
    cfg=Config("alembic.ini")
    command.upgrade(cfg,"0198_admin_telegram")
    assert readiness()==1
    command.upgrade(cfg,"head")
    assert readiness()==0
    asyncio.run(prepare())
elif mode=="previous":
    assert readiness()==1
    print("PASS 413ad3218 refused on 0200")
elif mode=="verify":
    assert readiness()==0
    asyncio.run(verify())
