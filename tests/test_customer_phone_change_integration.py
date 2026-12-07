"""Real HTTP/JWT and isolated PostgreSQL proof-of-possession regression tests."""
import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, HTTPException
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select

from app.api.v1.routes import customer_activity, customers
from app.core.config import settings
from app.core.database import get_db_session
from app.core.security import decode_token, hash_otp_code
from app.dependencies.auth import get_current_admin_user
from app.models.customer import Customer
from app.models.customer_activity import CustomerActivityAccessToken
from app.models.customer_otp_code import CustomerOtpCode
from app.models.order import Order
from app.services.customer_activity import BROWSER_SESSION_SOURCE, customer_activity_service
from app.services.customer_auth import CustomerAuthService
from tests.test_segments_integration import anyio_backend, database

OLD = "+380501234567"
NEW = "+380501234568"
CODE = "123456"


def http_app(database):
    app = FastAPI()
    app.include_router(customers.public_router, prefix="/customers")
    app.include_router(customers.backoffice_router, prefix="/admin/customers")
    app.include_router(customer_activity.public_router)
    async def db_session():
        async with database() as session:
            yield session
    app.dependency_overrides[get_db_session] = db_session
    app.dependency_overrides[get_current_admin_user] = lambda: SimpleNamespace(id=99, is_superuser=True)
    return app


def bearer(token):
    return {"Authorization": f"Bearer {token}"}


async def seed_owner(database, *, active=True):
    async with database() as session:
        owner = Customer(phone=OLD, name="Owner", is_active=active, phone_verified_at=datetime.now(UTC))
        session.add(owner)
        await session.commit()
        auth = CustomerAuthService()
        return owner.id, auth.issue_access_token(owner), auth.issue_access_token(owner)


async def seed_otp(database, *, phone=NEW, expired=False):
    now = datetime.now(UTC)
    async with database() as session:
        otp = CustomerOtpCode(phone=phone, code_hash=hash_otp_code(phone, CODE), sent_at=now,
                              expires_at=now + timedelta(minutes=-1 if expired else 10))
        session.add(otp)
        await session.commit()
        return otp.id


@pytest.mark.anyio
async def test_customer_deactivation_revokes_tokens_through_reactivation(database):
    owner_id, current, other = await seed_owner(database)
    async with AsyncClient(transport=ASGITransport(app=http_app(database)), base_url="http://test") as client:
        assert (await client.get("/customers/me", headers=bearer(current))).status_code == 200
        response = await client.put(f"/admin/customers/{owner_id}", json={"is_active": False})
        assert response.status_code == 200, response.text
        for token in (current, other):
            assert (await client.get("/customers/me", headers=bearer(token))).status_code == 401
        await seed_otp(database, phone=OLD)
        refused = await client.post("/customers/auth/verify-otp", json={"phone": OLD, "otp_code": CODE})
        assert refused.status_code == 401
        assert "access_token" not in refused.json()

        async with database() as session:
            customer = await session.get(Customer, owner_id)
            assert customer is not None
            assert customer.is_active is False
            assert customer.session_version == 1
            assert customer.retained_access_token_hash is None

        response = await client.put(f"/admin/customers/{owner_id}", json={"is_active": True})
        assert response.status_code == 200, response.text
        assert (await client.get("/customers/me", headers=bearer(current))).status_code == 401
        async with database() as session:
            customer = await session.get(Customer, owner_id)
            fresh = CustomerAuthService().issue_access_token(customer)
        assert (await client.get("/customers/me", headers=bearer(fresh))).status_code == 200


