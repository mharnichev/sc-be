"""Registration and backoffice security contracts against a migrated disposable database."""

import asyncio
import logging
import os
import re
from datetime import UTC, date, datetime, timedelta
from hmac import digest
from io import BytesIO
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from PIL import Image
from sqlalchemy import select, text, update
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

from app.api.v1.router import api_router
from app.api.v1.routes import shop_balance
from app.api.v1.routes import master_registration
from app.core.config import settings
from app.core.database import AsyncSessionLocal, engine
from app.core.security import get_password_hash
from app.core.shop_request_size import ShopRequestSizeMiddleware
from app.models.admin_user import AdminUser
from app.models.booking import BarberService, Booking, Master
from app.models.customer import Customer
from app.models.master_registration import MasterRegistration
from app.models.order import Order
from app.models.shop_ingress_limits import ShopIngressAdmission
from app.services import auth as auth_service, sales_access
from app.services.shop_ingress_limits import ingress_engine

BO = "/api/v1/backoffice"
REGISTRATION = "/api/v1/public/master-registrations"
PASSWORD = "  !мій довший пароль  "


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
async def client_factory():
    # The caller creates and migrates the DB and owns all its data.
    if os.getenv("MASTER_REGISTRATION_TEST_DATABASE") != settings.postgres_db:
        pytest.skip("Set MASTER_REGISTRATION_TEST_DATABASE to the disposable migrated database name")
    assert settings.app_env == "test"
    assert settings.postgres_host in {"127.0.0.1", "localhost", "::1"}
    assert "test" in settings.postgres_db

    # Do not reuse pooled connections from another asyncio loop.
    await engine.dispose(close=False)
    await ingress_engine.dispose(close=False)

    def make(peer="192.0.2.25", headers=None):
        app = FastAPI()
        app.include_router(api_router, prefix="/api/v1")
        app.add_middleware(ShopRequestSizeMiddleware)
        app = ProxyHeadersMiddleware(app, trusted_hosts="127.0.0.1")
        transport = httpx.ASGITransport(app=app, client=(peer, 50000))
        base_url = next((origin for origin in settings.cors_origins if origin.startswith("https://")), settings.cors_origins[0])
        return httpx.AsyncClient(transport=transport, base_url=base_url, headers=headers)

    yield make
    await engine.dispose()
    await ingress_engine.dispose()


@pytest.fixture(scope="module")
def password_hash():
    return get_password_hash(PASSWORD)


@pytest.fixture
async def accounts(client_factory, password_hash):
    suffix = uuid4().hex
    async with AsyncSessionLocal() as session:
        actors = SimpleNamespace(
            admin=AdminUser(email=f"admin-{suffix}@example.com", is_superuser=True, hashed_password=password_hash),
            staff=AdminUser(email=f"staff-{suffix}@example.com", can_manage_shipments=True, hashed_password=password_hash),
            barber=AdminUser(email=f"barber-{suffix}@example.com", hashed_password=password_hash),
            seller=AdminUser(email=f"seller-{suffix}@example.com", can_record_sales=True,
                             can_accept_qr_payments=True, hashed_password=password_hash),
            inactive=AdminUser(email=f"inactive-{suffix}@example.com", is_active=False, hashed_password=password_hash),
        )
        session.add_all(vars(actors).values())
        await session.flush()
        master = Master(full_name="Linked Barber", admin_user_id=actors.barber.id, is_active=False)
        seller_master = Master(full_name="Linked Seller", admin_user_id=actors.seller.id)
        own_order = Order(customer_name="POS Customer", total_amount=100, channel="backoffice_pos",
                          created_by_user_id=actors.seller.id)
        foreign_order = Order(customer_name="Other Customer", total_amount=100, channel="backoffice_pos",
                              created_by_user_id=actors.admin.id)
        session.add_all([master, seller_master, own_order, foreign_order])
        await session.commit()
        return actors, master.id, seller_master.id, own_order.id, foreign_order.id


async def login(client, email, password=PASSWORD):
    origin = str(client.base_url).rstrip("/")
    return await client.post(
        f"{BO}/auth/session",
        json={"username": email, "password": password},
        headers={"Origin": origin},
    )


def bearer(user):
    token = auth_service.AuthService().issue_access_token(user)
    return {"Authorization": "Bearer " + token}


def profile(email):
    return {
        "first_name": " Олексій ", "last_name": "Д’Артаньян-Шевченко",
        "first_name_en": "Jean Luc", "last_name_en": "O'Neill-Smith",
        "phone": "067 123-45-67", "description": "Рядок 1\r\nРядок 2",
        "start_date": date.today().isoformat(),
        "password": PASSWORD, "email": email,
    }


