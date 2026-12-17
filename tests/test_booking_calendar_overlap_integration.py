"""Calendar overlap and redirect contracts over HTTP and PostgreSQL."""
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from app.api.v1.routes import bookings as routes
from app.core.config import settings
from app.core.database import get_db_session
from app.core.security import create_scoped_access_token
from app.dependencies.auth import get_current_admin_user
from app.models.admin_user import AdminUser
from app.models.booking import (Master, BarberService, Booking, BookingStatus,
                                MasterTimeBlock, MasterAvailabilityWindow)
from app.services.account_sessions import ADMIN_COOKIE
from app.services.browser_access_tokens import issue_admin_access_token
from tests.test_inventory_integration import anyio_backend, database

pytestmark = pytest.mark.anyio
KYIV = ZoneInfo('Europe/Kyiv')


async def test_all_calendar_endpoints_return_overlapping_intervals_and_resolve_alias(database):
    start = datetime(2026,11,1,tzinfo=KYIV)
    end = datetime(2026,12,1,tzinfo=KYIV)
    async with database() as session:
        target = Master(full_name='Synthetic physical resource')
        session.add(target)
        await session.flush()
        alias = Master(full_name='Synthetic source', booking_redirect_master_id=target.id)
        svc = BarberService(master_id=target.id,name='Synthetic calendar service',duration_minutes=30,price=100)
        session.add_all([alias,svc])
        await session.flush()
        expected = {}
        for model, key in [(MasterTimeBlock,'blocks'),(MasterAvailabilityWindow,'availability')]:
            spanning = model(master_id=target.id,start_at=start-timedelta(days=2),end_at=start+timedelta(days=2))
            session.add_all([spanning,model(master_id=target.id,start_at=start-timedelta(days=2),end_at=start),
                             model(master_id=target.id,start_at=end,end_at=end+timedelta(days=1))])
            await session.flush()
            expected[key] = spanning.id
        booking_ids = []
        for status in BookingStatus:
            booking=Booking(master_id=target.id,service_id=svc.id,customer_name='Synthetic customer',
                            customer_phone='+380500000001',start_at=start-timedelta(hours=1),
                            end_at=start+timedelta(hours=1),status=status)
            session.add(booking)
            await session.flush()
            booking_ids.append(booking.id)
        await session.commit()
        alias_id=alias.id
    app=FastAPI();app.include_router(routes.backoffice_router)
    app.dependency_overrides[get_current_admin_user]=lambda:AdminUser(
        id=1,email='inventory-test-admin@example.test',hashed_password='unused',is_active=True,
        is_superuser=True,session_version=0,
    )
    async def get_session():
        async with database() as session:yield session
    app.dependency_overrides[get_db_session]=get_session
    params=dict(date_from=start.isoformat(),date_to=end.isoformat(),master_id=alias_id)
    async with AsyncClient(transport=ASGITransport(app),base_url='http://synthetic.test') as client:
        for path,key in [('/calendar/time-blocks','blocks'),('/availability','availability')]:
            response=await client.get(path,params=params)
            assert response.status_code==200,response.text
            assert [row['id'] for row in response.json()]==[expected[key]]
        response=await client.get('/calendar/bookings',params=params)
        assert response.status_code==200,response.text
        assert {row['id'] for row in response.json()}==set(booking_ids)
        response=await client.get('/calendar/bookings',params=dict(params,status='confirmed'))
        assert response.status_code==200,response.text
        assert len(response.json())==1 and response.json()[0]['status']=='confirmed'