@pytest.mark.anyio
async def test_soft_delete_with_order_history_revokes_customer_tokens(database):
    owner_id, token, _ = await seed_owner(database)
    async with database() as session:
        session.add(Order(customer_id=owner_id, customer_name="Owner", total_amount=Decimal("1.00")))
        await session.commit()

    async with AsyncClient(transport=ASGITransport(app=http_app(database)), base_url="http://test") as client:
        response = await client.delete(f"/admin/customers/{owner_id}")
        assert response.status_code == 204, response.text
        assert (await client.get("/customers/me", headers=bearer(token))).status_code == 401

    async with database() as session:
        customer = await session.get(Customer, owner_id)
        assert customer is not None
        assert customer.is_active is False
        assert customer.session_version == 1
        assert customer.retained_access_token_hash is None


@pytest.mark.anyio
async def test_phone_change_proof_retains_only_current_jwt_and_revokes_old_activity(database, monkeypatch):
    owner_id, current, other = await seed_owner(database)
    assert current != other
    assert decode_token(current)["jti"] != decode_token(other)["jti"]
    sent = []
    async def send(phone, code):
        sent.append((phone, code))
    monkeypatch.setattr(customers.service.sms_service, "send_otp_code", send)
    monkeypatch.setattr("app.services.customer_auth.generate_otp_code", lambda: CODE)
    async with database() as session:
        browser = await customer_activity_service.create_access_token(session, owner_id, source=BROWSER_SESSION_SOURCE,
                                                                      expires_at=datetime.now(UTC)+timedelta(days=1))
        sms = await customer_activity_service.create_access_token(session, owner_id, source="sms",
                                                                  expires_at=datetime.now(UTC)+timedelta(days=1))
        await session.commit()
    async with AsyncClient(transport=ASGITransport(app=http_app(database)), base_url="http://test") as client:
        for token in (current, other):
            assert (await client.get("/customers/me", headers=bearer(token))).status_code == 200
        for payload, expected in (({"phone": NEW}, 422), ({"phone": None}, 422), ({"phone": "+380 (50) 123-45-67"}, 200)):
            assert (await client.patch("/customers/me", headers=bearer(current), json=payload)).status_code == expected
        response = await client.post("/customers/me/phone-change/request-otp", headers=bearer(current), json={"phone": "050 123 45 68"})
        assert response.status_code == 202
        assert sent == [(NEW, CODE)]
        async with database() as session:
            assert (await session.get(Customer, owner_id)).phone == OLD
            assert (await session.get(Customer, owner_id)).session_version == 0
        response = await client.post("/customers/me/phone-change/confirm", headers=bearer(current), json={"phone": NEW, "otp_code": CODE})
        assert response.status_code == 200
        assert response.json()["id"] == owner_id and response.json()["phone"] == NEW
        assert response.json()["phone_verified_at"] is not None
        assert (await client.get("/customers/me", headers=bearer(current))).status_code == 200
        assert (await client.get("/customers/me", headers=bearer(other))).status_code == 401
        for token in (browser, sms):
            assert (await client.get("/customer-activity", headers={"X-Customer-Activity-Token": token})).status_code == 401
        async with database() as session:
            owner = await session.get(Customer, owner_id)
            assert owner.session_version == 1
            assert owner.is_active is True
            fresh = await customer_activity_service.create_access_token(session, owner_id, source="sms",
                                                                        expires_at=datetime.now(UTC)+timedelta(days=1))
            await session.commit()
            versions = list((await session.scalars(select(CustomerActivityAccessToken.session_version))).all())
            assert sorted(versions) == [0, 0, 1]
            assert await session.scalar(select(func.count()).select_from(Customer)) == 1
        assert (await client.get("/customer-activity", headers={"X-Customer-Activity-Token": fresh})).status_code == 200
        # A later administrative change invalidates even the explicitly retained JWT.
        response = await client.put(f"/admin/customers/{owner_id}", json={"phone": "+380501234569"})
        assert response.status_code == 200 and response.json()["phone_verified_at"] is None
        assert (await client.get("/customers/me", headers=bearer(current))).status_code == 401
        assert (await client.get("/customer-activity", headers={"X-Customer-Activity-Token": fresh})).status_code == 401
        async with database() as session:
            assert (await session.get(Customer, owner_id)).session_version == 2