def photo():
    image = Image.new("RGB", (50, 70), "red")
    exif = Image.Exif()
    exif[274] = 6
    exif[305] = "private original metadata"
    stream = BytesIO()
    image.save(stream, "JPEG", exif=exif)
    return ("portrait.jpg", stream.getvalue(), "image/jpeg")


@pytest.fixture
def mailbox(monkeypatch):
    messages = []
    monkeypatch.setattr(settings, "email_notifications_enabled", True)
    monkeypatch.setattr(settings, "smtp_from_email", "smtp@example.com")
    monkeypatch.setattr(settings, "smtp_host", "smtp.example.com")
    monkeypatch.setattr(master_registration.email_notification_service, "_send_message", messages.append)
    return messages


def message_code(message):
    plain = message.get_body(preferencelist=("plain",))
    html = message.get_body(preferencelist=("html",))
    assert plain is not None and html is not None
    code = re.search(r"(?<![0-9])[0-9]{6}(?![0-9])", plain.get_content()).group()
    logo, = [part for part in message.walk() if part.get_content_type() == "image/png"]
    assert logo.get_content_disposition() == "inline"
    assert f'cid:{logo["Content-ID"].strip("<>")}' in html.get_content()
    assert code in html.get_content()
    return code


def verification_url(response):
    assert response.status_code == 202, response.text
    payload = response.json()
    assert payload.keys() == {"status", "verification_id"}
    assert payload["status"] == "email_verification_required"
    assert re.fullmatch(r"[A-Za-z0-9_-]{43}", payload["verification_id"])
    return f"{REGISTRATION}/email-verifications/{payload['verification_id']}"


async def age_send_limit(verification_id):
    key = master_registration.verification_key(verification_id)
    source_key = digest(settings.secret_key.encode(), f"registration:handle-send:{key}".encode(), "sha256").hex()
    async with AsyncSessionLocal() as session:
        await session.execute(update(ShopIngressAdmission).where(
            ShopIngressAdmission.source_key == source_key,
        ).values(admitted_at=text("clock_timestamp() - interval '61 seconds'")))
        await session.commit()


@pytest.mark.anyio
async def test_registration_workflow_races_and_preserves_password(client_factory, accounts, tmp_path, monkeypatch, mailbox):
    actors, *_ = accounts
    admin = bearer(actors.admin)
    monkeypatch.setattr(settings, "upload_dir", str(tmp_path))
    email = f"applicant-{uuid4().hex}@example.com"
    payload = profile(email.upper())
    password = " A" + "ф" * 34 + "B "
    payload["password"] = password
    async with client_factory("192.0.2.31") as first, client_factory("192.0.2.32") as second:
        submitted = await first.post(REGISTRATION, data=payload, files={"photo": photo()})
        first_url = verification_url(submitted)
        duplicate = await second.post(REGISTRATION, data=payload, files={"photo": photo()})
        second_url = verification_url(duplicate)
        assert first_url != second_url
        assert [str(message["To"]) for message in mailbox] == [email, email]
        assert email not in submitted.text
        assert message_code(mailbox[0]) not in submitted.text
        async with AsyncSessionLocal() as session:
            candidate = await session.scalar(select(MasterRegistration).where(
                MasterRegistration.token_digest == master_registration.verification_key(submitted.json()["verification_id"])
            ))
            assert candidate.verified_at is None
            assert candidate.code_digest != message_code(mailbox[0])
            registration = f"{BO}/master-registrations/{candidate.id}"

        listed = await first.get(f"{BO}/master-registrations", headers=admin)
        assert all(item["email"] != email for item in listed.json())
        assert (await first.get(registration, headers=admin)).status_code == 404
        assert (await first.get(registration + "/photo/photo", headers=admin)).status_code == 404
        assert (await first.post(registration + "/approve", headers=admin)).status_code == 404

        replies = await asyncio.gather(
            first.post(first_url + "/confirm", json={"code": message_code(mailbox[0])}),
            second.post(second_url + "/confirm", json={"code": message_code(mailbox[1])}),
        )
        assert [(reply.status_code, reply.json()) for reply in replies] == [(200, {"status": "pending"})] * 2
        assert (await second.post(first_url + "/confirm", json={"code": message_code(mailbox[0])})).status_code == 200
        listed = await first.get(f"{BO}/master-registrations", headers=admin)
        entries = [item for item in listed.json() if item["email"] == email]
        assert len(entries) == 1
        preview = entries[0]
        assert preview["first_name"] == "Олексій"
        assert preview["phone"] == "+380671234567"
        assert preview["description"] == "Рядок 1\nРядок 2"
        assert {"services", "schedule"}.isdisjoint(preview)
        registration = f"{BO}/master-registrations/{preview['id']}"
        staff = bearer(actors.staff)
        barber = bearer(actors.barber)
        staff_list = await first.get(f"{BO}/master-registrations", headers=staff)
        assert staff_list.status_code == 200
        assert any(item["id"] == preview["id"] for item in staff_list.json())
        assert (await first.get(registration, headers=staff)).status_code == 200
        assert (await first.delete(registration, headers=staff)).status_code == 403
        assert (await first.get(f"{BO}/master-registrations", headers=barber)).status_code == 403
        assert (await first.get(registration + "/photo/photo", headers=barber)).status_code == 403
        assert (await first.post(registration + "/approve", headers=barber)).status_code == 403
        portrait = await first.get(registration + "/photo/photo", headers=staff)
        assert portrait.status_code == 200
        with Image.open(BytesIO(portrait.content)) as image:
            assert (image.format, image.size, len(image.getexif())) == ("WEBP", (70, 50), 0)

        already_pending = await first.post(REGISTRATION, data=payload, files={"photo": photo()})
        verification_url(already_pending)
        assert len(mailbox) == 2

        approvals = await asyncio.gather(*(
            first.post(registration + "/approve", headers=staff),
            second.post(registration + "/approve", headers=admin),
        ))
        assert [response.status_code for response in approvals] == [200, 200]
        assert approvals[0].json() == approvals[1].json()
        assert (await login(first, email.upper(), password)).status_code == 200
        assert (await login(first, email, password.strip())).status_code == 401
        assert (await login(first, email, password + "!")).status_code == 401


