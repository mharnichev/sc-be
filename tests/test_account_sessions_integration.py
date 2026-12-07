from datetime import UTC, datetime, timedelta

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from app.api.v1.routes import auth, customers
from app.core.config import settings
from app.core.database import get_db_session
from app.core.security import decode_token, get_password_hash, hash_otp_code
from app.models.admin_user import AdminUser
from app.models.customer_otp_code import CustomerOtpCode
from app.services.account_sessions import ADMIN_COOKIE, CUSTOMER_COOKIE
from tests.test_segments_integration import anyio_backend, database  # noqa: F401


ORIGIN = "https://soulcuts.test"
USERNAME = "staff@example.com"
PASSWORD = "synthetic-password"
PHONE = "+380501234567"
NEW_PHONE = "+380501234568"
CODE = "123456"


@pytest.fixture
async def account_app(database, monkeypatch):
    monkeypatch.setattr(settings, "cors_origins", [ORIGIN, "https://sibling.soulcuts.test"])

    async def allow_auth_attempt(*args, **kwargs):
        return None

    monkeypatch.setattr(auth, "admit_backoffice_account", allow_auth_attempt)
    app = FastAPI()
    app.include_router(auth.backoffice_router, prefix="/backoffice/auth")
    app.include_router(customers.public_router, prefix="/public/customers")

    async def session_dependency():
        async with database() as session:
            yield session

    app.dependency_overrides[get_db_session] = session_dependency
    async with database() as session:
        now = datetime.now(UTC)
        session.add_all([
            AdminUser(email=USERNAME, hashed_password=get_password_hash(PASSWORD), is_active=True, is_superuser=True),
            CustomerOtpCode(phone=PHONE, code_hash=hash_otp_code(PHONE, CODE), sent_at=now,
                            expires_at=now + timedelta(minutes=5)),
            CustomerOtpCode(phone=NEW_PHONE, code_hash=hash_otp_code(NEW_PHONE, CODE), sent_at=now,
                            expires_at=now + timedelta(minutes=5)),
        ])
        await session.commit()
    return app


@pytest.mark.anyio
@pytest.mark.parametrize(("login_path", "body", "me_path", "logout_method", "logout_path", "cookie"), [
    ("/backoffice/auth/session", {"username": USERNAME, "password": PASSWORD},
     "/backoffice/auth/me", "DELETE", "/backoffice/auth/session", ADMIN_COOKIE),
    ("/public/customers/auth/verify-session", {"phone": PHONE, "otp_code": CODE},
     "/public/customers/me", "POST", "/public/customers/auth/logout", CUSTOMER_COOKIE),
])
async def test_browser_session_lifecycle(account_app, login_path, body, me_path, logout_method, logout_path, cookie):
    async with AsyncClient(transport=ASGITransport(app=account_app), base_url=ORIGIN) as client:
        assert (await client.post(login_path, json=body)).status_code == 403
        response = await client.post(login_path, json=body, headers={"Origin": ORIGIN})
        assert response.status_code == (204 if cookie == ADMIN_COOKIE else 200)
        assert "no-store" in response.headers["cache-control"]
        if response.content:
            assert "access_token" not in response.json()
        header = response.headers["set-cookie"].lower()
        assert all(attribute in header for attribute in ("httponly", "secure", "samesite=lax", "path=/"))
        assert "domain=" not in header
        snapshot = client.cookies.get(cookie)
        assert snapshot
        assert (await client.get(me_path)).status_code == 200
        if cookie == CUSTOMER_COOKIE:
            phone_payload = {"phone": NEW_PHONE, "otp_code": CODE}
            denied = await client.post("/public/customers/me/phone-change/confirm", json=phone_payload,
                                       headers={"Origin": "https://sibling.soulcuts.test"})
            assert denied.status_code == 403
            phone_change = await client.post("/public/customers/me/phone-change/confirm",
                                             json=phone_payload, headers={"Origin": ORIGIN})
            assert phone_change.status_code == 200
            assert (await client.get(me_path)).json()["phone"] == NEW_PHONE
        forbidden = await client.request(logout_method, logout_path, headers={"Origin": "https://sibling.soulcuts.test"})
        assert forbidden.status_code == 403
        assert (await client.get(me_path)).status_code == 200
        assert (await client.request(logout_method, logout_path, headers={"Origin": ORIGIN})).status_code == 204
        client.cookies.set(cookie, snapshot)
        denied = await client.get(me_path)
        assert denied.status_code == 401
        assert int(denied.headers["content-length"]) == len(denied.content)


@pytest.mark.anyio
async def test_admin_api_refresh_consumes_previous_token_without_extending_expiry(account_app):
    async with AsyncClient(transport=ASGITransport(app=account_app), base_url=ORIGIN) as client:
        login = await client.post("/backoffice/auth/login", data={"username": USERNAME, "password": PASSWORD})
        assert login.status_code == 200
        original = login.json()["refresh_token"]
        first = await client.post("/backoffice/auth/refresh", json={"refresh_token": original})
        assert first.status_code == 200
        assert first.json()["refresh_token"] != original
        assert decode_token(first.json()["refresh_token"])["exp"] == decode_token(original)["exp"]
        assert (await client.post("/backoffice/auth/refresh", json={"refresh_token": original})).status_code == 401


@pytest.mark.anyio
@pytest.mark.parametrize("change", ["password", "role"])
async def test_admin_epoch_change_revokes_browser_and_api_sessions(account_app, database, change):
    async with AsyncClient(transport=ASGITransport(app=account_app), base_url=ORIGIN) as browser_client:
        browser_login = await browser_client.post(
            "/backoffice/auth/session",
            json={"username": USERNAME, "password": PASSWORD},
            headers={"Origin": ORIGIN},
        )
        assert browser_login.status_code == 204

    async with AsyncClient(transport=ASGITransport(app=account_app), base_url=ORIGIN) as api_client:
        api_login = await api_client.post(
            "/backoffice/auth/login",
            data={"username": USERNAME, "password": PASSWORD},
        )
        assert api_login.status_code == 200
        access_token = api_login.json()["access_token"]
        refresh_token = api_login.json()["refresh_token"]

        async with database() as session:
            user = (await session.scalars(select(AdminUser).where(AdminUser.email == USERNAME))).one()
            if change == "password":
                user.hashed_password = get_password_hash("replacement-password")
            else:
                user.is_superuser = False
            user.session_version += 1
            await session.commit()

        async with AsyncClient(transport=ASGITransport(app=account_app), base_url=ORIGIN) as revoked_browser:
            revoked_browser.cookies.update(browser_client.cookies)
            denied = await revoked_browser.get("/backoffice/auth/me")
            assert denied.status_code == 401
            assert "set-cookie" in denied.headers

        bearer = {"Authorization": f"Bearer {access_token}"}
        assert (await api_client.get("/backoffice/auth/me", headers=bearer)).status_code == 401
        assert (await api_client.post(
            "/backoffice/auth/refresh", json={"refresh_token": refresh_token},
        )).status_code == 401