@pytest.mark.anyio
async def test_deactivation_invalidates_otp_and_existing_customer_tokens(database):
    owner_id, current, other = await seed_owner(database)
    await seed_otp(database, phone=OLD)
    async with AsyncClient(transport=ASGITransport(app=http_app(database)), base_url="http://test") as client:
        response = await client.put(f"/admin/customers/{owner_id}", json={"is_active": False})
        assert response.status_code == 200, response.text

        for token in (current, other):
            assert (await client.get("/customers/me", headers=bearer(token))).status_code == 401

        refused = await client.post("/customers/auth/verify-otp", json={"phone": OLD, "otp_code": CODE})
        assert refused.status_code == 400
        assert "access_token" not in refused.json()

        async with database() as session:
            customer = await session.get(Customer, owner_id)
            otp = await session.scalar(select(CustomerOtpCode).where(CustomerOtpCode.phone == OLD))
            assert customer is not None and customer.is_active is False
            assert customer.session_version == 1
            assert customer.retained_access_token_hash is None
            assert otp is not None and otp.verified_at is not None

        response = await client.put(f"/admin/customers/{owner_id}", json={"is_active": True})
        assert response.status_code == 200, response.text
        assert (await client.get("/customers/me", headers=bearer(current))).status_code == 401
        async with database() as session:
            customer = await session.get(Customer, owner_id)
            fresh = CustomerAuthService().issue_access_token(customer)
        assert (await client.get("/customers/me", headers=bearer(fresh))).status_code == 200


@pytest.mark.anyio
async def test_deactivation_and_reactivation_consume_preexisting_alias_otp(database):
    owner_id, _, _ = await seed_owner(database)
    alias_phone = "+0501234567"
    await seed_otp(database, phone=alias_phone)

    async with AsyncClient(transport=ASGITransport(app=http_app(database)), base_url="http://test") as client:
        deactivated = await client.put(f"/admin/customers/{owner_id}", json={"is_active": False})
        assert deactivated.status_code == 200, deactivated.text
        reactivated = await client.put(f"/admin/customers/{owner_id}", json={"is_active": True})
        assert reactivated.status_code == 200, reactivated.text

        refused = await client.post(
            "/customers/auth/verify-otp", json={"phone": alias_phone, "otp_code": CODE},
        )
        assert refused.status_code == 400
        assert "access_token" not in refused.json()

    async with database() as session:
        otp = await session.scalar(select(CustomerOtpCode).where(CustomerOtpCode.phone == alias_phone))
        assert otp is not None and otp.verified_at is not None


@pytest.mark.anyio
async def test_inactive_customer_otp_request_is_not_delivered_or_reusable(database, monkeypatch):
    owner_id, _, _ = await seed_owner(database)
    async with database() as session:
        customer = await session.get(Customer, owner_id)
        customer.is_active = False
        await session.commit()

    service = CustomerAuthService()

    async def unexpected_send(*args, **kwargs):
        raise AssertionError("Inactive customer OTP must not be sent")

    monkeypatch.setattr(service.sms_service, "send_otp_code", unexpected_send)
    async with database() as session:
        await service.request_otp(session, OLD)
        otp = await session.scalar(select(CustomerOtpCode).where(CustomerOtpCode.phone == OLD))
        assert otp is not None and otp.verified_at is not None

    async with database() as session:
        customer = await session.get(Customer, owner_id)
        customer.is_active = True
        await session.commit()
    async with database() as session:
        with pytest.raises(HTTPException) as exc_info:
            await service.verify_otp(session, OLD, "000000")
        assert exc_info.value.status_code == 400