@pytest.mark.anyio
async def test_validation_does_not_echo_profile_or_secrets(client_factory):
    email = f"validation-{uuid4().hex}@example.com"
    async with client_factory("192.0.2.42") as client:
        payload = profile(email)
        for invalid in ("invalid", f"Name <{email}>"):
            bad_email = await client.post(REGISTRATION, data={**payload, "email": invalid}, files={"photo": photo()})
            assert bad_email.status_code == 422
            assert bad_email.json()["detail"][0]["loc"] == ["body", "email"]
        unexpected = await client.post(REGISTRATION, data={**payload, "invite_token": "private-token"},
                                       files={"photo": photo()})
        assert unexpected.status_code == 422
        assert unexpected.json()["detail"] == [{"loc": ["body", "form"], "type": "unexpected_field"}]
        payload.update(first_name_en="MixedКирилиця", phone="abc0671234567", start_date="2026-02-30",
                       description="<script>unsafe</script>", last_name="private\u202evalue")
        response = await client.post(REGISTRATION, data=payload, files={"photo": photo()})
        assert response.status_code == 422, response.text
        assert {issue["loc"][-1] for issue in response.json()["detail"]} == {
            "first_name_en", "phone", "start_date", "description", "last_name",
        }
        assert PASSWORD not in response.text
        assert email not in response.text
        assert "unsafe" not in response.text
        valid = profile(email)
        bogus = await client.post(REGISTRATION, data=valid,
                                  files={"photo": ("portrait.jpg", b"<svg>bad</svg>", "image/jpeg")})
        assert bogus.status_code == 422
        assert bogus.json()["detail"][0]["loc"] == ["body", "photo"]
        for _ in range(3):
            assert (await client.post(REGISTRATION, data=payload, files={"photo": photo()})).status_code == 422
        assert (await client.post(REGISTRATION, data={**valid, "password": "invalid"},
                                  files={"photo": photo()})).status_code == 422


@pytest.mark.anyio
async def test_registration_email_budget_ignores_invalid_payload_and_leaves_capacity_for_another_source(
    client_factory, mailbox,
):
    email = f"email-budget-{uuid4().hex}@example.com"
    async with client_factory("192.0.2.47") as source, client_factory("192.0.2.48") as other:
        for _ in range(5):
            invalid = await source.post(REGISTRATION, data={**profile(email), "password": "invalid"},
                                        files={"photo": photo()})
            assert invalid.status_code == 422
        for _ in range(3):
            verification_url(await source.post(REGISTRATION, data=profile(email), files={"photo": photo()}))
        limited = await source.post(REGISTRATION, data=profile(email), files={"photo": photo()})
        assert limited.status_code == 429
        assert 1 <= int(limited.headers["Retry-After"]) <= 900
        verification_url(await other.post(REGISTRATION, data=profile(email), files={"photo": photo()}))
        assert len(mailbox) == 4