@pytest.mark.parametrize(('account_change','expected_status'), [('demote',403),('disable',401)])
async def test_stale_superuser_access_cannot_read_or_change_bookings(database,account_change,expected_status):
    now=datetime.now(UTC).replace(microsecond=0)
    async with database() as session:
        admin=await session.get(AdminUser,1)
        token=issue_admin_access_token(
            admin,master_id=None,session_generation='a'*32,
            expires_at=now+timedelta(minutes=5),
            idle_expires_at=now+timedelta(days=30),
            absolute_expires_at=now+timedelta(days=30),
            mfa_verified=False,
        )
        master=Master(full_name='Sensitive booking master')
        session.add(master)
        await session.flush()
        service=BarberService(master_id=master.id,name='Sensitive booking service',duration_minutes=30,price=100)
        session.add(service)
        await session.flush()
        booking=Booking(
            master_id=master.id,service_id=service.id,customer_name='Private booking customer',
            customer_phone='+380500000001',customer_email='private@example.test',
            start_at=now+timedelta(days=3),end_at=now+timedelta(days=3,minutes=30),
            status=BookingStatus.confirmed,total_amount=100,
        )
        session.add(booking)
        await session.flush()
        booking_id=booking.id
        if account_change=='demote':
            admin.is_superuser=False
        else:
            admin.is_active=False
        await session.commit()

    app=FastAPI();app.include_router(routes.backoffice_router)
    async def get_session():
        async with database() as session:yield session
    app.dependency_overrides[get_db_session]=get_session
    origin=next((value for value in settings.cors_origins if value.startswith('https://')), settings.cors_origins[0])
    headers={
        'Cookie':f'{ADMIN_COOKIE}={token}',
        'X-Expected-Principal':'admin:1',
        'Origin':origin,
    }
    async with AsyncClient(transport=ASGITransport(app),base_url=origin) as client:
        checks=[
            ('GET','/bookings',None),
            ('GET',f'/bookings/{booking_id}',None),
            ('GET','/calendar/bookings',{'date_from':now.isoformat(),'date_to':(now+timedelta(days=7)).isoformat()}),
            ('PATCH',f'/bookings/{booking_id}/status',{'status':'cancelled'}),
            ('PATCH',f'/bookings/{booking_id}',{}),
            ('DELETE',f'/bookings/{booking_id}',None),
        ]
        for method,path,body in checks:
            request_options={'headers':headers}
            if body is not None:
                request_options['json']=body
            response=await client.request(method,path,**request_options)
            assert response.status_code==expected_status,(method,path,response.status_code,response.text)
            assert 'Private booking customer' not in response.text
            assert 'private@example.test' not in response.text
    async with database() as session:
        unchanged=await session.get(Booking,booking_id)
        assert unchanged.status==BookingStatus.confirmed
        assert unchanged.archived_at is None