@pytest.mark.anyio
async def test_concurrent_otp_request_and_deactivation_leave_no_live_challenge(database, monkeypatch):
    owner_id, _, _ = await seed_owner(database)
    service = CustomerAuthService()

    async def no_op_send(*args, **kwargs):
        return None

    monkeypatch.setattr(service.sms_service, "send_otp_code", no_op_send)

    async def request_otp():
        async with database() as session:
            await service.request_otp(session, "+0501234567")

    async def deactivate():
        async with database() as session:
            customer = await session.get(Customer, owner_id)
            await service.update_customer(session, customer, {"is_active": False})

    await asyncio.wait_for(asyncio.gather(request_otp(), deactivate()), timeout=10)

    async with database() as session:
        customer = await session.get(Customer, owner_id)
        otp = await session.scalar(
            select(CustomerOtpCode).where(CustomerOtpCode.phone == "+0501234567")
        )
        assert customer is not None and customer.is_active is False
        assert otp is not None and otp.verified_at is not None
        with pytest.raises(HTTPException) as exc_info:
            await service.verify_otp(session, "+0501234567", "000000")
        assert exc_info.value.status_code == 400


@pytest.mark.anyio
async def test_phone_change_consumes_pending_old_and_target_phone_otps(database):
    owner_id, current, _ = await seed_owner(database)
    await seed_otp(database, phone=OLD)
    await seed_otp(database, phone=NEW)

    service = CustomerAuthService()
    async with database() as session:
        customer = await session.get(Customer, owner_id)
        changed = await service.confirm_phone_change(session, customer, NEW, CODE, current)
        assert changed.phone == NEW

    async with database() as session:
        records = list((await session.scalars(
            select(CustomerOtpCode).where(CustomerOtpCode.phone.in_([OLD, NEW]))
        )).all())
        assert len(records) == 2
        assert all(record.verified_at is not None for record in records)
        with pytest.raises(HTTPException) as exc_info:
            await service.verify_otp(session, OLD, CODE)
        assert exc_info.value.status_code == 400


@pytest.mark.anyio
async def test_default_active_customer_creation_preserves_pending_otp(database):
    phone = "+380501234571"
    await seed_otp(database, phone=phone)
    service = CustomerAuthService()
    async with database() as session:
        customer = await service.create_customer(session, {"phone": phone})
        assert customer.is_active is True

    async with database() as session:
        otp = await session.scalar(select(CustomerOtpCode).where(CustomerOtpCode.phone == phone))
        assert otp is not None and otp.verified_at is None


@pytest.mark.anyio
async def test_soft_delete_with_order_history_revokes_customer_access_tokens(database):
    owner_id, token, _ = await seed_owner(database)
    async with database() as session:
        session.add(Order(customer_id=owner_id, customer_name="Owner", total_amount=Decimal("1.00")))
        activity_token = await customer_activity_service.create_access_token(
            session,
            owner_id,
            source="sms",
            expires_at=datetime.now(UTC) + timedelta(days=1),
        )
        await session.commit()

    async with AsyncClient(transport=ASGITransport(app=http_app(database)), base_url="http://test") as client:
        response = await client.delete(f"/admin/customers/{owner_id}")
        assert response.status_code == 204, response.text
        assert (await client.get("/customers/me", headers=bearer(token))).status_code == 401
        assert (
            await client.get("/customer-activity", headers={"X-Customer-Activity-Token": activity_token})
        ).status_code == 401

    async with database() as session:
        customer = await session.get(Customer, owner_id)
        assert customer is not None and customer.is_active is False
        assert customer.session_version == 1
        assert customer.retained_access_token_hash is None