@pytest.mark.anyio
async def test_unconfigured_registration_email_fails_uniformly(client_factory, accounts, monkeypatch, mailbox):
    actors, *_ = accounts
    monkeypatch.setattr(settings, "smtp_host", None)
    async with client_factory("192.0.2.49") as client:
        for email in (actors.admin.email, f"unconfigured-{uuid4().hex}@example.com"):
            result = await client.post(REGISTRATION, data=profile(email), files={"photo": photo()})
            assert result.status_code == 503
            assert result.json() == {"detail": "Verification email is temporarily unavailable"}
    assert not mailbox


@pytest.mark.anyio
async def test_resend_rotates_code_and_existing_account_has_same_contract(client_factory, accounts, mailbox):
    actors, *_ = accounts
    async with client_factory("192.0.2.44") as client:
        email = f"resend-{uuid4().hex}@example.com"
        real = await client.post(REGISTRATION, data=profile(email), files={"photo": photo()})
        shadow = await client.post(REGISTRATION, data=profile(actors.staff.email), files={"photo": photo()})
        real_url, shadow_url = verification_url(real), verification_url(shadow)
        assert len(mailbox) == 1
        old_code = message_code(mailbox[0])
        real_key = master_registration.verification_key(real.json()["verification_id"])
        async with AsyncSessionLocal() as session:
            await session.execute(update(MasterRegistration).where(MasterRegistration.token_digest == real_key)
                                  .values(code_expires_at=text("clock_timestamp() - interval '1 second'")))
            await session.commit()
        assert (await client.post(real_url + "/confirm", json={"code": old_code})).status_code == 422
        for result, url in ((real, real_url), (shadow, shadow_url)):
            limited = await client.post(url + "/resend")
            assert limited.status_code == 429
            assert 1 <= int(limited.headers["Retry-After"]) <= 60
            await age_send_limit(result.json()["verification_id"])
            assert (await client.post(url + "/resend")).status_code == 204
        assert len(mailbox) == 2
        new_code = message_code(mailbox[1])
        assert old_code != new_code
        for url in (real_url, shadow_url):
            wrong = await client.post(url + "/confirm", json={"code": old_code})
            assert wrong.status_code == 422
            assert old_code not in wrong.text
            assert wrong.json()["detail"][0]["loc"] == ["body", "code"]
        assert (await client.post(real_url + "/confirm", json={"code": new_code})).status_code == 200

        shadow_key = master_registration.verification_key(shadow.json()["verification_id"])
        async with AsyncSessionLocal() as session:
            await session.execute(update(MasterRegistration).where(MasterRegistration.token_digest == shadow_key)
                                  .values(expires_at=text("clock_timestamp() - interval '1 second'")))
            await session.commit()
        assert (await client.post(shadow_url + "/confirm", json={"code": new_code})).status_code == 410
        assert (await client.post(shadow_url + "/resend")).status_code == 410
        verification_url(await client.post(
            REGISTRATION, data=profile(f"cleanup-{uuid4().hex}@example.com"), files={"photo": photo()},
        ))
        assert (await client.post(shadow_url + "/resend")).status_code == 410
        async with AsyncSessionLocal() as session:
            expired = await session.scalar(select(MasterRegistration).where(MasterRegistration.token_digest == shadow_key))
            assert expired.email == ""
            assert expired.profile is None


@pytest.mark.anyio
async def test_confirmation_attempts_are_shared_and_cors_exposes_retry_after(client_factory, mailbox):
    from app.main import app

    email = f"verify-limit-{uuid4().hex}@example.com"
    async with client_factory("192.0.2.45") as client:
        result = await client.post(REGISTRATION, data=profile(email), files={"photo": photo()})
        url = verification_url(result)
        code = message_code(mailbox[0])
        wrong = str((int(code) + 1) % 1_000_000).zfill(6)
        malformed = await client.post(url + "/confirm", content=b'{"code": "private-code"')
        assert malformed.status_code == 422
        assert "private-code" not in malformed.text
        ambiguous = await client.post(url + "/confirm", content=f'{{"code":"{wrong}","code":"{code}"}}')
        assert ambiguous.status_code == 422
        assert code not in ambiguous.text
        for _ in range(5):
            assert (await client.post(url + "/confirm", json={"code": wrong})).status_code == 422
    transport = httpx.ASGITransport(app=app, client=("192.0.2.46", 50000))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as other:
        limited = await other.post(url + "/confirm", json={"code": code}, headers={"Origin": settings.cors_origins[0]})
    assert limited.status_code == 429
    assert 1 <= int(limited.headers["Retry-After"]) <= 900
    assert "retry-after" in limited.headers["Access-Control-Expose-Headers"].lower()