@pytest.mark.parametrize("source_active", [True, False])
async def test_linked_master_manages_only_the_configured_physical_calendar(database, source_active):
    today = datetime.now(KYIV).date()
    day = today + timedelta(days=(2 - today.weekday()) % 7 + 7)
    morning = datetime(day.year, day.month, day.day, 10, tzinfo=KYIV)
    afternoon = morning.replace(hour=14)
    tomorrow = day + timedelta(days=1)

    def interval(start, end):
        return {"start_at": start.isoformat(), "end_at": end.isoformat()}

    async with database() as session:
        actor = AdminUser(id=101, email="redirected@example.com", hashed_password="unused")
        outsider = AdminUser(id=102, email="unrelated@example.com", hashed_password="unused")
        target = Master(full_name="Synthetic physical calendar")
        session.add_all([actor, outsider, target])
        await session.flush()
        source = Master(
            full_name="Synthetic redirect source", admin_user_id=actor.id, is_active=source_active,
            booking_redirect_master_id=target.id,
        )
        other = Master(full_name="Synthetic unrelated calendar", admin_user_id=outsider.id)
        service = BarberService(master_id=target.id, name="Synthetic calendar service", duration_minutes=30, price=100)
        session.add_all([source, other, service])
        await session.flush()

        existing_window = MasterAvailabilityWindow(
            master_id=target.id, start_at=morning, end_at=morning + timedelta(hours=2),
        )
        existing_block = MasterTimeBlock(
            master_id=target.id, start_at=morning + timedelta(hours=1), end_at=morning + timedelta(hours=2),
        )
        other_window = MasterAvailabilityWindow(
            master_id=other.id, start_at=morning, end_at=morning + timedelta(hours=2),
        )
        other_block = MasterTimeBlock(
            master_id=other.id, start_at=morning + timedelta(hours=1), end_at=morning + timedelta(hours=2),
        )
        booking = Booking(
            master_id=target.id, service_id=service.id, customer_name="Synthetic customer",
            customer_phone="+380500000001", start_at=morning, end_at=morning + timedelta(minutes=30),
            status=BookingStatus.confirmed,
        )
        session.add_all([existing_window, existing_block, other_window, other_block, booking])
        await session.commit()

    def headers(user):
        return {"Authorization": "Bearer " + create_scoped_access_token(user.id, "admin")}

    app = FastAPI()
    app.include_router(routes.backoffice_router)

    async def get_session():
        async with database() as session:
            yield session

    app.dependency_overrides[get_db_session] = get_session
    params = {"date_from": morning.isoformat(), "date_to": (morning + timedelta(days=2)).isoformat()}
    availability = "/masters/me/availability"
    blocks = "/masters/me/time-blocks"

    async with AsyncClient(transport=ASGITransport(app), base_url="http://synthetic.test") as client:
        assert (await client.get(availability, params=params)).status_code == 401

        created_window = await client.post(
            availability + "/windows", headers=headers(actor),
            json=interval(afternoon, afternoon + timedelta(hours=2)),
        )
        created_day = await client.post(availability + "/days", headers=headers(actor), json={"dates": [str(tomorrow)]})
        created_block = await client.post(
            blocks, headers=headers(actor), json=interval(afternoon, afternoon + timedelta(minutes=30)),
        )
        for response in (created_window, created_day, created_block):
            assert response.status_code == 201, response.text
        assert created_window.json()["master_id"] == created_day.json()[0]["master_id"] == target.id
        assert created_block.json()["master_id"] == target.id

        window_id, day_id, block_id = created_window.json()["id"], created_day.json()[0]["id"], created_block.json()["id"]
        for path, target_ids, other_id in (
            (availability, {existing_window.id, window_id, day_id}, other_window.id),
            (blocks, {existing_block.id, block_id}, other_block.id),
        ):
            source_list = await client.get(path, headers=headers(actor), params=params)
            other_list = await client.get(path, headers=headers(outsider), params=params)
            assert source_list.status_code == other_list.status_code == 200
            assert {row["id"] for row in source_list.json()} == target_ids
            assert {row["master_id"] for row in source_list.json()} == {target.id}
            assert [row["id"] for row in other_list.json()] == [other_id]
            assert (await client.delete(f"{path}/{other_id}", headers=headers(actor))).status_code == 403
            assert (await client.delete(f"{path}/{min(target_ids)}", headers=headers(outsider))).status_code == 403

        assert (await client.delete(f"{availability}/{existing_window.id}", headers=headers(actor))).status_code == 409
        for path, row_id in (
            (availability, window_id), (availability, day_id), (blocks, block_id), (blocks, existing_block.id),
        ):
            assert (await client.delete(f"{path}/{row_id}", headers=headers(actor))).status_code == 204

        remaining_windows = await client.get(availability, headers=headers(actor), params=params)
        remaining_blocks = await client.get(blocks, headers=headers(actor), params=params)
        assert [row["id"] for row in remaining_windows.json()] == [existing_window.id]
        assert remaining_blocks.json() == []


