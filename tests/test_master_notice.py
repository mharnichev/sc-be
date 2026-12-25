from datetime import datetime, timedelta, UTC

import httpx
import pytest
from fastapi import FastAPI
from app.api.v1.routes import master_notice
from app.api.v1.routes.bookings import notice_actor
from app.core.database import get_db_session
from app.dependencies.auth import get_current_master
from app.models.admin_user import AdminUser
from app.models.booking import BarberService, Booking, BookingStatus, Master
from tests.test_shop_fiscal_integration import database, template_database, anyio_backend  # noqa: F401


@pytest.mark.anyio
async def test_personal_calendar_committed_changes_and_reads(database):
    async with database() as session:
        masters = []
        for i in range(3):
            user = AdminUser(email=f"user{i}@example.test", hashed_password="unused")
            session.add(user)
            await session.flush()
            master = Master(full_name="Synthetic", admin_user_id=user.id)
            session.add(master)
            masters.append(master)
        await session.flush()
        owner, redirected, other = masters
        redirected.booking_redirect_master_id = owner.id
        service = BarberService(master_id=owner.id, name="Synthetic", price=100, duration_minutes=30)
        session.add(service)
        await session.flush()
        start = datetime.now(UTC) + timedelta(days=2)
        booking = Booking(master_id=owner.id, redirected_from_master_id=redirected.id,
            service_id=service.id, customer_name="private", customer_phone="private",
            start_at=start, end_at=start + timedelta(minutes=30))
        session.add(booking)
        await session.commit()
        app = FastAPI()
        app.include_router(master_notice.router)
        actor = owner

        async def db():
            async with database() as connection:
                yield connection

        app.dependency_overrides[get_db_session] = db
        app.dependency_overrides[get_current_master] = lambda: actor
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            async def events():
                response = await client.get("/events")
                assert response.status_code == 200 and "private" not in response.text
                return response.json()["items"]

            async def count():
                return (await client.get("/unread")).json()["unread_count"]

            rows = await events()
            assert len(rows) == 1 and rows[0]["kind"] == "booking_confirmed"
            assert await count() == 1
            path = "/events/" + str(rows[0]["id"])
            actor = other
            assert not await events() and await count() == 0
            assert (await client.patch(path, json={"unread": False})).status_code == 404
            actor = redirected
            assert await count() == 1
            assert (await client.patch(path, json={"unread": False})).status_code == 404
            actor = owner
            assert (await client.patch(path, json={"unread": False})).status_code == 200
            at = (await events())[0]["read_at"]
            assert at and await count() == 0
            await client.patch(path, json={"unread": False})
            assert (await events())[0]["read_at"] == at
            await notice_actor(session, owner.id)
            booking.start_at += timedelta(hours=1)
            booking.end_at += timedelta(hours=1)
            await session.commit()
            assert await count() == 0
            actor = redirected
            assert await count() == 2
            assert (await events())[0]["kind"] == "booking_rescheduled"
            booking.status = BookingStatus.cancelled
            await session.commit()
            booking.status = BookingStatus.cancelled
            await session.commit()
            assert await count() == 3
            assert (await events())[0]["kind"] == "booking_cancelled"
            actor = owner
            assert await count() == 1
            assert len(await events()) == 2


@pytest.mark.anyio
async def test_real_router_bell_permissions(database, monkeypatch):
    from app.main import app
    from app.core.security import create_access_token
    from app.services.attention import notify
    from app.core.config import settings

    async def db():
        async with database() as session:
            yield session

    monkeypatch.setitem(app.dependency_overrides, get_db_session, db)
    async with database() as session:
        user = AdminUser(email="synthetic@example.test", hashed_password="not-used")
        session.add(user)
        await session.flush()
        session.add(Master(full_name="Synthetic", admin_user_id=user.id))
        await notify(session, "order_created", 1234)
        await session.commit()
        master = {"Authorization": "Bearer " + create_access_token(str(user.id))}
        admin = {"Authorization": "Bearer " + create_access_token("1")}
    path = "/api/v1/backoffice/attention"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.get(path + "/unread")).status_code == 401
        assert (await client.get(path + "/unread", headers=admin)).json() == {"unread_count": 1}
        assert (await client.get(path + "/master/unread", headers=master)).json() == {"unread_count": 0}
        for endpoint in ["/events", "/unread", "/feedback/1"]:
            assert (await client.get(path + endpoint, headers=master)).status_code == 403
        assert (await client.patch(path + "/events/1", headers=master, json={"unread":False})).status_code == 403
        assert (await client.get("/api/v1/backoffice/shop-notices/templates", headers=master)).status_code == 403
        assert (await client.get(path + "/unread", headers=admin)).json() == {"unread_count": 1}
        monkeypatch.setattr(settings, "shop_notice_key", "synthetic-key-" * 4)
        monkeypatch.setattr(settings, "shop_notices_enabled", True)
        for token in ("", "A" * 32):
            response = await client.post("/api/v1/public/shop-status", json={"token": token})
            assert response.status_code == 404 and "no-store" in response.headers["cache-control"]