@pytest.mark.anyio
async def test_source_admission_precedes_body_consumption_and_uses_trusted_proxy(client_factory):
    async with client_factory("203.0.113.51") as first, client_factory("203.0.113.51") as second:
        responses = await asyncio.gather(*(
            (first if i % 2 else second).post(REGISTRATION, headers={"X-Forwarded-For": f"198.51.100.{i + 1}"})
            for i in range(15)
        ))
        assert sorted(response.status_code for response in responses) == [415] * 12 + [429] * 3

        async def unreadable_body():
            pytest.fail("Rate-limited registration tried to consume the request body")
            yield b""

        limited = await second.post(REGISTRATION, content=unreadable_body())
        assert limited.status_code == 429
        assert 1 <= int(limited.headers["Retry-After"]) <= 60
    async with client_factory("127.0.0.1", {"X-Forwarded-For": "203.0.113.51"}) as trusted:
        assert (await trusted.post(REGISTRATION)).status_code == 429
    async with client_factory("127.0.0.1", {"X-Forwarded-For": "203.0.113.52"}) as trusted:
        assert (await trusted.post(REGISTRATION)).status_code == 415


@pytest.mark.anyio
async def test_login_failure_paths_and_shared_pair_bucket(client_factory, accounts, monkeypatch):
    actors, *_ = accounts
    seen = []
    verify = auth_service.verify_password

    def record(password, hash_value):
        seen.append(hash_value)
        return verify(password, hash_value)

    monkeypatch.setattr(auth_service, "verify_password", record)
    async with client_factory("198.51.100.61") as first, client_factory("198.51.100.61") as second:
        replies = [
            await login(first, f"missing-{uuid4().hex}@example.com", "wrong"),
            await login(first, actors.admin.email, "wrong"),
            await login(second, actors.inactive.email),
        ]
        assert {(reply.status_code, reply.text) for reply in replies} == {
            (401, '{"detail":"Incorrect email or password"}'),
        }
        assert seen == [auth_service.DUMMY_PASSWORD_HASH, actors.admin.hashed_password, actors.inactive.hashed_password]
        for i in range(4):
            reply = await login(first if i % 2 else second, " " + actors.admin.email.upper() + " ", "wrong")
            assert reply.status_code == 401
        limited = await login(second, actors.admin.email)
        assert limited.status_code == 429
        assert 1 <= int(limited.headers["Retry-After"]) <= 60
    async with client_factory("198.51.100.62") as other:
        assert (await login(other, actors.admin.email)).status_code == 200
    async with AsyncSessionLocal() as session:
        keys = (await session.scalars(select(ShopIngressAdmission.source_key).where(
            ShopIngressAdmission.action == "backoffice_auth"
        ))).all()
        assert keys and all(len(key) == 64 and int(key, 16) >= 0 for key in keys)


@pytest.mark.anyio
@pytest.mark.parametrize("login_enabled", [None, True, False])
async def test_inactive_master_login_is_independent_from_booking(client_factory, accounts, login_enabled):
    actors, *_ = accounts
    email = f"new-barber-{uuid4().hex}@example.com"
    payload = {"full_name": "New Barber", "email": email, "password": PASSWORD, "is_active": False}
    if login_enabled is not None:
        payload["login_enabled"] = login_enabled
    async with client_factory() as client:
        admin = bearer(actors.admin)
        created = await client.post(
            f"{BO}/masters",
            headers=admin,
            json=payload,
        )
        assert created.status_code == 201
        master = created.json()
        assert master["is_active"] is False
        assert master["login_enabled"] is (login_enabled is not False)
        public = await client.get("/api/v1/public/masters")
        assert public.status_code == 200
        assert master["id"] not in {item["id"] for item in public.json()}

        logged_in = await login(client, email)
        if login_enabled is False:
            assert logged_in.status_code == 401
            return
        assert logged_in.status_code == 200
        async with AsyncSessionLocal() as session:
            service = BarberService(master_id=master["id"], name="Test cut", duration_minutes=45, price=500)
            session.add(service)
            await session.flush()
            service_id = service.id
            await session.commit()

        updated = await client.patch(
            f"{BO}/masters/me/services/{service_id}",
            headers={
                "Origin": str(client.base_url).rstrip("/"),
                "X-Expected-Principal": f"admin:{master['admin_user_id']}",
            },
            json={"price": 650},
        )
        assert updated.status_code == 200, updated.text
        assert updated.json()["price"] == 650