async def test_master_manual_booking_cookie_scope_and_concurrent_replay(database, monkeypatch):
    import asyncio
    from unittest.mock import AsyncMock

    from sqlalchemy import func, select
    from app.models.booking import BookingSource
    from app.models.booking_funnel import BookingFunnelEvent
    from app.models.customer import Customer

    now = datetime.now(UTC)
    day = now.astimezone(KYIV).date() + timedelta(days=2)
    while day.weekday() == 0:
        day += timedelta(days=1)
    start = datetime.combine(day, datetime.min.time(), tzinfo=KYIV).replace(hour=11)
    async with database() as session:
        actor = AdminUser(id=102, email="manual@example.test", hashed_password="unused")
        session.add(actor)
        await session.flush()
        master = Master(full_name="Manual fixture", admin_user_id=actor.id)
        other = Master(full_name="Other fixture")
        session.add_all([master, other])
        await session.flush()
        service = BarberService(master_id=master.id, name="Cut", duration_minutes=30, price=100)
        second = BarberService(master_id=master.id, name="Trim", duration_minutes=15, price=50)
        foreign = BarberService(master_id=other.id, name="Other", duration_minutes=30, price=90)
        session.add_all([service, second, foreign, MasterAvailabilityWindow(
            master_id=master.id, start_at=start, end_at=start + timedelta(hours=2)),
            MasterTimeBlock(master_id=master.id, start_at=start + timedelta(hours=1),
                            end_at=start + timedelta(minutes=80))])
        await session.commit()
        token = issue_admin_access_token(
            actor, master_id=master.id, session_generation="a" * 32,
            expires_at=now + timedelta(minutes=5), idle_expires_at=now + timedelta(days=1),
            absolute_expires_at=now + timedelta(days=1), mfa_verified=False,
        )

    app = FastAPI()
    app.include_router(routes.backoffice_router, prefix="/api/v1/backoffice")

    async def get_session():
        async with database() as session:
            yield session

    app.dependency_overrides[get_db_session] = get_session
    sends = []
    for sender, name in [(routes.email_notification_service, "send_new_booking_to_master"),
                         (routes.master_telegram_notification_service, "send_new_booking_to_master"),
                         (routes.customer_activity_notification_service, "send_booking_confirmation"),
                         (routes, "set_booking_browser_session")]:
        stub = AsyncMock()
        monkeypatch.setattr(sender, name, stub)
        sends.append(stub)
    origin = next((url for url in settings.cors_origins if url.startswith("https://")), settings.cors_origins[0])
    headers = {"Cookie": f"{ADMIN_COOKIE}={token}", "Origin": origin, "X-Expected-Principal": f"admin:{actor.id}"}
    endpoint = "/api/v1/backoffice/masters/me/bookings"
    body = dict(master_id=master.id, service_id=service.id, service_ids=[service.id, second.id],
                customer_name="Manual test", customer_phone="+380500000001", customer_email=None,
                customer_comment="fixture", note="fixture", promotion_code=None, status="confirmed",
                start_at=start.isoformat(), end_at=(start + timedelta(minutes=50)).isoformat())
    async with AsyncClient(transport=ASGITransport(app), base_url=origin) as client:
        async def send(**changes):
            return await client.post(endpoint, headers=headers, json={**body, **changes})

        assert (await client.post(endpoint, json=body)).status_code == 401
        for expected in (None, "admin:1"):
            stale = dict(headers)
            if expected:
                stale["X-Expected-Principal"] = expected
            else:
                stale.pop("X-Expected-Principal")
            conflict = await client.post(endpoint, headers=stale, json=body)
            assert conflict.status_code == 409 and conflict.json()["detail"] == "principal_context_changed"
        async with database() as session:
            user = await session.get(AdminUser, actor.id)
            user.security_locked_at = now
            await session.commit()
        assert (await send()).status_code == 401
        async with database() as session:
            user = await session.get(AdminUser, actor.id)
            user.security_locked_at = None
            await session.commit()
        assert (await send(master_id=other.id)).status_code == 403
        assert (await send(service_id=foreign.id, service_ids=[foreign.id])).status_code == 400
        for changes in (dict(status="completed"), dict(promotion_code="PRIVATE"), dict(offer_token="x" * 43),
                        dict(service_ids=[service.id, 2**63]), dict(service_id=2**63, service_ids=None),
                        dict(sms_consent=True), dict(duration_minutes=10), dict(end_at=start.isoformat())):
            assert (await send(**changes)).status_code == 422
        for offset, code in [(-180, 400), (-15, 409), (30, 409), (90, 409)]:
            shifted = start + timedelta(minutes=offset)
            response = await send(start_at=shifted.isoformat(), end_at=(shifted + timedelta(minutes=50)).isoformat())
            assert response.status_code == code, response.text
        async with database() as session:
            assert await session.scalar(select(func.count()).select_from(Booking)) == 0
            assert await session.scalar(select(func.count()).select_from(Customer)) == 0
        attempts = await asyncio.gather(send(), send())
        assert sorted(item.status_code for item in attempts) == [201, 409]
        created = next(item for item in attempts if item.status_code == 201)
        assert "set-cookie" not in created.headers
        data = created.json()
        assert data["status"] == "confirmed" and data["master_id"] == master.id
        assert data["service_ids"] == [service.id, second.id]
        assert data["customer"] is data["customer_email"] is data["customer_id"] is None
        assert datetime.fromisoformat(data["end_at"]) == start + timedelta(minutes=50)
        assert (await client.get(f"{endpoint}/{data['id']}", headers=headers)).json() == data
    async with database() as session:
        booking = (await session.scalars(select(Booking))).one()
        assert booking.source == BookingSource.backoffice and booking.customer_comment == "fixture"
        assert await session.scalar(select(func.count()).select_from(BookingFunnelEvent)) == 0
    for stub in sends:
        stub.assert_not_called()