@pytest.mark.anyio
async def test_otp_verification_waits_for_customer_deactivation(database, monkeypatch):
    owner_id, _, _ = await seed_owner(database)
    await seed_otp(database, phone=OLD)
    deactivate_session = database()
    customer = await deactivate_session.get(Customer, owner_id, with_for_update=True)
    assert customer is not None
    customer.is_active = False
    customer.session_version += 1
    await deactivate_session.flush()

    service = CustomerAuthService()
    reached_customer_lock = asyncio.Event()
    lock_phone = service._lock_phone_identity

    async def signal_before_customer_lookup(session, phone):
        await lock_phone(session, phone)
        reached_customer_lock.set()

    monkeypatch.setattr(service, "_lock_phone_identity", signal_before_customer_lookup)

    async def verify_otp():
        async with database() as session:
            return await service.verify_otp(session, OLD, CODE)

    verification = asyncio.create_task(verify_otp())
    try:
        await asyncio.wait_for(reached_customer_lock.wait(), timeout=5)
        await asyncio.sleep(0.05)
        assert not verification.done()
        await deactivate_session.commit()
        with pytest.raises(HTTPException) as exc_info:
            await verification
        assert exc_info.value.status_code == 401
    finally:
        if not verification.done():
            verification.cancel()
            await asyncio.gather(verification, return_exceptions=True)
        await deactivate_session.close()


@pytest.mark.anyio
async def test_occupied_alias_never_merges_accounts_or_consumes_otp(database, monkeypatch):
    owner_id, token, _ = await seed_owner(database)
    otp_id = await seed_otp(database)
    async with database() as session:
        alias = Customer(phone="+0501234568", name="Other person")
        session.add(alias)
        await session.commit()
        alias_id = alias.id
    async def never_send(*args):
        raise AssertionError("An occupied alias must not send a challenge")
    monkeypatch.setattr(customers.service.sms_service, "send_otp_code", never_send)
    async with AsyncClient(transport=ASGITransport(app=http_app(database)), base_url="http://test") as client:
        assert (await client.post("/customers/me/phone-change/request-otp", headers=bearer(token), json={"phone": NEW})).status_code == 409
        assert (await client.post("/customers/me/phone-change/confirm", headers=bearer(token), json={"phone": NEW, "otp_code": CODE})).status_code == 409
    async with database() as session:
        assert (await session.get(Customer, owner_id)).phone == OLD
        assert (await session.get(Customer, alias_id)).phone == "+0501234568"
        otp = await session.get(CustomerOtpCode, otp_id)
        assert otp.attempts_count == 0 and otp.verified_at is None
        assert await session.scalar(select(func.count()).select_from(Customer)) == 2


@pytest.mark.anyio
@pytest.mark.parametrize("expired", [False, True])
async def test_wrong_or_expired_otp_does_not_change_phone(database, expired):
    owner_id, token, _ = await seed_owner(database)
    otp_id = await seed_otp(database, expired=expired)
    async with AsyncClient(transport=ASGITransport(app=http_app(database)), base_url="http://test") as client:
        response = await client.post("/customers/me/phone-change/confirm", headers=bearer(token), json={"phone": NEW, "otp_code": CODE if expired else "000000"})
        assert response.status_code == 400
    async with database() as session:
        owner = await session.get(Customer, owner_id)
        assert owner.phone == OLD and owner.session_version == 0
        otp = await session.get(CustomerOtpCode, otp_id)
        assert otp.verified_at is None
        assert otp.attempts_count == (0 if expired else 1)


@pytest.mark.anyio
async def test_phone_change_daily_attempt_budget_is_durable(database, monkeypatch):
    owner_id, token, _ = await seed_owner(database)
    otp_id = await seed_otp(database)
    monkeypatch.setattr(settings, "otp_max_verify_attempts_per_day", 2)
    async with AsyncClient(transport=ASGITransport(app=http_app(database)), base_url="http://test") as client:
        for code, expected in (("000000", 400), ("000000", 400), (CODE, 429)):
            response = await client.post("/customers/me/phone-change/confirm", headers=bearer(token), json={"phone": NEW, "otp_code": code})
            assert response.status_code == expected
    async with database() as session:
        otp = await session.get(CustomerOtpCode, otp_id)
        assert otp.attempts_count == 2 and otp.verified_at is None
        assert (await session.get(Customer, owner_id)).phone == OLD