@pytest.mark.anyio
async def test_access_and_revocation(client_factory, accounts):
    actors, master_id, seller_id, own_order, foreign_order = accounts
    async with client_factory("198.51.100.71") as client:
        admin, barber, seller, staff = map(bearer, (actors.admin, actors.barber, actors.seller, actors.staff))
        assert (await client.get(f"{BO}/auth/me", headers=barber)).json()["role"] == "barber"
        for path in ("/customers", "/customers/1", "/customers/1/orders", "/customers/1/bookings",
                     "/segments", "/uploads", "/inventory/receipts", "/orders"):
            assert (await client.get(f"{BO}{path}", headers=barber)).status_code == 403, path
        assert (await client.post(f"{BO}/customers", headers=barber, json={"phone": "+380671234567"})).status_code == 403
        assert (await client.get(f"{BO}/customers", headers=admin)).status_code == 200
        assert (await client.get(f"{BO}/orders", headers=staff)).status_code == 200
        assert (await client.get(f"{BO}/inventory/receipts", headers=staff)).status_code == 200
        assert (await client.get(f"{BO}/masters/me/bookings", headers=barber)).status_code == 200
        assert (await client.get(f"{BO}/bookings?master_id={seller_id}", headers=barber)).status_code == 403
        assert (await client.get(f"{BO}/barbers/{master_id}/services", headers=barber)).status_code == 200
        assert (await client.get(f"{BO}/barbers/{seller_id}/services", headers=barber)).status_code == 403
        sales = await client.get(f"{BO}/orders", headers=seller)
        assert [item["id"] for item in sales.json()["items"]] == [own_order]
        assert (await client.get(f"{BO}/orders/{own_order}/fulfillment", headers=seller)).status_code == 200
        assert (await client.get(f"{BO}/orders/{foreign_order}", headers=seller)).status_code == 404
        endpoint = f"{BO}/masters/{master_id}"
        disabled = await client.put(endpoint, headers=admin, json={"login_enabled": False})
        assert disabled.status_code == 200
        assert disabled.json()["login_enabled"] is False
        assert (await client.get(f"{BO}/auth/me", headers=barber)).status_code == 401
        enabled = await client.put(endpoint, headers=admin, json={"login_enabled": True})
        assert enabled.status_code == 200
        assert enabled.json()["login_enabled"] is True
        assert (await client.get(f"{BO}/auth/me", headers=barber)).status_code == 401

        async with client_factory("198.51.100.72") as browser:
            current = await login(browser, actors.barber.email)
            assert current.status_code == 200
            expected_principal = {"X-Expected-Principal": f"admin:{actors.barber.id}"}
            assert (await browser.get(f"{BO}/auth/me", headers=expected_principal)).status_code == 200
            assert (await client.put(endpoint, headers=admin, json={"admin_user_id": None})).status_code == 200
            assert (await browser.get(f"{BO}/auth/me", headers=expected_principal)).status_code == 401

        assert (await client.delete(f"{BO}/masters/{seller_id}", headers=admin)).status_code == 204
        assert (await client.get(f"{BO}/orders", headers=seller)).status_code == 401

        # Also exercise direct account disabling through the migration trigger.
        async with AsyncSessionLocal() as session:
            await session.execute(text("UPDATE admin_users SET is_active = false WHERE id = :id"), {"id": actors.staff.id})
            await session.execute(text("UPDATE admin_users SET is_active = true WHERE id = :id"), {"id": actors.staff.id})
            await session.commit()


@pytest.mark.anyio
async def test_global_account_bucket_and_bounded_cooldown(client_factory, accounts, monkeypatch):
    actors, *_ = accounts
    # Failure behavior is verified with bcrypt separately. This exercises the actual
    # independent DB transactions around a burst from multiple network sources.
    monkeypatch.setattr(auth_service, "verify_password", lambda password, _: password == PASSWORD)
    for i in range(5):
        async with client_factory(f"198.18.0.{i + 1}") as source:
            replies = await asyncio.gather(*(login(source, actors.admin.email, "wrong") for _ in range(5)))
            assert {reply.status_code for reply in replies} == {401}
    async with client_factory("198.18.0.6") as source:
        limited = await login(source, actors.admin.email)
        assert limited.status_code == 429
        assert 1 <= int(limited.headers["Retry-After"]) <= 60
        key = digest(settings.secret_key.encode(), f"login:account:{actors.admin.email}".encode(), "sha256").hex()
        async with AsyncSessionLocal() as session:
            await session.execute(update(ShopIngressAdmission).where(
                ShopIngressAdmission.source_key == key
            ).values(admitted_at=text("clock_timestamp() - interval '61 seconds'")))
            await session.commit()
        assert (await login(source, actors.admin.email)).status_code == 200


@pytest.mark.anyio
async def test_barber_booking_and_schedule_ownership_with_persisted_rows(client_factory, accounts):
    actors, master_id, other_id, *_ = accounts
    start = datetime.now(UTC) + timedelta(days=2)
    async with AsyncSessionLocal() as session:
        visitor = Customer(name="Test Visitor", phone=f"+380{uuid4().int % 10**9:09}",
                           email=f"customer-{uuid4().hex}@example.com")
        own_service = BarberService(master_id=master_id, name="Own test cut", duration_minutes=45, price=500)
        other_service = BarberService(master_id=other_id, name="Other test cut", duration_minutes=45, price=500)
        session.add_all((visitor, own_service, other_service))
        await session.flush()

        def booking(master_id, service_id):
            return Booking(master_id=master_id, service_id=service_id, start_at=start,
                           end_at=start + timedelta(minutes=45), customer_id=visitor.id,
                           customer_name=visitor.name, customer_phone=visitor.phone,
                           customer_email=visitor.email)

        own_booking, other_booking = booking(master_id, own_service.id), booking(other_id, other_service.id)
        session.add_all((own_booking, other_booking))
        await session.commit()

    async with client_factory("198.51.100.80") as client:
        barber, admin = bearer(actors.barber), bearer(actors.admin)
        items = await client.get(f"{BO}/masters/me/bookings", headers=barber)
        assert [item["id"] for item in items.json()] == [own_booking.id]
        for prefix in ("/masters/me/bookings", "/bookings"):
            own = await client.get(f"{BO}{prefix}/{own_booking.id}", headers=barber)
            assert own.status_code == 200
            assert own.json()["customer_phone"] == visitor.phone
            assert own.json()["customer"] is own.json()["customer_id"] is own.json()["customer_email"] is None
            other = f"{BO}{prefix}/{other_booking.id}"
            assert (await client.get(other, headers=barber)).status_code == 403
            assert (await client.patch(other, headers=barber, json={})).status_code == 403
            assert (await client.patch(other + "/status", headers=barber, json={"status": "cancelled"})).status_code == 403
            assert (await client.delete(other, headers=barber)).status_code == 403
        allowed = await client.get(f"{BO}/bookings/{other_booking.id}", headers=admin)
        assert allowed.json()["customer"]["email"] == visitor.email
        # Administrative deletion with bookings retains the master link and revokes the login.
        assert (await client.delete(f"{BO}/masters/{master_id}", headers=admin)).status_code == 204
        assert (await client.get(f"{BO}/masters/me/bookings", headers=barber)).status_code == 401
        async with AsyncSessionLocal() as session:
            assert (await session.get(Master, master_id)).admin_user_id == actors.barber.id


@pytest.mark.anyio
async def test_registration_parser_rejects_oversized_part_before_submission(monkeypatch):
    app = FastAPI()
    app.include_router(master_registration.public_router)
    app.dependency_overrides[master_registration.get_db_session] = lambda: None
    monkeypatch.setattr(settings, "max_upload_size_bytes", 256)

    async def submit_profile(*args):
        pytest.fail("Invalid multipart data reached registration submission")

    monkeypatch.setattr(master_registration, "submit_profile", submit_profile)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        path = "/master-registrations"
        oversized_file = await client.post(path, files={"photo": ("portrait.jpg", b"x" * 257, "image/jpeg")})
        assert oversized_file.status_code == 413
        assert oversized_file.json()["detail"] == [{"loc": ["body", "photo"], "type": "image_too_large"}]
        oversized_header = await client.post(path, files={"photo": ("x" * 8192, b"x", "image/jpeg")})
        assert oversized_header.status_code == 400
        oversized_boundary = await client.post(path, headers={"Content-Type": "multipart/form-data; boundary=" + "x" * 71})
        assert oversized_boundary.status_code == 400


def test_registration_normalizes_description_and_rejects_newlines_in_names():
    clean = master_registration.clean_text
    assert clean("  Рядок 1  \u2028Рядок 2  \r\nРядок 3 ", multiline=True) == "Рядок 1\nРядок 2\nРядок 3"
    with pytest.raises(ValueError, match="Disallowed character"):
        clean("Олена\u2028Ірина")


@pytest.mark.parametrize(("password", "valid"), [
    ("Short-1", False),
    ("a" * 20, False),
    (" " * 20 + "aa", False),
    ("abc" + "😀" * 18, False),
    ("довга парольна фраза", True),
    ("абв" + "😀" * 16 + "ab", True),  # Exactly 72 UTF-8 bytes.
    ("довга парольна фраза\x00", False),
    (PASSWORD, True),
])
def test_registration_password_strength(password, valid):
    assert master_registration.valid_registration_password(password) is valid