@pytest.mark.anyio
async def test_parallel_confirmation_consumes_one_challenge_once(database):
    owner_id, token, _ = await seed_owner(database)
    otp_id = await seed_otp(database)
    async with AsyncClient(transport=ASGITransport(app=http_app(database)), base_url="http://test") as client:
        async def confirm():
            return await client.post("/customers/me/phone-change/confirm", headers=bearer(token), json={"phone": NEW, "otp_code": CODE})
        responses = await asyncio.wait_for(asyncio.gather(confirm(), confirm()), timeout=20)
        assert sorted(response.status_code for response in responses) == [200, 409]
        replay = await confirm()
        assert replay.status_code == 409
    async with database() as session:
        owner = await session.get(Customer, owner_id)
        otp = await session.get(CustomerOtpCode, otp_id)
        assert owner.phone == NEW and owner.session_version == 1
        assert otp.attempts_count == 1 and otp.verified_at is not None
        assert await session.scalar(select(func.count()).select_from(Customer)) == 1


@pytest.mark.anyio
async def test_old_phone_login_cannot_upgrade_its_jwt_during_post_commit_refresh(database, monkeypatch):
    owner_id, retained, _ = await seed_owner(database)
    await seed_otp(database, phone=OLD)
    await seed_otp(database, phone=NEW)
    committed = asyncio.Event()
    resume = asyncio.Event()
    async with database() as session:
        real_refresh = session.refresh
        async def paused_refresh(instance, *args, **kwargs):
            committed.set()
            await asyncio.wait_for(resume.wait(), 10)
            return await real_refresh(instance, *args, **kwargs)
        monkeypatch.setattr(session, "refresh", paused_refresh)
        task = asyncio.create_task(CustomerAuthService().verify_otp(session, OLD, CODE))
        try:
            await asyncio.wait_for(committed.wait(), 10)
            async with AsyncClient(transport=ASGITransport(app=http_app(database)), base_url="http://test") as client:
                changed = await client.post("/customers/me/phone-change/confirm", headers=bearer(retained),
                                            json={"phone": NEW, "otp_code": CODE})
                assert changed.status_code == 200
                resume.set()
                login = await asyncio.wait_for(task, 10)
                assert decode_token(login.access_token)["customer_session_version"] == 0
                assert (await client.get("/customers/me", headers=bearer(login.access_token))).status_code == 401
                assert (await client.get("/customers/me", headers=bearer(retained))).status_code == 200
        finally:
            resume.set()
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)


@pytest.mark.anyio
async def test_deferred_booking_browser_cookie_cannot_adopt_changed_phone_generation(database, monkeypatch):
    from fastapi import Response
    from app.api.v1.routes import bookings
    from app.models.booking import Booking, Master, BarberService
    owner_id, retained, _ = await seed_owner(database)
    await seed_otp(database)
    async with database() as session:
        master = Master(full_name="Synthetic capability master")
        session.add(master)
        await session.flush()
        service = BarberService(master_id=master.id, name="Synthetic capability service", duration_minutes=30, price=100)
        session.add(service)
        await session.flush()
        start = datetime.now(UTC)+timedelta(days=1)
        booking = Booking(master_id=master.id, service_id=service.id, customer_id=owner_id, customer_phone=OLD,
                          customer_name="Owner", start_at=start, end_at=start+timedelta(minutes=30))
        session.add(booking)
        await session.commit()
        booking_id = booking.id
    monkeypatch.setattr(bookings, "AsyncSessionLocal", database)
    # The booking has committed; its independent cookie issuance is deferred.
    async with AsyncClient(transport=ASGITransport(app=http_app(database)), base_url="http://test") as client:
        assert (await client.post("/customers/me/phone-change/confirm", headers=bearer(retained),
                                  json={"phone": NEW, "otp_code": CODE})).status_code == 200
    response = Response()
    assert await bookings.set_booking_browser_session(response, customer_id=owner_id, booking_id=booking_id) is False
    assert "set-cookie" not in response.headers
    async with database() as session:
        assert await session.scalar(select(func.count()).select_from(CustomerActivityAccessToken)) == 0
        assert (await session.get(Customer, owner_id)).phone == NEW