@pytest.mark.anyio
async def test_unlink_revokes_already_authenticated_staff_scope(client_factory, accounts):
    actors, master_id, *_ = accounts
    async with AsyncSessionLocal() as snapshot_session:
        actor = await snapshot_session.get(AdminUser, actors.barber.id)
        assert await sales_access.restricted_master(snapshot_session, actor) is True
        stale_actor_state = {
            column.key: getattr(actor, column.key)
            for column in AdminUser.__table__.columns
        }
        stale_actor_state["is_locked"] = actor.is_locked
        stale_actor = SimpleNamespace(**stale_actor_state)
    async with client_factory("198.51.100.81") as admin:
        response = await admin.put(
            f"{BO}/masters/{master_id}", headers=bearer(actors.admin), json={"admin_user_id": None},
        )
        assert response.status_code == 200
    async with AsyncSessionLocal() as revalidation_session:
        with pytest.raises(HTTPException) as revoked:
            await sales_access.restricted_master(revalidation_session, stale_actor)
        assert revoked.value.status_code == 401


@pytest.mark.anyio
async def test_legacy_shop_balance_login_is_removed_and_masters_cannot_read_balance(
    client_factory, accounts, monkeypatch,
):
    actors, _, *_ = accounts
    monkeypatch.setattr(shop_balance, "ALLOWED_EMAILS", {actors.barber.email})
    old_balance_api = "/api/v1/shop-balance"
    backoffice_entries = "/api/v1/backoffice/shop-balance/entries?month=" + date.today().strftime("%Y-%m")
    async with client_factory("198.51.100.82") as client:
        credentials = {"username": actors.barber.email, "password": PASSWORD}
        assert (await client.post(old_balance_api + "/login", data=credentials)).status_code == 404
        assert (await client.get(
            old_balance_api + "/entries?month=" + date.today().strftime("%Y-%m"),
        )).status_code == 404
        assert (await client.get(backoffice_entries, headers=bearer(actors.barber))).status_code == 403



def test_registration_verification_paths_are_redacted_from_access_logs():
    from app.core.logging import RegistrationAccessFilter

    url = REGISTRATION + "/email-verifications/private-identifier/confirm?secret=private-query"
    record = logging.LogRecord(
        "uvicorn.access", logging.INFO, __file__, 1, '%s - "%s %s HTTP/%s" %d',
        ("127.0.0.1:50000", "POST", url, "1.1", 422), None,
    )
    assert RegistrationAccessFilter().filter(record)
    assert "email-verifications/[redacted]/confirm" in record.getMessage()
    assert "private-identifier" not in record.getMessage()
    assert "private-query" not in record.getMessage()


@pytest.mark.anyio
async def test_inventory_only_operator_can_read_open_procurement_context(client_factory, accounts):
    from app.models.order import OrderItem, ProcurementStatus
    from app.models.product import Product

    actors, _, _, own_order, foreign_order = accounts
    async with AsyncSessionLocal() as session:
        operator = await session.get(AdminUser, actors.staff.id)
        operator.can_manage_shipments = False
        operator.can_post_inventory = True
        item = Product(name="Procurement", slug=f"procurement-{uuid4().hex}", price=100)
        session.add(item)
        await session.flush()
        line = OrderItem(
            order_id=own_order, product_id=item.id, price=100, quantity=3,
            quantity_from_stock=1, quantity_to_order=2, procurement_status=ProcurementStatus.to_order,
        )
        session.add(line)
        await session.commit()
        await session.refresh(operator)

    async with client_factory("198.51.100.83") as client:
        headers = bearer(operator)
        queue = await client.get(f"{BO}/inventory/procurement", headers=headers)
        assert queue.status_code == 200, queue.text
        assert any(requirement["order_id"] == own_order for row in queue.json() for requirement in row["requirements"])
        context = await client.get(f"{BO}/orders/{own_order}", headers=headers)
        assert context.status_code == 200, context.text
        assert context.json() == {
            "id": own_order, "customer_name": "POS Customer",
            "items": [{"id": line.id, "quantity": 3, "quantity_from_stock": 1}],
        }
        assert (await client.get(f"{BO}/orders/{foreign_order}", headers=headers)).status_code == 404
        assert (await client.get(f"{BO}/orders", headers=headers)).status_code == 403
        assert (await client.get(f"{BO}/orders/{own_order}/fulfillment", headers=headers)).status_code == 403
