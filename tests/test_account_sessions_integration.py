import asyncio
import base64
from datetime import UTC, datetime, timedelta
import hashlib
import hmac
import jwt
import struct
from uuid import uuid4

import pytest
from fastapi import Depends, FastAPI, HTTPException
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, text

from app.api.v1.routes import admin_users, auth, customers
from app.core.config import settings
from app.core.database import get_db_session
from app.core.security import get_password_hash, hash_otp_code
from app.models.account_session import AccountSession
from app.dependencies.auth import (
    get_current_admin_user,
    get_current_customer,
    get_current_master,
    get_optional_admin_user,
    get_optional_current_customer,
)
from app.models.admin_user import AdminUser
from app.models.booking import Master
from app.models.customer import Customer
from app.models.customer_otp_code import CustomerOtpCode
from app.services.account_sessions import (
    ADMIN_COOKIE, ADMIN_REFRESH_COOKIE, CUSTOMER_COOKIE, CUSTOMER_REFRESH_COOKIE,
)
from app.services import admin_mfa
from app.services.admin_mfa import encrypt_totp_secret
from app.services.auth import AuthService
from app.services.browser_access_tokens import CustomerPrincipal
from app.services.customer_auth import CustomerAuthService
from app.services.shop_online_payment import live_customer
from app.api.v1.routes.shop_online_payment import public_router as shop_payment_router
from app.models.order import Order
from app.services.browser_access_tokens import issue_customer_access_token
from app.utils.customer_sessions import token_hash
from tests.test_segments_integration import anyio_backend, database  # noqa: F401
from tests.test_shop_fiscal_integration import checkout_dependencies  # noqa: F401
from tests.test_shop_online_payment_integration import online  # noqa: F401
from tests.test_shop_sales_integration import seed as seed_shop_order


ORIGIN = "https://soulcuts.test"
USERNAME = "staff@example.com"
PASSWORD = "synthetic-password"
PHONE = "+380501234567"
NEW_PHONE = "+380501234568"
OTHER_PHONE = "+380501234570"
CODE = "123456"
BROWSER_RENEW_CASES = [
    (
        ADMIN_COOKIE,
        "/backoffice/auth/session",
        {"username": USERNAME, "password": PASSWORD},
        "/backoffice/auth/me",
        "/backoffice/auth/session/renew",
        "admin",
    ),
    (
        CUSTOMER_COOKIE,
        "/public/customers/auth/verify-session",
        {"phone": PHONE, "otp_code": CODE},
        "/public/customers/me",
        "/public/customers/auth/session/renew",
        "customer",
    ),
]


def totp_code(secret: str, *, at: datetime | None = None) -> str:
    key = base64.b32decode(secret + "=" * (-len(secret) % 8))
    counter = int((at or datetime.now(UTC)).timestamp()) // 30
    digest = hmac.new(key, struct.pack(">Q", counter), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    value = struct.unpack(">I", digest[offset:offset + 4])[0] & 0x7FFFFFFF
    return f"{value % 1_000_000:06d}"


def refresh_cookie_name(cookie: str) -> str:
    return ADMIN_REFRESH_COOKIE if cookie == ADMIN_COOKIE else CUSTOMER_REFRESH_COOKIE


def access_token_with_expiry(token: str, *, seconds_from_now: int) -> str:
    claims = jwt.decode(
        token,
        settings.secret_key,
        algorithms=["HS256"],
        issuer="soulcuts-api",
        audience="soulcuts-browser",
        options={"verify_exp": False},
    )
    now = int(datetime.now(UTC).timestamp())
    claims["iat"] = now - 60
    claims["exp"] = now + seconds_from_now
    return jwt.encode(claims, settings.secret_key, algorithm="HS256")


def expire_access_cookie(client: AsyncClient, cookie: str) -> None:
    token = client.cookies.get(cookie)
    assert token
    client.cookies.set(cookie, access_token_with_expiry(token, seconds_from_now=-1), domain="soulcuts.test", path="/")


@pytest.fixture(scope="module")
def password_hash():
    return get_password_hash(PASSWORD)


@pytest.fixture
async def account_app(database, monkeypatch, password_hash):
    monkeypatch.setattr(settings, "cors_origins", [ORIGIN, "https://sibling.soulcuts.test"])

    async def allow_auth_attempt(*args, **kwargs):
        return None

    monkeypatch.setattr(auth, "admit_backoffice_account", allow_auth_attempt)
    monkeypatch.setattr(auth, "admit_backoffice_totp", allow_auth_attempt)
    app = FastAPI()
    app.include_router(auth.backoffice_router, prefix="/backoffice/auth")
    app.include_router(admin_users.backoffice_router, prefix="/backoffice/admin-users")
    app.include_router(customers.public_router, prefix="/public/customers")

    async def protected_admin(current_user: AdminUser = Depends(get_current_admin_user)):
        return {"id": current_user.id}

    async def optional_admin(current_user: AdminUser | None = Depends(get_optional_admin_user)):
        return {"id": current_user.id if current_user else None}

    async def protected_customer(current_customer: Customer = Depends(get_current_customer)):
        return {"id": current_customer.id}

    async def optional_customer(current_customer: Customer | None = Depends(get_optional_current_customer)):
        return {"id": current_customer.id if current_customer else None}

    async def protected_master(master: Master = Depends(get_current_master)):
        return {"id": master.id}

    app.add_api_route("/test/protected-admin", protected_admin)
    app.add_api_route("/test/optional-admin", optional_admin)
    app.add_api_route("/test/protected-customer", protected_customer)
    app.add_api_route("/test/optional-customer", optional_customer)
    app.add_api_route("/test/optional-customer-post", optional_customer, methods=["POST"])
    app.add_api_route("/test/protected-master", protected_master)

    async def session_dependency():
        async with database() as session:
            yield session

    app.dependency_overrides[get_db_session] = session_dependency
    async with database() as session:
        now = datetime.now(UTC)
        session.add_all([
            AdminUser(email=USERNAME, hashed_password=password_hash, is_active=True, is_superuser=True),
            CustomerOtpCode(phone=PHONE, code_hash=hash_otp_code(PHONE, CODE), sent_at=now,
                            expires_at=now + timedelta(minutes=5)),
            CustomerOtpCode(phone=NEW_PHONE, code_hash=hash_otp_code(NEW_PHONE, CODE), sent_at=now,
                            expires_at=now + timedelta(minutes=5)),
            CustomerOtpCode(phone=OTHER_PHONE, code_hash=hash_otp_code(OTHER_PHONE, CODE), sent_at=now,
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
async def test_browser_session_lifecycle(account_app, database, login_path, body, me_path, logout_method, logout_path, cookie):
    async with AsyncClient(transport=ASGITransport(app=account_app), base_url=ORIGIN) as client:
        assert (await client.post(login_path, json=body)).status_code == 403
        response = await client.post(login_path, json=body, headers={"Origin": ORIGIN})
        assert response.status_code == 200
        if cookie == ADMIN_COOKIE:
            assert response.json()["next_step"] == "authenticated"
        assert "no-store" in response.headers["cache-control"]
        if response.content:
            assert "access_token" not in response.json()
        access_ttl = datetime.fromisoformat(response.json()["access_expires_at"]) - datetime.fromisoformat(response.json()["server_time"])
        assert timedelta(0) < access_ttl <= timedelta(minutes=5 if cookie == ADMIN_COOKIE else 15)
        generation = response.json()["session_generation"]
        assert len(generation) == 32 and all(char in "0123456789abcdef" for char in generation)
        header = response.headers["set-cookie"].lower()
        assert all(attribute in header for attribute in ("httponly", "secure", "samesite=lax", "path=/"))
        assert "domain=" not in header
        snapshot = client.cookies.get(cookie)
        assert snapshot
        assert client.cookies.get(refresh_cookie_name(cookie))
        assert "access_expires_at" in response.json()
        profile = await client.get(me_path)
        assert profile.status_code == 200
        assert profile.headers["x-session-generation"] == generation
        principal_kind = "admin" if cookie == ADMIN_COOKIE else "customer"
        expected = {"X-Expected-Principal": f"{principal_kind}:{profile.json()['id']}"}
        protected_path = "/test/protected-admin" if cookie == ADMIN_COOKIE else "/test/protected-customer"
        unbound = await client.get(protected_path)
        assert (
            unbound.status_code == 409
            and unbound.json()["detail"] == "principal_context_changed"
            and unbound.headers["cache-control"] == "no-store"
            and "set-cookie" not in unbound.headers
        )
        assert (await client.get(me_path, headers=expected)).status_code == 200
        async with AsyncClient(transport=ASGITransport(app=account_app), base_url=ORIGIN) as bearer_client:
            async with database() as session:
                if cookie == ADMIN_COOKIE:
                    subject = await session.scalar(select(AdminUser).where(AdminUser.email == USERNAME))
                    bearer = AuthService().issue_access_token(subject)
                else:
                    subject = await session.scalar(select(Customer).where(Customer.id == profile.json()["id"]))
                    bearer = CustomerAuthService().issue_access_token(subject)
            bearer_profile = await bearer_client.get(me_path, headers={"Authorization": f"Bearer {bearer}"})
            assert bearer_profile.status_code == 200
            assert "x-session-generation" not in bearer_profile.headers
        if cookie == CUSTOMER_COOKIE:
            phone_payload = {"phone": NEW_PHONE, "otp_code": CODE}
            denied = await client.post("/public/customers/me/phone-change/confirm", json=phone_payload,
                                       headers={"Origin": "https://sibling.soulcuts.test", **expected})
            assert denied.status_code == 403
            phone_change = await client.post("/public/customers/me/phone-change/confirm",
                                             json=phone_payload, headers={"Origin": ORIGIN, **expected})
            assert phone_change.status_code == 200
            snapshot = client.cookies.get(cookie)
            assert (await client.get(me_path, headers=expected)).json()["phone"] == NEW_PHONE
        forbidden = await client.request(
            logout_method, logout_path,
            headers={"Origin": "https://sibling.soulcuts.test", **expected},
        )
        assert forbidden.status_code == 403
        assert (await client.get(me_path, headers=expected)).status_code == 200
        unbound_logout = await client.request(logout_method, logout_path, headers={"Origin": ORIGIN})
        assert unbound_logout.status_code == 409
        assert unbound_logout.json()["detail"] == "principal_context_changed"
        assert unbound_logout.headers["cache-control"] == "no-store"
        assert "set-cookie" not in unbound_logout.headers
        assert client.cookies.get(cookie) == snapshot
        logout = await client.request(logout_method, logout_path, headers={"Origin": ORIGIN, **expected})
        assert logout.status_code == 204 and "set-cookie" in logout.headers
        no_cookie_logout = await client.request(logout_method, logout_path, headers={
            "Origin": ORIGIN, **expected,
        })
        assert no_cookie_logout.status_code == 204
        assert "set-cookie" not in no_cookie_logout.headers
        no_op_logout = await client.request(logout_method, logout_path, headers={"Origin": ORIGIN})
        assert no_op_logout.status_code == 204 and "set-cookie" not in no_op_logout.headers
        client.cookies.set(cookie, snapshot, domain="soulcuts.test", path="/")
        access_remains_valid_until_expiry = await client.get(me_path)
        assert access_remains_valid_until_expiry.status_code == 200
        expire_access_cookie(client, cookie)
        expired_snapshot = client.cookies.get(cookie)
        denied = await client.get(me_path)
        assert denied.status_code == 401
        assert denied.headers["cache-control"] == "no-store"
        assert "set-cookie" not in denied.headers
        assert client.cookies.get(cookie) == expired_snapshot
        assert int(denied.headers["content-length"]) == len(denied.content)


@pytest.mark.anyio
async def test_database_totp_flag_forces_enrollment_and_authenticator_code(account_app, database, monkeypatch):
    class FrozenDateTime(datetime):
        current = datetime.now(UTC).replace(microsecond=0)

        @classmethod
        def now(cls, tz=None):
            return cls.current.astimezone(tz) if tz else cls.current.replace(tzinfo=None)

    monkeypatch.setattr(admin_mfa, "datetime", FrozenDateTime)

    async def allow_email_rate_limit(*args, **kwargs):
        return None

    delivered_codes: list[str] = []

    async def capture_reset_code(email: str, code: str):
        delivered_codes.append(code)

    monkeypatch.setattr(auth, "admit_backoffice_mfa_reset_email", allow_email_rate_limit)
    monkeypatch.setattr(auth.email_notification_service, "send_admin_mfa_reset_code", capture_reset_code)
    async with database() as session:
        admin = await session.scalar(select(AdminUser).where(AdminUser.email == USERNAME))
        admin.totp_required = True
        await session.commit()

    async with AsyncClient(transport=ASGITransport(app=account_app), base_url=ORIGIN) as client:
        login = await client.post(
            "/backoffice/auth/session",
            json={"username": USERNAME, "password": PASSWORD},
            headers={"Origin": ORIGIN},
        )
        assert login.status_code == 200
        assert login.json()["next_step"] == "totp_setup"
        assert "access_token" not in login.json()

        setup = await client.post("/backoffice/auth/session/totp/setup", headers={"Origin": ORIGIN})
        assert setup.status_code == 200
        assert setup.headers["cache-control"] == "no-store, private"
        secret = setup.json()["secret"]
        assert setup.json()["otpauth_uri"].startswith("otpauth://totp/")
        async with database() as session:
            admin = await session.scalar(select(AdminUser).where(AdminUser.email == USERNAME))
            assert admin.totp_pending_secret_encrypted
            assert admin.totp_pending_secret_encrypted != secret

        enabled = await client.post(
            "/backoffice/auth/session/totp/setup/confirm",
            json={"code": totp_code(secret, at=FrozenDateTime.current)},
            headers={"Origin": ORIGIN},
        )
        assert enabled.status_code == 200
        assert enabled.json()["next_step"] == "authenticated"
        assert client.cookies.get(ADMIN_COOKIE)
        assert client.cookies.get(ADMIN_REFRESH_COOKIE)
        profile = await client.get("/backoffice/auth/me")
        assert profile.status_code == 200

        admin_id = profile.json()["id"]
        logout = await client.delete(
            "/backoffice/auth/session",
            headers={"Origin": ORIGIN, "X-Expected-Principal": f"admin:{admin_id}"},
        )
        assert logout.status_code == 204

        challenge = await client.post(
            "/backoffice/auth/session",
            json={"username": USERNAME, "password": PASSWORD},
            headers={"Origin": ORIGIN},
        )
        assert challenge.status_code == 200
        assert challenge.json()["next_step"] == "totp_code"
        invalid = f"{(int(totp_code(secret)) + 1) % 1_000_000:06d}"
        rejected = await client.post(
            "/backoffice/auth/session/verify-totp",
            json={"code": invalid},
            headers={"Origin": ORIGIN},
        )
        assert rejected.status_code == 401
        replayed = await client.post(
            "/backoffice/auth/session/verify-totp",
            json={"code": totp_code(secret, at=FrozenDateTime.current)},
            headers={"Origin": ORIGIN},
        )
        assert replayed.status_code == 401
        FrozenDateTime.current += timedelta(seconds=30)
        verified = await client.post(
            "/backoffice/auth/session/verify-totp",
            json={"code": totp_code(secret, at=FrozenDateTime.current)},
            headers={"Origin": ORIGIN},
        )
        assert verified.status_code == 200
        assert verified.json()["next_step"] == "authenticated"
        profile = await client.get("/backoffice/auth/me")
        assert profile.status_code == 200

        signed_out = await client.delete(
            "/backoffice/auth/session",
            headers={"Origin": ORIGIN, "X-Expected-Principal": f"admin:{profile.json()['id']}"},
        )
        assert signed_out.status_code == 204
        reset_challenge = await client.post(
            "/backoffice/auth/session",
            json={"username": USERNAME, "password": PASSWORD},
            headers={"Origin": ORIGIN},
        )
        assert reset_challenge.status_code == 200 and reset_challenge.json()["next_step"] == "totp_code"
        assert (await client.post("/backoffice/auth/session/totp/reset-email", headers={"Origin": ORIGIN})).status_code == 200
        reset_setup = await client.post(
            "/backoffice/auth/session/totp/reset-email/confirm",
            json={"code": delivered_codes[-1]},
            headers={"Origin": ORIGIN},
        )
        assert reset_setup.status_code == 200 and reset_setup.json()["next_step"] == "totp_setup"
        new_setup = await client.post("/backoffice/auth/session/totp/setup", headers={"Origin": ORIGIN})
        new_secret = new_setup.json()["secret"]
        completed_setup = await client.post(
            "/backoffice/auth/session/totp/setup/confirm",
            json={"code": totp_code(new_secret, at=FrozenDateTime.current)},
            headers={"Origin": ORIGIN},
        )
        assert completed_setup.status_code == 200
        assert len(completed_setup.json()["recovery_codes"]) == 10


@pytest.mark.anyio
async def test_admin_totp_opt_in_email_reset_reenrollment_and_self_disable(account_app, database, monkeypatch):
    class FrozenDateTime(datetime):
        current = datetime.now(UTC).replace(microsecond=0)

        @classmethod
        def now(cls, tz=None):
            return cls.current.astimezone(tz) if tz else cls.current.replace(tzinfo=None)

    monkeypatch.setattr(admin_mfa, "datetime", FrozenDateTime)

    async def allow_email_rate_limit(*args, **kwargs):
        return None

    delivered_codes: list[str] = []

    async def capture_reset_code(email: str, code: str):
        delivered_codes.append(code)

    monkeypatch.setattr(auth, "admit_backoffice_mfa_reset_email", allow_email_rate_limit)
    monkeypatch.setattr(auth.email_notification_service, "send_admin_mfa_reset_code", capture_reset_code)

    async with AsyncClient(transport=ASGITransport(app=account_app), base_url=ORIGIN) as client:
        login = await client.post("/backoffice/auth/session", json={"username": USERNAME, "password": PASSWORD}, headers={"Origin": ORIGIN})
        assert login.status_code == 200 and login.json()["next_step"] == "authenticated"
        initial = await client.get("/backoffice/auth/me")
        assert initial.json()["totp_required"] is False
        assert initial.json()["totp_reenrollment_required"] is False
        admin_headers = {"Origin": ORIGIN, "X-Expected-Principal": f"admin:{initial.json()['id']}"}

        setup = await client.post("/backoffice/auth/totp/setup", headers=admin_headers)
        secret = setup.json()["secret"]
        enabled = await client.post(
            "/backoffice/auth/totp/setup/confirm",
            json={"code": totp_code(secret, at=FrozenDateTime.current)},
            headers=admin_headers,
        )
        assert enabled.status_code == 200
        assert len(enabled.json()["recovery_codes"]) == 10
        recovery_code = enabled.json()["recovery_codes"][0]
        profile = await client.get("/backoffice/auth/me")
        assert profile.json()["totp_enabled"] is True

        signed_out = await client.delete(
            "/backoffice/auth/session",
            headers={"Origin": ORIGIN, "X-Expected-Principal": f"admin:{profile.json()['id']}"},
        )
        assert signed_out.status_code == 204
        recovery_login = await client.post(
            "/backoffice/auth/session", json={"username": USERNAME, "password": PASSWORD}, headers={"Origin": ORIGIN},
        )
        assert recovery_login.status_code == 200 and recovery_login.json()["next_step"] == "totp_code"
        recovery_verify = await client.post(
            "/backoffice/auth/session/verify-totp", json={"code": recovery_code}, headers={"Origin": ORIGIN},
        )
        assert recovery_verify.status_code == 200 and recovery_verify.json()["next_step"] == "authenticated"

        async with AsyncClient(transport=ASGITransport(app=account_app), base_url=ORIGIN) as replay_client:
            replay_login = await replay_client.post(
                "/backoffice/auth/session", json={"username": USERNAME, "password": PASSWORD}, headers={"Origin": ORIGIN},
            )
            assert replay_login.status_code == 200 and replay_login.json()["next_step"] == "totp_code"
            replay = await replay_client.post(
                "/backoffice/auth/session/verify-totp", json={"code": recovery_code}, headers={"Origin": ORIGIN},
            )
            assert replay.status_code == 401

        sent = await client.post("/backoffice/auth/totp/reset-email", headers=admin_headers)
        assert sent.status_code == 200 and delivered_codes
        reset = await client.post(
            "/backoffice/auth/totp/reset-email/confirm",
            json={"code": delivered_codes[-1]},
            headers=admin_headers,
        )
        assert reset.status_code == 200
        assert reset.json()["next_step"] == "totp_setup"
        assert reset.json()["requires_setup"] is True
        after_reset = await client.get("/backoffice/auth/me")
        assert after_reset.status_code == 401
        setup = await client.post("/backoffice/auth/session/totp/setup", headers={"Origin": ORIGIN})
        new_secret = setup.json()["secret"]
        assert new_secret
        assert "__Host-sc-backoffice-mfa" in client.cookies
        reenrolled = await client.post(
            "/backoffice/auth/session/totp/setup/confirm",
            json={"code": totp_code(new_secret, at=FrozenDateTime.current)},
            headers={"Origin": ORIGIN},
        )
        assert reenrolled.status_code == 200
        assert len(reenrolled.json()["recovery_codes"]) == 10
        after_setup = await client.get("/backoffice/auth/me")
        assert after_setup.json()["totp_enabled"] is True
        assert after_setup.json()["totp_required"] is False
        assert after_setup.json()["totp_reenrollment_required"] is False

        FrozenDateTime.current += timedelta(seconds=30)
        disabled = await client.post(
            "/backoffice/auth/totp/disable",
            json={"code": totp_code(new_secret, at=FrozenDateTime.current)},
            headers=admin_headers,
        )
        assert disabled.status_code == 200
        after_disable = await client.get("/backoffice/auth/me")
        assert after_disable.json()["totp_enabled"] is False
        assert after_disable.json()["totp_required"] is False
        assert after_disable.json()["totp_reenrollment_required"] is False

        password_only = await client.post("/backoffice/auth/session", json={"username": USERNAME, "password": PASSWORD}, headers={"Origin": ORIGIN})
        assert password_only.status_code == 200
        assert password_only.json()["next_step"] == "authenticated"


@pytest.mark.anyio
async def test_master_is_not_forced_to_use_totp_but_can_enable_it(account_app, database, monkeypatch):
    class FrozenDateTime(datetime):
        current = datetime.now(UTC).replace(microsecond=0)

        @classmethod
        def now(cls, tz=None):
            return cls.current.astimezone(tz) if tz else cls.current.replace(tzinfo=None)

    monkeypatch.setattr(admin_mfa, "datetime", FrozenDateTime)

    async def allow_mfa_rate_limit(*args, **kwargs):
        return None

    delivered_codes: list[str] = []

    async def capture_reset_code(email: str, code: str):
        delivered_codes.append(code)

    monkeypatch.setattr(auth, "admit_backoffice_mfa_reset_email", allow_mfa_rate_limit)
    monkeypatch.setattr(auth, "admit_backoffice_account", allow_mfa_rate_limit)
    monkeypatch.setattr(auth, "admit_backoffice_totp", allow_mfa_rate_limit)
    monkeypatch.setattr(auth.email_notification_service, "send_admin_mfa_reset_code", capture_reset_code)
    async with database() as session:
        master_user = AdminUser(
            email="voluntary-master@example.com", hashed_password=get_password_hash("master-password-123"),
            is_active=True, is_superuser=False,
        )
        session.add(master_user)
        await session.flush()
        legacy_token_before_mfa = AuthService().issue_access_token(master_user)
        master_user.totp_required = True
        session.add(Master(admin_user_id=master_user.id, full_name="Test Master"))
        await session.commit()

    async with AsyncClient(transport=ASGITransport(app=account_app), base_url=ORIGIN) as client:
        login = await client.post(
            "/backoffice/auth/session",
            json={"username": "voluntary-master@example.com", "password": "master-password-123"},
            headers={"Origin": ORIGIN},
        )
        assert login.status_code == 200 and login.json()["next_step"] == "authenticated"
        profile = await client.get("/backoffice/auth/me")
        assert profile.json()["role"] == "barber"
        assert profile.json()["totp_required"] is False
        master_headers = {"Origin": ORIGIN, "X-Expected-Principal": f"admin:{profile.json()['id']}"}

        setup = await client.post("/backoffice/auth/totp/setup", headers=master_headers)
        secret = setup.json()["secret"]
        enabled = await client.post(
            "/backoffice/auth/totp/setup/confirm",
            json={"code": totp_code(secret, at=FrozenDateTime.current)},
            headers=master_headers,
        )
        assert enabled.status_code == 200
        assert enabled.json()["recovery_codes"] is None
        profile = await client.get("/backoffice/auth/me")
        assert profile.json()["totp_enabled"] is True

        FrozenDateTime.current += timedelta(seconds=30)
        await client.delete(
            "/backoffice/auth/session",
            headers={"Origin": ORIGIN, "X-Expected-Principal": f"admin:{profile.json()['id']}"},
        )
        challenge = await client.post(
            "/backoffice/auth/session",
            json={"username": "voluntary-master@example.com", "password": "master-password-123"},
            headers={"Origin": ORIGIN},
        )
        assert challenge.status_code == 200 and challenge.json()["next_step"] == "totp_code"
        verified = await client.post(
            "/backoffice/auth/session/verify-totp",
            json={"code": totp_code(secret, at=FrozenDateTime.current)},
            headers={"Origin": ORIGIN},
        )
        assert verified.status_code == 200
        assert verified.json()["recovery_codes"] is None

        sent = await client.post("/backoffice/auth/totp/reset-email", headers=master_headers)
        assert sent.status_code == 200 and delivered_codes
        reset = await client.post(
            "/backoffice/auth/totp/reset-email/confirm",
            json={"code": delivered_codes[-1]},
            headers=master_headers,
        )
        assert reset.status_code == 200 and reset.json()["next_step"] == "authenticated"
        assert reset.json()["requires_setup"] is False
        profile = await client.get("/backoffice/auth/me")
        assert profile.json()["totp_enabled"] is False
        assert profile.json()["totp_required"] is False
        assert profile.json()["totp_reenrollment_required"] is False

        password_only = await client.post(
            "/backoffice/auth/session",
            json={"username": "voluntary-master@example.com", "password": "master-password-123"},
            headers={"Origin": ORIGIN},
        )
        assert password_only.status_code == 200 and password_only.json()["next_step"] == "authenticated"
        async with AsyncClient(transport=ASGITransport(app=account_app), base_url=ORIGIN) as legacy_client:
            revoked_legacy = await legacy_client.get(
                "/test/protected-admin", headers={"Authorization": f"Bearer {legacy_token_before_mfa}"},
            )
            assert revoked_legacy.status_code == 401


@pytest.mark.anyio
async def test_superuser_delegates_admin_management_and_manager_can_lock_other_admin(account_app, database):
    async with AsyncClient(transport=ASGITransport(app=account_app), base_url=ORIGIN) as root_client:
        root_login = await root_client.post(
            "/backoffice/auth/session",
            json={"username": USERNAME, "password": PASSWORD},
            headers={"Origin": ORIGIN},
        )
        assert root_login.status_code == 200
        root = await root_client.get("/backoffice/auth/me")
        root_id = root.json()["id"]
        root_headers = {"Origin": ORIGIN, "X-Expected-Principal": f"admin:{root_id}"}
        created_manager = await root_client.post(
            "/backoffice/admin-users",
            json={"email": "manager@example.com", "password": "manager-password-123", "can_manage_admin_users": True},
            headers=root_headers,
        )
        assert created_manager.status_code == 201
        assert created_manager.json()["can_manage_admin_users"] is True

    async with AsyncClient(transport=ASGITransport(app=account_app), base_url=ORIGIN) as manager_client:
        manager_login = await manager_client.post(
            "/backoffice/auth/session",
            json={"username": "manager@example.com", "password": "manager-password-123"},
            headers={"Origin": ORIGIN},
        )
        assert manager_login.status_code == 200
        manager = await manager_client.get("/backoffice/auth/me")
        manager_id = manager.json()["id"]
        manager_headers = {"Origin": ORIGIN, "X-Expected-Principal": f"admin:{manager_id}"}
        assert (await manager_client.get("/backoffice/admin-users", headers=manager_headers)).status_code == 200
        denied_escalation = await manager_client.post(
            "/backoffice/admin-users",
            json={"email": "another-manager@example.com", "password": "manager-password-456", "can_manage_admin_users": True},
            headers=manager_headers,
        )
        assert denied_escalation.status_code == 403
        denied_permission_grant = await manager_client.post(
            "/backoffice/admin-users",
            json={"email": "fiscal-admin@example.com", "password": "fiscal-password-456", "can_fiscalize_sales": True},
            headers=manager_headers,
        )
        assert denied_permission_grant.status_code == 403
        created_staff = await manager_client.post(
            "/backoffice/admin-users",
            json={"email": "staff-two@example.com", "password": "staff-password-123"},
            headers=manager_headers,
        )
        assert created_staff.status_code == 201
        staff_id = created_staff.json()["id"]
        async with database() as session:
            staff = await session.get(AdminUser, staff_id)
            token_before_password_reset = AuthService().issue_access_token(staff)

        blocked_password_reset = await manager_client.post(
            f"/backoffice/admin-users/{staff_id}/password-reset",
            json={"password": "staff-password-456"},
            headers=manager_headers,
        )
        assert blocked_password_reset.status_code == 403
        blocked_policy = await manager_client.patch(
            f"/backoffice/admin-users/{staff_id}/totp-policy", json={"required": True}, headers=manager_headers,
        )
        assert blocked_policy.status_code == 403
        blocked_reset = await manager_client.post(
            f"/backoffice/admin-users/{staff_id}/totp-reset", headers=manager_headers,
        )
        blocked_disable = await manager_client.post(
            f"/backoffice/admin-users/{staff_id}/totp-disable", headers=manager_headers,
        )
        assert blocked_reset.status_code == 403
        assert blocked_disable.status_code == 403
        manager_setup = await manager_client.post("/backoffice/auth/totp/setup", headers=manager_headers)
        manager_totp_enabled = await manager_client.post(
            "/backoffice/auth/totp/setup/confirm",
            json={"code": totp_code(manager_setup.json()["secret"])},
            headers=manager_headers,
        )
        assert manager_totp_enabled.status_code == 200
        password_reset = await manager_client.post(
            f"/backoffice/admin-users/{staff_id}/password-reset",
            json={"password": "staff-password-456"},
            headers=manager_headers,
        )
        assert password_reset.status_code == 204
        async with AsyncClient(transport=ASGITransport(app=account_app), base_url=ORIGIN) as legacy_client:
            revoked_legacy = await legacy_client.get(
                "/test/protected-admin", headers={"Authorization": f"Bearer {token_before_password_reset}"},
            )
            assert revoked_legacy.status_code == 401

        async with database() as session:
            staff = await session.get(AdminUser, staff_id)
            token_before_policy_change = AuthService().issue_access_token(staff)

        policy_on = await manager_client.patch(
            f"/backoffice/admin-users/{staff_id}/totp-policy", json={"required": True}, headers=manager_headers,
        )
        assert policy_on.status_code == 200 and policy_on.json()["totp_required"] is True
        async with AsyncClient(transport=ASGITransport(app=account_app), base_url=ORIGIN) as forced_client:
            forced = await forced_client.post(
                "/backoffice/auth/session",
                json={"username": "staff-two@example.com", "password": "staff-password-456"},
                headers={"Origin": ORIGIN},
            )
            assert forced.status_code == 200 and forced.json()["next_step"] == "totp_setup"

        policy_off = await manager_client.patch(
            f"/backoffice/admin-users/{staff_id}/totp-policy", json={"required": False}, headers=manager_headers,
        )
        assert policy_off.status_code == 200 and policy_off.json()["totp_required"] is False
        async with AsyncClient(transport=ASGITransport(app=account_app), base_url=ORIGIN) as legacy_client:
            revoked_legacy = await legacy_client.get(
                "/test/protected-admin", headers={"Authorization": f"Bearer {token_before_policy_change}"},
            )
            assert revoked_legacy.status_code == 401
        async with AsyncClient(transport=ASGITransport(app=account_app), base_url=ORIGIN) as optional_client:
            optional = await optional_client.post(
                "/backoffice/auth/session",
                json={"username": "staff-two@example.com", "password": "staff-password-456"},
                headers={"Origin": ORIGIN},
            )
            assert optional.status_code == 200 and optional.json()["next_step"] == "authenticated"

        created_master = await manager_client.post(
            "/backoffice/admin-users",
            json={"email": "managed-master@example.com", "password": "master-password-123"},
            headers=manager_headers,
        )
        assert created_master.status_code == 201
        master_id = created_master.json()["id"]
        async with database() as session:
            session.add(Master(admin_user_id=master_id, full_name="Managed Master"))
            await session.commit()
        account_rows = await manager_client.get("/backoffice/admin-users", headers=manager_headers)
        assert next(row for row in account_rows.json() if row["id"] == master_id)["role"] == "barber"
        cannot_force_master = await manager_client.patch(
            f"/backoffice/admin-users/{master_id}/totp-policy", json={"required": True}, headers=manager_headers,
        )
        assert cannot_force_master.status_code == 409

        async with database() as session:
            staff = await session.get(AdminUser, staff_id)
            token_before_lock = AuthService().issue_access_token(staff)

        locked = await manager_client.post(f"/backoffice/admin-users/{staff_id}/lock", headers=manager_headers)
        assert locked.status_code == 200
        assert locked.json()["is_locked"] is True

        async with AsyncClient(transport=ASGITransport(app=account_app), base_url=ORIGIN) as locked_client:
            rejected = await locked_client.post(
                "/backoffice/auth/session",
                json={"username": "staff-two@example.com", "password": "staff-password-456"},
                headers={"Origin": ORIGIN},
            )
            assert rejected.status_code == 401
        unlocked = await manager_client.post(f"/backoffice/admin-users/{staff_id}/unlock", headers=manager_headers)
        assert unlocked.status_code == 200
        assert unlocked.json()["is_locked"] is False
        async with AsyncClient(transport=ASGITransport(app=account_app), base_url=ORIGIN) as legacy_client:
            revoked_legacy = await legacy_client.get(
                "/test/protected-admin", headers={"Authorization": f"Bearer {token_before_lock}"},
            )
            assert revoked_legacy.status_code == 401

        async with database() as session:
            staff = await session.get(AdminUser, staff_id)
            staff.totp_secret_encrypted = encrypt_totp_secret("JBSWY3DPEHPK3PXP")
            staff.totp_enabled_at = datetime.now(UTC)
            await session.commit()

        reset = await manager_client.post(f"/backoffice/admin-users/{staff_id}/totp-reset", headers=manager_headers)
        assert reset.status_code == 200
        assert reset.json()["totp_enabled"] is False
        assert reset.json()["totp_required"] is False
        assert reset.json()["totp_reenrollment_required"] is True

        async with AsyncClient(transport=ASGITransport(app=account_app), base_url=ORIGIN) as reset_client:
            reset_login = await reset_client.post(
                "/backoffice/auth/session",
                json={"username": "staff-two@example.com", "password": "staff-password-456"},
                headers={"Origin": ORIGIN},
            )
            assert reset_login.status_code == 200
            assert reset_login.json()["next_step"] == "totp_setup"
            assert reset_client.cookies.get(ADMIN_REFRESH_COOKIE) is None

        manager_disabled = await manager_client.post(f"/backoffice/admin-users/{staff_id}/totp-disable", headers=manager_headers)
        assert manager_disabled.status_code == 200
        assert manager_disabled.json()["totp_required"] is False
        assert manager_disabled.json()["totp_reenrollment_required"] is False
        async with AsyncClient(transport=ASGITransport(app=account_app), base_url=ORIGIN) as disabled_client:
            password_login = await disabled_client.post(
                "/backoffice/auth/session",
                json={"username": "staff-two@example.com", "password": "staff-password-456"},
                headers={"Origin": ORIGIN},
            )
            assert password_login.status_code == 200 and password_login.json()["next_step"] == "authenticated"


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("cookie", "login_path", "login_body", "me_path"),
    [
        (ADMIN_COOKIE, "/backoffice/auth/session", {"username": USERNAME, "password": PASSWORD}, "/backoffice/auth/me"),
        (CUSTOMER_COOKIE, "/public/customers/auth/verify-session", {"phone": PHONE, "otp_code": CODE}, "/public/customers/me"),
    ],
)
async def test_profile_bootstrap_requires_valid_browser_access_for_generation(
    account_app, cookie, login_path, login_body, me_path,
):
    async with AsyncClient(transport=ASGITransport(app=account_app), base_url=ORIGIN) as login_client:
        login = await login_client.post(login_path, json=login_body, headers={"Origin": ORIGIN})
        assert login.status_code == 200
        refresh_token = login_client.cookies.get(refresh_cookie_name(cookie))
        assert refresh_token

        for access_token in (None, "invalid-access-cookie"):
            async with AsyncClient(transport=ASGITransport(app=account_app), base_url=ORIGIN) as client:
                client.cookies.set(refresh_cookie_name(cookie), refresh_token, domain="soulcuts.test", path="/")
                if access_token is not None:
                    client.cookies.set(cookie, access_token, domain="soulcuts.test", path="/")
                response = await client.get(me_path)
                assert response.status_code == 401
                assert response.json()["detail"]["code"] == "access_token_expired"
                assert "x-session-generation" not in response.headers


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("cookie", "login_path", "login_body", "principal_kind", "protected_path"),
    [
        (ADMIN_COOKIE, "/backoffice/auth/session", {"username": USERNAME, "password": PASSWORD}, "admin", "/test/protected-admin"),
        (CUSTOMER_COOKIE, "/public/customers/auth/verify-session", {"phone": PHONE, "otp_code": CODE}, "customer", "/test/protected-customer"),
    ],
)
async def test_browser_access_authentication_does_not_query_database(
    account_app, cookie, login_path, login_body, principal_kind, protected_path,
):
    async with AsyncClient(transport=ASGITransport(app=account_app), base_url=ORIGIN) as client:
        login = await client.post(login_path, json=login_body, headers={"Origin": ORIGIN})
        assert login.status_code == 200
        principal_id = login.json().get("customer", {}).get("id") if principal_kind == "customer" else None
        if principal_id is None:
            profile = await client.get("/backoffice/auth/me")
            principal_id = profile.json()["id"]
        queries = []

        class NoQuerySession:
            async def scalar(self, statement):  # noqa: ANN001
                queries.append(statement)
                raise AssertionError("browser access authentication must not issue SQL")

            async def get(self, model, key):  # noqa: ANN001
                queries.append((model, key))
                raise AssertionError("browser access authentication must not issue SQL")

            async def execute(self, statement):  # noqa: ANN001
                queries.append(statement)
                raise AssertionError("browser access authentication must not issue SQL")

        async def no_query_dependency():
            yield NoQuerySession()

        previous = account_app.dependency_overrides[get_db_session]
        account_app.dependency_overrides[get_db_session] = no_query_dependency
        try:
            response = await client.get(
                protected_path,
                headers={"X-Expected-Principal": f"{principal_kind}:{principal_id}"},
            )
        finally:
            account_app.dependency_overrides[get_db_session] = previous
        assert response.status_code == 200
        assert not queries


@pytest.mark.anyio
async def test_phone_change_needs_refresh_family_and_reissues_access_after_expiry(
    account_app, database, monkeypatch,
):
    async with AsyncClient(transport=ASGITransport(app=account_app), base_url=ORIGIN) as client:
        login = await client.post(
            "/public/customers/auth/verify-session",
            json={"phone": PHONE, "otp_code": CODE},
            headers={"Origin": ORIGIN},
        )
        assert login.status_code == 200
        customer_id = login.json()["customer"]["id"]
        expected = {"Origin": ORIGIN, "X-Expected-Principal": f"customer:{customer_id}"}
        refresh_token = client.cookies.get(CUSTOMER_REFRESH_COOKIE)
        assert refresh_token

        original_confirm = customers.service.confirm_phone_change

        async def commit_then_wait(*args, **kwargs):
            result = await original_confirm(*args, **kwargs)
            await asyncio.sleep(2)
            return result

        monkeypatch.setattr(customers.service, "confirm_phone_change", commit_then_wait)
        client.cookies.set(
            CUSTOMER_COOKIE,
            access_token_with_expiry(client.cookies.get(CUSTOMER_COOKIE), seconds_from_now=1),
            domain="soulcuts.test",
            path="/",
        )
        response = await client.post(
            "/public/customers/me/phone-change/confirm",
            json={"phone": NEW_PHONE, "otp_code": CODE},
            headers=expected,
        )
        assert response.status_code == 200
        assert response.json()["phone"] == NEW_PHONE
        assert "set-cookie" in response.headers
        profile = await client.get("/public/customers/me", headers=expected)
        assert profile.status_code == 200 and profile.json()["phone"] == NEW_PHONE
        assert client.cookies.get(CUSTOMER_REFRESH_COOKIE) == refresh_token

    async with AsyncClient(transport=ASGITransport(app=account_app), base_url=ORIGIN) as client:
        login = await client.post(
            "/public/customers/auth/verify-session",
            json={"phone": OTHER_PHONE, "otp_code": CODE},
            headers={"Origin": ORIGIN},
        )
        assert login.status_code == 200
        customer_id = login.json()["customer"]["id"]
        client.cookies.delete(CUSTOMER_REFRESH_COOKIE, domain="soulcuts.test", path="/")
        response = await client.post(
            "/public/customers/me/phone-change/confirm",
            json={"phone": PHONE, "otp_code": CODE},
            headers={"Origin": ORIGIN, "X-Expected-Principal": f"customer:{customer_id}"},
        )
        assert response.status_code == 401
        async with database() as session:
            customer = await session.get(Customer, customer_id)
            assert customer.phone == OTHER_PHONE


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("cookie", "login_path", "login_body", "me_path", "renew_path", "principal_kind"),
    BROWSER_RENEW_CASES,
)
async def test_browser_refresh_replays_are_idempotent_only_for_same_request(
    account_app, database, cookie, login_path, login_body, me_path, renew_path, principal_kind,
):
    async with (
        AsyncClient(transport=ASGITransport(app=account_app), base_url=ORIGIN) as tab_a,
        AsyncClient(transport=ASGITransport(app=account_app), base_url=ORIGIN) as tab_b,
        AsyncClient(transport=ASGITransport(app=account_app), base_url=ORIGIN) as tab_c,
    ):
        login = await tab_a.post(login_path, json=login_body, headers={"Origin": ORIGIN})
        assert login.status_code == 200
        generation = login.json()["session_generation"]
        access_a = tab_a.cookies.get(cookie)
        old_refresh = tab_a.cookies.get(refresh_cookie_name(cookie))
        assert access_a and old_refresh
        profile = await tab_a.get(me_path)
        principal_id = profile.json()["id"]
        for tab in (tab_b, tab_c):
            tab.cookies.set(cookie, access_a, domain="soulcuts.test", path="/")
            tab.cookies.set(refresh_cookie_name(cookie), old_refresh, domain="soulcuts.test", path="/")
            expire_access_cookie(tab, cookie)
        expire_access_cookie(tab_a, cookie)
        headers = {"Origin": ORIGIN, "X-Expected-Principal": f"{principal_kind}:{principal_id}"}
        request_id = "refresh-test-idempotency-0001"

        first = await tab_a.post(
            renew_path,
            json={"recent_user_activity": False},
            headers={**headers, "X-Refresh-Id": request_id},
        )
        assert first.status_code == 200 and "set-cookie" in first.headers
        assert first.json()["session_generation"] == generation
        current_refresh = tab_a.cookies.get(refresh_cookie_name(cookie))
        assert current_refresh and current_refresh != old_refresh

        async with database() as session:
            row = await session.scalar(select(AccountSession).where(AccountSession.token_hash == token_hash(current_refresh)))
            assert row is not None
            rotated_at = row.rotated_at
            assert row.previous_token_hash == token_hash(old_refresh)

        retry = await tab_b.post(
            renew_path,
            json={"recent_user_activity": False},
            headers={**headers, "X-Refresh-Id": request_id},
        )
        assert retry.status_code == 200 and "set-cookie" in retry.headers
        assert retry.json()["session_generation"] == generation
        assert tab_b.cookies.get(refresh_cookie_name(cookie)) == current_refresh
        async with database() as session:
            row = await session.scalar(select(AccountSession).where(AccountSession.token_hash == token_hash(current_refresh)))
            assert row is not None and row.rotated_at == rotated_at

        replay = await tab_c.post(
            renew_path,
            json={"recent_user_activity": False},
            headers={**headers, "X-Refresh-Id": "refresh-test-replay-other-0001"},
        )
        assert replay.status_code == 401
        assert replay.json()["detail"]["code"] == "refresh_reuse_detected"
        assert "set-cookie" not in replay.headers
        async with database() as session:
            assert await session.scalar(select(AccountSession.token_hash).where(
                AccountSession.token_hash == token_hash(current_refresh)
            )) is None


@pytest.mark.anyio
async def test_logout_clears_expired_access_when_its_refresh_family_was_deleted(account_app, database):
    async with AsyncClient(transport=ASGITransport(app=account_app), base_url=ORIGIN) as client:
        login = await client.post(
            "/public/customers/auth/verify-session",
            json={"phone": PHONE, "otp_code": CODE},
            headers={"Origin": ORIGIN},
        )
        assert login.status_code == 200
        customer_id = login.json()["customer"]["id"]
        refresh_token = client.cookies.get(CUSTOMER_REFRESH_COOKIE)
        assert refresh_token
        expire_access_cookie(client, CUSTOMER_COOKIE)
        async with database() as session:
            row = await session.scalar(select(AccountSession).where(AccountSession.token_hash == token_hash(refresh_token)))
            assert row is not None
            await session.delete(row)
            await session.commit()

        logout = await client.post(
            "/public/customers/auth/logout",
            headers={"Origin": ORIGIN, "X-Expected-Principal": f"customer:{customer_id}"},
        )
        assert logout.status_code == 204
        assert "set-cookie" in logout.headers
        assert client.cookies.get(CUSTOMER_COOKIE) is None
        assert client.cookies.get(CUSTOMER_REFRESH_COOKIE) is None


@pytest.mark.anyio
async def test_logout_rejects_mixed_access_and_refresh_principals(account_app, database):
    async with (
        AsyncClient(transport=ASGITransport(app=account_app), base_url=ORIGIN) as client_a,
        AsyncClient(transport=ASGITransport(app=account_app), base_url=ORIGIN) as client_b,
    ):
        login_a = await client_a.post(
            "/public/customers/auth/verify-session",
            json={"phone": PHONE, "otp_code": CODE},
            headers={"Origin": ORIGIN},
        )
        login_b = await client_b.post(
            "/public/customers/auth/verify-session",
            json={"phone": OTHER_PHONE, "otp_code": CODE},
            headers={"Origin": ORIGIN},
        )
        assert login_a.status_code == login_b.status_code == 200
        customer_a = login_a.json()["customer"]["id"]
        refresh_a = client_a.cookies.get(CUSTOMER_REFRESH_COOKIE)
        refresh_b = client_b.cookies.get(CUSTOMER_REFRESH_COOKIE)
        async with database() as session:
            row = await session.scalar(select(AccountSession).where(AccountSession.token_hash == token_hash(refresh_a)))
            assert row is not None
            await session.delete(row)
            await session.commit()
        client_a.cookies.set(
            CUSTOMER_REFRESH_COOKIE,
            refresh_b,
            domain="soulcuts.test",
            path="/",
        )
        access_a = client_a.cookies.get(CUSTOMER_COOKIE)
        mismatch = await client_a.post(
            "/public/customers/auth/logout",
            headers={"Origin": ORIGIN, "X-Expected-Principal": f"customer:{customer_a}"},
        )
        assert mismatch.status_code == 409
        assert mismatch.json()["detail"] == "principal_context_changed"
        assert "set-cookie" not in mismatch.headers
        assert client_a.cookies.get(CUSTOMER_COOKIE) == access_a
        assert client_a.cookies.get(CUSTOMER_REFRESH_COOKIE) == refresh_b


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("cookie", "login_path", "login_body", "me_path", "renew_path", "principal_kind"),
    BROWSER_RENEW_CASES,
)
async def test_browser_session_renewal_uses_activity_signal_and_keeps_cookie(
    account_app, database, monkeypatch, cookie, login_path, login_body, me_path, renew_path, principal_kind,
):
    idle_ttl_days = 2
    absolute_ttl_days = 30 if cookie == ADMIN_COOKIE else 365
    if cookie == ADMIN_COOKIE:
        monkeypatch.setattr(settings, "backoffice_browser_session_idle_ttl_days", idle_ttl_days)
        monkeypatch.setattr(settings, "backoffice_browser_session_absolute_ttl_days", absolute_ttl_days)
    else:
        monkeypatch.setattr(settings, "customer_browser_session_idle_ttl_days", idle_ttl_days)
        monkeypatch.setattr(settings, "customer_browser_session_absolute_ttl_days", absolute_ttl_days)

    async with AsyncClient(transport=ASGITransport(app=account_app), base_url=ORIGIN) as client:
        login = await client.post(login_path, json=login_body, headers={"Origin": ORIGIN})
        assert login.status_code == 200
        token = client.cookies.get(cookie)
        refresh_token = client.cookies.get(refresh_cookie_name(cookie))
        assert token and refresh_token
        profile = await client.get(me_path)
        assert profile.status_code == 200
        headers = {
            "Origin": ORIGIN,
            "X-Expected-Principal": f"{principal_kind}:{profile.json()['id']}",
        }

        async with database() as session:
            row = await session.scalar(select(AccountSession).where(AccountSession.token_hash == token_hash(refresh_token)))
            assert row is not None
            row.expires_at = datetime.now(UTC) + timedelta(days=idle_ttl_days, minutes=-90)
            original_expiry = row.expires_at
            original_absolute_expiry = row.absolute_expires_at
            await session.commit()

        metadata_check = await client.post(renew_path, json={"recent_user_activity": False}, headers=headers)
        assert metadata_check.status_code == 200
        assert "set-cookie" not in metadata_check.headers
        assert metadata_check.headers["cache-control"] == "no-store, private"
        metadata = metadata_check.json()
        assert datetime.fromisoformat(metadata["idle_expires_at"]) == datetime.fromisoformat(login.json()["idle_expires_at"])
        assert datetime.fromisoformat(metadata["absolute_expires_at"]) == original_absolute_expiry
        assert datetime.fromisoformat(metadata["access_expires_at"]) > datetime.now(UTC)

        expire_access_cookie(client, cookie)
        renewed = await client.post(
            renew_path,
            json={"recent_user_activity": False},
            headers={**headers, "X-Refresh-Id": "refresh-test-request-0001"},
        )
        assert renewed.status_code == 200
        assert "set-cookie" in renewed.headers
        body = renewed.json()
        assert datetime.fromisoformat(body["idle_expires_at"]) == original_expiry
        assert datetime.fromisoformat(body["absolute_expires_at"]) == original_absolute_expiry
        assert datetime.fromisoformat(body["access_expires_at"]) > datetime.now(UTC)

        expire_access_cookie(client, cookie)
        renewed_activity = await client.post(
            renew_path,
            json={"recent_user_activity": True},
            headers={**headers, "X-Refresh-Id": "refresh-test-request-0002"},
        )
        assert renewed_activity.status_code == 200 and "set-cookie" in renewed_activity.headers
        renewed_expiry = datetime.fromisoformat(renewed_activity.json()["idle_expires_at"])
        assert renewed_expiry > original_expiry

        throttled = await client.post(renew_path, json={"recent_user_activity": True}, headers=headers)
        assert throttled.status_code == 200
        assert "set-cookie" not in throttled.headers
        assert datetime.fromisoformat(throttled.json()["idle_expires_at"]) == renewed_expiry
        assert client.cookies.get(cookie) != token

        invalid_signal = await client.post(renew_path, json={"recent_user_activity": "true"}, headers=headers)
        assert invalid_signal.status_code == 422


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("cookie", "login_path", "login_body", "me_path", "renew_path", "principal_kind"),
    BROWSER_RENEW_CASES,
)
async def test_browser_session_renewal_is_safe_across_tabs(
    account_app, database, monkeypatch, cookie, login_path, login_body, me_path, renew_path, principal_kind,
):
    idle_ttl_days = 2
    if cookie == ADMIN_COOKIE:
        monkeypatch.setattr(settings, "backoffice_browser_session_idle_ttl_days", idle_ttl_days)
    else:
        monkeypatch.setattr(settings, "customer_browser_session_idle_ttl_days", idle_ttl_days)

    async with (
        AsyncClient(transport=ASGITransport(app=account_app), base_url=ORIGIN) as tab_a,
        AsyncClient(transport=ASGITransport(app=account_app), base_url=ORIGIN) as tab_b,
    ):
        login = await tab_a.post(login_path, json=login_body, headers={"Origin": ORIGIN})
        assert login.status_code == 200
        token = tab_a.cookies.get(cookie)
        tab_b.cookies.set(cookie, token, domain="soulcuts.test", path="/")
        refresh_token = tab_a.cookies.get(refresh_cookie_name(cookie))
        tab_b.cookies.set(refresh_cookie_name(cookie), refresh_token, domain="soulcuts.test", path="/")
        profile = await tab_a.get(me_path)
        expected = f"{principal_kind}:{profile.json()['id']}"
        headers = {"Origin": ORIGIN, "X-Expected-Principal": expected}
        async with database() as session:
            row = await session.scalar(select(AccountSession).where(AccountSession.token_hash == token_hash(refresh_token)))
            assert row is not None
            row.expires_at = datetime.now(UTC) + timedelta(days=idle_ttl_days, minutes=-90)
            original_expiry = row.expires_at
            await session.commit()

        renewals = await asyncio.wait_for(asyncio.gather(
            tab_a.post(renew_path, json={"recent_user_activity": True}, headers=headers),
            tab_b.post(renew_path, json={"recent_user_activity": True}, headers=headers),
        ), timeout=10)
        assert [response.status_code for response in renewals] == [200, 200]
        assert all("set-cookie" not in response.headers for response in renewals)
        assert renewals[0].json()["access_expires_at"] == renewals[1].json()["access_expires_at"]
        assert renewals[0].json()["idle_expires_at"] == renewals[1].json()["idle_expires_at"]
        async with database() as session:
            row = await session.scalar(select(AccountSession).where(AccountSession.token_hash == token_hash(refresh_token)))
            assert row is not None
            assert row.expires_at == original_expiry


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("cookie", "login_path", "login_body", "me_path", "renew_path", "principal_kind"),
    BROWSER_RENEW_CASES,
)
async def test_browser_session_renewal_stops_at_absolute_cap(
    account_app, database, monkeypatch, cookie, login_path, login_body, me_path, renew_path, principal_kind,
):
    idle_ttl_days = 2
    if cookie == ADMIN_COOKIE:
        monkeypatch.setattr(settings, "backoffice_browser_session_idle_ttl_days", idle_ttl_days)
    else:
        monkeypatch.setattr(settings, "customer_browser_session_idle_ttl_days", idle_ttl_days)

    async with AsyncClient(transport=ASGITransport(app=account_app), base_url=ORIGIN) as client:
        login = await client.post(login_path, json=login_body, headers={"Origin": ORIGIN})
        assert login.status_code == 200
        token = client.cookies.get(cookie)
        refresh_token = client.cookies.get(refresh_cookie_name(cookie))
        profile = await client.get(me_path)
        headers = {
            "Origin": ORIGIN,
            "X-Expected-Principal": f"{principal_kind}:{profile.json()['id']}",
        }
        async with database() as session:
            row = await session.scalar(select(AccountSession).where(AccountSession.token_hash == token_hash(refresh_token)))
            assert row is not None
            row.absolute_expires_at = datetime.now(UTC) + timedelta(hours=2)
            row.expires_at = row.absolute_expires_at - timedelta(minutes=30)
            absolute_expiry = row.absolute_expires_at
            await session.commit()

        expire_access_cookie(client, cookie)
        renewal = await client.post(
            renew_path,
            json={"recent_user_activity": True},
            headers={**headers, "X-Refresh-Id": "refresh-test-cap-00001"},
        )
        assert renewal.status_code == 200
        assert "set-cookie" in renewal.headers
        assert datetime.fromisoformat(renewal.json()["idle_expires_at"]) == absolute_expiry
        assert datetime.fromisoformat(renewal.json()["absolute_expires_at"]) == absolute_expiry


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("cookie", "login_path", "login_body", "me_path", "renew_path", "principal_kind"),
    BROWSER_RENEW_CASES,
)
async def test_browser_session_renewal_requires_origin_and_bound_principal(
    account_app, cookie, login_path, login_body, me_path, renew_path, principal_kind,
):
    async with AsyncClient(transport=ASGITransport(app=account_app), base_url=ORIGIN) as client:
        login = await client.post(login_path, json=login_body, headers={"Origin": ORIGIN})
        assert login.status_code == 200
        profile = await client.get(me_path)
        principal_id = profile.json()["id"]

        wrong_origin = await client.post(
            renew_path,
            json={"recent_user_activity": True},
            headers={"Origin": "https://sibling.soulcuts.test", "X-Expected-Principal": f"{principal_kind}:{principal_id}"},
        )
        assert wrong_origin.status_code == 403
        assert wrong_origin.headers["cache-control"] == "no-store, private"

        missing_principal = await client.post(
            renew_path,
            json={"recent_user_activity": True},
            headers={"Origin": ORIGIN},
        )
        assert missing_principal.status_code == 200
        assert "set-cookie" not in missing_principal.headers
        assert missing_principal.json()["session_generation"] == login.json()["session_generation"]

        changed_principal = await client.post(
            renew_path,
            json={"recent_user_activity": True},
            headers={"Origin": ORIGIN, "X-Expected-Principal": f"{principal_kind}:{principal_id + 1}"},
        )
        assert changed_principal.status_code == 409
        assert "no-store" in changed_principal.headers["cache-control"]

        expire_access_cookie(client, cookie)
        cold_bootstrap = await client.post(
            renew_path,
            json={"recent_user_activity": False},
            headers={"Origin": ORIGIN, "X-Refresh-Id": "refresh-cold-bootstrap-0001"},
        )
        assert cold_bootstrap.status_code == 200 and "set-cookie" in cold_bootstrap.headers
        assert cold_bootstrap.json()["session_generation"] == login.json()["session_generation"]


@pytest.mark.anyio
async def test_invalid_or_wrong_scope_customer_cookie_does_not_downgrade_to_guest_or_bearer(
    account_app, database,
):
    async with AsyncClient(transport=ASGITransport(app=account_app), base_url=ORIGIN) as customer_client:
        login = await customer_client.post(
            "/public/customers/auth/verify-session",
            json={"phone": PHONE, "otp_code": CODE},
            headers={"Origin": ORIGIN},
        )
        assert login.status_code == 200
        customer_id = login.json()["customer"]["id"]
        expected = {"X-Expected-Principal": f"customer:{customer_id}"}
        async with database() as session:
            customer = await session.get(Customer, customer_id)
            bearer = CustomerAuthService().issue_access_token(customer)

        customer_client.cookies.set(CUSTOMER_COOKIE, "invalid-access-cookie", domain="soulcuts.test", path="/")
        invalid_access = await customer_client.get(
            "/test/optional-customer", headers={"Authorization": f"Bearer {bearer}", **expected},
        )
        assert invalid_access.status_code == 401
        assert invalid_access.json()["detail"]["code"] == "access_token_expired"
        assert "set-cookie" not in invalid_access.headers

        renewed = await customer_client.post(
            "/public/customers/auth/session/renew",
            json={"recent_user_activity": False},
            headers={"Origin": ORIGIN, **expected, "X-Refresh-Id": "refresh-invalid-access-0001"},
        )
        assert renewed.status_code == 200 and "set-cookie" in renewed.headers

        async with AsyncClient(transport=ASGITransport(app=account_app), base_url=ORIGIN) as admin_client:
            admin_login = await admin_client.post(
                "/backoffice/auth/session",
                json={"username": USERNAME, "password": PASSWORD},
                headers={"Origin": ORIGIN},
            )
            assert admin_login.status_code == 200
            customer_client.cookies.set(
                CUSTOMER_COOKIE, admin_client.cookies.get(ADMIN_COOKIE), domain="soulcuts.test", path="/",
            )

        wrong_scope = await customer_client.get(
            "/test/optional-customer", headers={"Authorization": f"Bearer {bearer}", **expected},
        )
        assert wrong_scope.status_code == 401
        assert wrong_scope.json()["detail"]["code"] == "access_token_expired"
        assert "set-cookie" not in wrong_scope.headers
        rejected_renewal = await customer_client.post(
            "/public/customers/auth/session/renew",
            json={"recent_user_activity": False},
            headers={"Origin": ORIGIN, **expected, "X-Refresh-Id": "refresh-wrong-scope-0001"},
        )
        assert rejected_renewal.status_code == 409
        assert "set-cookie" not in rejected_renewal.headers


@pytest.mark.anyio
@pytest.mark.parametrize("invalid_state", ["idle_expired", "revoked", "principal_version_changed"])
@pytest.mark.parametrize(
    ("cookie", "login_path", "login_body", "me_path", "renew_path", "principal_kind"),
    BROWSER_RENEW_CASES,
)
async def test_browser_session_renewal_rejects_expired_or_revoked_state(
    account_app, database, cookie, login_path, login_body, me_path, renew_path, principal_kind, invalid_state,
):
    async with AsyncClient(transport=ASGITransport(app=account_app), base_url=ORIGIN) as client:
        login = await client.post(login_path, json=login_body, headers={"Origin": ORIGIN})
        assert login.status_code == 200
        token = client.cookies.get(cookie)
        refresh_token = client.cookies.get(refresh_cookie_name(cookie))
        profile = await client.get(me_path)
        principal_id = profile.json()["id"]
        async with database() as session:
            row = await session.scalar(select(AccountSession).where(AccountSession.token_hash == token_hash(refresh_token)))
            assert row is not None
            if invalid_state == "idle_expired":
                row.expires_at = datetime.now(UTC) - timedelta(seconds=1)
            elif invalid_state == "revoked":
                await session.delete(row)
            elif cookie == ADMIN_COOKIE:
                user = await session.get(AdminUser, principal_id)
                assert user is not None
                user.session_version += 1
            else:
                user = await session.get(Customer, principal_id)
                assert user is not None
                user.session_version += 1
            await session.commit()

        expire_access_cookie(client, cookie)
        renewal = await client.post(
            renew_path,
            json={"recent_user_activity": True},
            headers={
                "Origin": ORIGIN,
                "X-Expected-Principal": f"{principal_kind}:{principal_id}",
                "X-Refresh-Id": "refresh-test-invalid-00001",
            },
        )
        assert renewal.status_code == 401
        assert "set-cookie" not in renewal.headers
        assert "no-store" in renewal.headers["cache-control"]


@pytest.mark.anyio
async def test_customer_session_logout_racing_renew_does_not_restore_session(account_app, database, monkeypatch):
    monkeypatch.setattr(settings, "customer_browser_session_idle_ttl_days", 2)
    async with (
        AsyncClient(transport=ASGITransport(app=account_app), base_url=ORIGIN) as tab_a,
        AsyncClient(transport=ASGITransport(app=account_app), base_url=ORIGIN) as tab_b,
    ):
        login = await tab_a.post(
            "/public/customers/auth/verify-session",
            json={"phone": PHONE, "otp_code": CODE},
            headers={"Origin": ORIGIN},
        )
        assert login.status_code == 200
        token = tab_a.cookies.get(CUSTOMER_COOKIE)
        refresh_token = tab_a.cookies.get(CUSTOMER_REFRESH_COOKIE)
        customer_id = login.json()["customer"]["id"]
        tab_b.cookies.set(CUSTOMER_COOKIE, token, domain="soulcuts.test", path="/")
        tab_b.cookies.set(CUSTOMER_REFRESH_COOKIE, refresh_token, domain="soulcuts.test", path="/")
        async with database() as session:
            row = await session.scalar(select(AccountSession).where(AccountSession.token_hash == token_hash(refresh_token)))
            assert row is not None
            row.expires_at = datetime.now(UTC) + timedelta(days=2, minutes=-90)
            await session.commit()

        headers = {"Origin": ORIGIN, "X-Expected-Principal": f"customer:{customer_id}"}
        logout, renewal = await asyncio.wait_for(asyncio.gather(
            tab_a.post("/public/customers/auth/logout", headers=headers),
            tab_b.post(
                "/public/customers/auth/session/renew",
                json={"recent_user_activity": True},
                headers=headers,
            ),
        ), timeout=10)
        assert logout.status_code == 204
        assert renewal.status_code == 200
        assert "set-cookie" in logout.headers
        assert "set-cookie" not in renewal.headers
        async with database() as session:
            assert await session.scalar(
                select(AccountSession.token_hash).where(AccountSession.token_hash == token_hash(refresh_token))
            ) is None
        expire_access_cookie(tab_b, CUSTOMER_COOKIE)
        denied = await tab_b.get(
            "/public/customers/me",
            headers={"X-Expected-Principal": f"customer:{customer_id}"},
        )
        assert denied.status_code == 401
        assert denied.json()["detail"]["code"] == "access_token_expired"


@pytest.mark.anyio
@pytest.mark.parametrize("change", ["expire_session", "deactivate_principal"])
@pytest.mark.parametrize(
    ("cookie", "login_path", "login_body", "me_path", "renew_path", "principal_kind"),
    BROWSER_RENEW_CASES,
)
async def test_browser_session_renewal_rechecks_expiry_and_principal_after_lock(
    account_app, database, monkeypatch, cookie, login_path, login_body, me_path, renew_path, principal_kind, change,
):
    if cookie == ADMIN_COOKIE:
        monkeypatch.setattr(settings, "backoffice_browser_session_idle_ttl_days", 2)
    else:
        monkeypatch.setattr(settings, "customer_browser_session_idle_ttl_days", 2)
    async with AsyncClient(transport=ASGITransport(app=account_app), base_url=ORIGIN) as client:
        login = await client.post(login_path, json=login_body, headers={"Origin": ORIGIN})
        assert login.status_code == 200
        token = client.cookies.get(cookie)
        refresh_token = client.cookies.get(refresh_cookie_name(cookie))
        profile = await client.get(me_path)
        principal_id = profile.json()["id"]
        expected = {"Origin": ORIGIN, "X-Expected-Principal": f"{principal_kind}:{principal_id}"}
        principal_model = AdminUser if cookie == ADMIN_COOKIE else Customer
        table_name = "admin_users" if cookie == ADMIN_COOKIE else "customers"

        expire_access_cookie(client, cookie)
        async with database() as locker:
            await locker.begin()
            locked_principal = await locker.scalar(
                select(principal_model).where(principal_model.id == principal_id).with_for_update()
            )
            assert locked_principal is not None
            renewal_task = asyncio.create_task(client.post(
                renew_path,
                json={"recent_user_activity": True},
                headers={**expected, "X-Refresh-Id": "refresh-test-lock-00001"},
            ))
            try:
                deadline = asyncio.get_running_loop().time() + 5
                blocked = False
                while asyncio.get_running_loop().time() < deadline:
                    async with database() as observer:
                        blocked = bool(await observer.scalar(text(
                            "SELECT EXISTS (SELECT 1 FROM pg_stat_activity "
                            "WHERE wait_event_type = 'Lock' AND query ILIKE :table_match "
                            "AND query ILIKE '%FOR UPDATE%' AND pid <> pg_backend_pid())"
                        ).bindparams(table_match=f"%FROM {table_name}%")))
                    if blocked:
                        break
                    await asyncio.sleep(0.01)
                assert blocked, "renew request did not wait for the principal row lock"

                if change == "expire_session":
                    async with database() as session:
                        row = await session.scalar(select(AccountSession).where(
                            AccountSession.token_hash == token_hash(refresh_token)
                        ))
                        assert row is not None
                        row.expires_at = datetime.now(UTC) - timedelta(seconds=1)
                        await session.commit()
                else:
                    locked_principal.is_active = False
                    locked_principal.session_version += 1
                await locker.commit()
                renewal = await asyncio.wait_for(renewal_task, timeout=5)
            finally:
                if locker.in_transaction():
                    await locker.rollback()
                if not renewal_task.done():
                    renewal_task.cancel()
                    await asyncio.gather(renewal_task, return_exceptions=True)

        assert renewal.status_code == 401
        assert "set-cookie" not in renewal.headers
        async with database() as session:
            row = await session.scalar(
                select(AccountSession).where(AccountSession.token_hash == token_hash(refresh_token))
            )
            assert row is not None
            if change == "expire_session":
                assert row.expires_at < datetime.now(UTC)
            else:
                assert row.expires_at > datetime.now(UTC)


@pytest.mark.anyio
async def test_customer_binding_rejects_stale_tab_without_clearing_cookie(account_app, database):
    async with AsyncClient(transport=ASGITransport(app=account_app), base_url=ORIGIN) as guest:
        assert (await guest.get("/test/optional-customer")).json() == {"id": None}
        guest_mismatch = await guest.get(
            "/test/optional-customer", headers={"X-Expected-Principal": "customer:123"},
        )
        assert guest_mismatch.status_code == 409
        assert guest_mismatch.json()["detail"] == "principal_context_changed"
        assert "set-cookie" not in guest_mismatch.headers

    async with (
        AsyncClient(transport=ASGITransport(app=account_app), base_url=ORIGIN) as client_a,
        AsyncClient(transport=ASGITransport(app=account_app), base_url=ORIGIN) as client_b,
    ):
        login_a = await client_a.post(
            "/public/customers/auth/verify-session",
            json={"phone": PHONE, "otp_code": CODE},
            headers={"Origin": ORIGIN},
        )
        login_b = await client_b.post(
            "/public/customers/auth/verify-session",
            json={"phone": OTHER_PHONE, "otp_code": CODE},
            headers={"Origin": ORIGIN},
        )
        assert login_a.status_code == login_b.status_code == 200
        customer_a = login_a.json()["customer"]["id"]
        customer_b = login_b.json()["customer"]["id"]
        assert customer_a != customer_b
        cookie_b = client_b.cookies.get(CUSTOMER_COOKIE)
        assert cookie_b
        client_a.cookies.set(CUSTOMER_COOKIE, cookie_b, domain="soulcuts.test", path="/")
        stale = {"Origin": ORIGIN, "X-Expected-Principal": f"customer:{customer_a}"}

        changed = await client_a.patch("/public/customers/me", json={"name": "stale tab write"}, headers=stale)
        assert changed.status_code == 409 and changed.json()["detail"] == "principal_context_changed"
        assert changed.headers["cache-control"] == "no-store"
        assert "set-cookie" not in changed.headers
        assert client_a.cookies.get(CUSTOMER_COOKIE) == cookie_b
        assert (await client_a.get("/test/optional-customer", headers=stale)).status_code == 409

        bootstrap = await client_a.get("/public/customers/me")
        assert bootstrap.status_code == 200 and bootstrap.json()["id"] == customer_b
        bootstrap_stale = await client_a.get("/public/customers/me", headers=stale)
        assert bootstrap_stale.status_code == 409
        assert bootstrap_stale.json()["detail"] == "principal_context_changed"
        assert "set-cookie" not in bootstrap_stale.headers

        logout_stale = await client_a.post("/public/customers/auth/logout", headers=stale)
        assert logout_stale.status_code == 409
        assert "set-cookie" not in logout_stale.headers
        assert client_a.cookies.get(CUSTOMER_COOKIE) == cookie_b
        assert (await client_b.get(
            "/test/protected-customer",
            headers={"X-Expected-Principal": f"customer:{customer_b}"},
        )).json() == {"id": customer_b}

        async with database() as session:
            customer = await session.get(Customer, customer_b)
            assert customer is not None and customer.name != "stale tab write"

        logged_out = await client_b.post(
            "/public/customers/auth/logout",
            headers={"Origin": ORIGIN, "X-Expected-Principal": f"customer:{customer_b}"},
        )
        assert logged_out.status_code == 204 and "set-cookie" in logged_out.headers
        logout_without_cookie = await client_b.post(
            "/public/customers/auth/logout",
            headers={"Origin": ORIGIN, "X-Expected-Principal": f"customer:{customer_b}"},
        )
        assert logout_without_cookie.status_code == 204
        assert "set-cookie" not in logout_without_cookie.headers
        no_op_logout = await client_b.post(
            "/public/customers/auth/logout", headers={"Origin": ORIGIN},
        )
        assert no_op_logout.status_code == 204 and "set-cookie" not in no_op_logout.headers
        client_b.cookies.set(CUSTOMER_COOKIE, cookie_b, domain="soulcuts.test", path="/")
        expire_access_cookie(client_b, CUSTOMER_COOKIE)
        invalid_cookie_logout = await client_b.post(
            "/public/customers/auth/logout",
            headers={"Origin": ORIGIN, "X-Expected-Principal": f"customer:{customer_b}"},
        )
        assert invalid_cookie_logout.status_code == 204
        assert "set-cookie" in invalid_cookie_logout.headers
        client_b.cookies.set(CUSTOMER_COOKIE, cookie_b, domain="soulcuts.test", path="/")
        expire_access_cookie(client_b, CUSTOMER_COOKIE)
        expired_customer_cookie = client_b.cookies.get(CUSTOMER_COOKIE)
        async with database() as session:
            customer = await session.get(Customer, customer_b)
            bearer_token = CustomerAuthService().issue_access_token(customer)
        invalid_optional = await client_b.get(
            "/test/optional-customer",
            headers={"Authorization": f"Bearer {bearer_token}",
                     "X-Expected-Principal": f"customer:{customer_b}"},
        )
        assert invalid_optional.status_code == 401
        assert invalid_optional.json()["detail"] == "Could not validate credentials"
        assert "set-cookie" not in invalid_optional.headers
        invalid_expected = await client_b.get(
            "/test/optional-customer", headers={"X-Expected-Principal": f"customer:{customer_b}"},
        )
        assert invalid_expected.status_code == 401
        assert invalid_expected.json()["detail"] == "Could not validate credentials"
        assert "set-cookie" not in invalid_expected.headers
        invalid_protected = await client_b.get(
            "/test/protected-customer", headers={"Authorization": f"Bearer {bearer_token}",
                                                  "X-Expected-Principal": f"customer:{customer_b}"},
        )
        assert invalid_protected.status_code == 401
        assert "set-cookie" not in invalid_protected.headers
        invalid_csrf = await client_b.post("/test/optional-customer-post")
        assert invalid_csrf.status_code == 403
        assert "set-cookie" not in invalid_csrf.headers
        assert client_b.cookies.get(CUSTOMER_COOKIE) == expired_customer_cookie

        async with AsyncClient(transport=ASGITransport(app=account_app), base_url=ORIGIN) as bearer_client:
            bearer_response = await bearer_client.get(
                "/test/protected-customer",
                headers={
                    "Authorization": f"Bearer {bearer_token}",
                    "X-Expected-Principal": "customer:999",
                },
            )
        assert bearer_response.status_code == 200
        assert bearer_response.json() == {"id": customer_b}


@pytest.mark.anyio
async def test_revoked_customer_cookie_is_guest_only_on_optional_routes(account_app, database):
    async with AsyncClient(transport=ASGITransport(app=account_app), base_url=ORIGIN) as client:
        login = await client.post(
            "/public/customers/auth/verify-session",
            json={"phone": PHONE, "otp_code": CODE},
            headers={"Origin": ORIGIN},
        )
        assert login.status_code == 200
        customer_id = login.json()["customer"]["id"]
        assert client.cookies.get(CUSTOMER_COOKIE)

        active_unbound = await client.get("/test/optional-customer")
        assert active_unbound.status_code == 409
        assert active_unbound.json()["detail"] == "principal_context_changed"
        assert "set-cookie" not in active_unbound.headers

        async with database() as session:
            customer = await session.get(Customer, customer_id)
            customer.session_version += 1
            await session.commit()
            bearer_token = CustomerAuthService().issue_access_token(customer)

        active_until_access_expiry = await client.get(
            "/test/optional-customer",
            headers={"Authorization": f"Bearer {bearer_token}",
                     "X-Expected-Principal": f"customer:{customer_id}"},
        )
        assert active_until_access_expiry.status_code == 200
        assert active_until_access_expiry.json() == {"id": customer_id}
        assert "set-cookie" not in active_until_access_expiry.headers
        assert client.cookies.get(CUSTOMER_COOKIE) is not None
        expire_access_cookie(client, CUSTOMER_COOKIE)

        access_expired = await client.get(
            "/test/optional-customer", headers={"X-Expected-Principal": f"customer:{customer_id}"},
        )
        assert access_expired.status_code == 401
        assert access_expired.json()["detail"]["code"] == "access_token_expired"
        assert "set-cookie" not in access_expired.headers

        revoked_protected = await client.get(
            "/test/protected-customer",
            headers={"Authorization": f"Bearer {bearer_token}",
                     "X-Expected-Principal": f"customer:{customer_id}"},
        )
        assert revoked_protected.status_code == 401
        assert revoked_protected.json()["detail"]["code"] == "access_token_expired"
        assert "set-cookie" not in revoked_protected.headers

        revoked_csrf = await client.post("/test/optional-customer-post")
        assert revoked_csrf.status_code == 403
        assert "set-cookie" not in revoked_csrf.headers


@pytest.mark.anyio
async def test_payment_customer_guard_rejects_stale_session_version(database):
    async with database() as session:
        customer = Customer(name="Synthetic payment owner", phone=OTHER_PHONE, is_active=True)
        session.add(customer)
        await session.commit()
        principal = CustomerPrincipal(
            id=customer.id,
            session_version=customer.session_version,
            is_active=True,
            is_verified=False,
        )

    async with database() as session:
        assert (await live_customer(session, principal)).id == principal.id
        await session.rollback()

    async with database() as session:
        customer = await session.get(Customer, principal.id)
        customer.session_version += 1
        await session.commit()

    async with database() as session:
        with pytest.raises(HTTPException) as exc_info:
            await live_customer(session, principal)
        assert exc_info.value.status_code == 401


@pytest.mark.anyio
async def test_authenticated_online_payment_http_checks_live_customer_and_replays_safely(
    database, checkout_dependencies, online, monkeypatch,
):
    monkeypatch.setattr(settings, "cors_origins", [ORIGIN])
    now = datetime.now(UTC)
    async with database() as session:
        await session.execute(text("""
            CREATE FUNCTION shop_online_cancel_eligible(oid integer) RETURNS boolean
            LANGUAGE sql STABLE AS $$ SELECT false $$
        """))
        session.add_all([
            AdminUser(id=1, email="payment-operator@example.test", hashed_password="unused",
                      is_active=True, is_superuser=True),
            Customer(name="Synthetic payment owner", phone=OTHER_PHONE, is_active=True,
                     phone_verified_at=now),
        ])
        await session.commit()
        customer = await session.scalar(select(Customer).where(Customer.phone == OTHER_PHONE))
        customer_id = customer.id
        bearer = CustomerAuthService().issue_access_token(customer)
        browser_access = issue_customer_access_token(
            customer,
            session_generation="b" * 32,
            expires_at=now + timedelta(minutes=10),
            idle_expires_at=now + timedelta(days=30),
            absolute_expires_at=now + timedelta(days=365),
        )

    async def create_owned_order() -> int:
        order_id, _ = await seed_shop_order(database, method="onlineCard")
        async with database() as session:
            order = await session.get(Order, order_id)
            order.customer_id = customer_id
            await session.commit()
        return order_id

    bearer_order = await create_owned_order()
    browser_order = await create_owned_order()
    app = FastAPI()
    app.include_router(shop_payment_router)

    async def db():
        async with database() as session:
            yield session

    app.dependency_overrides[get_db_session] = db
    async with AsyncClient(transport=ASGITransport(app=app), base_url=ORIGIN) as client:
        bearer_headers = {"Authorization": f"Bearer {bearer}", "Idempotency-Key": str(uuid4())}
        bearer_first = await client.post(f"/orders/{bearer_order}/online-payment", json={}, headers=bearer_headers)
        bearer_replay = await client.post(f"/orders/{bearer_order}/online-payment", json={}, headers=bearer_headers)
        assert bearer_first.status_code == 200 and bearer_replay.status_code == 200, bearer_first.text
        assert bearer_replay.json() == bearer_first.json()
        assert online["posts"] == 1

        browser_headers = {
            "Origin": ORIGIN,
            "Cookie": f"{CUSTOMER_COOKIE}={browser_access}",
            "X-Expected-Principal": f"customer:{customer_id}",
            "Idempotency-Key": str(uuid4()),
        }
        browser_first = await client.post(f"/orders/{browser_order}/online-payment", json={}, headers=browser_headers)
        browser_replay = await client.post(f"/orders/{browser_order}/online-payment", json={}, headers=browser_headers)
        assert browser_first.status_code == 200 and browser_replay.status_code == 200
        assert browser_replay.json() == browser_first.json()
        assert online["posts"] == 2

        async with database() as session:
            customer = await session.get(Customer, customer_id)
            customer.session_version += 1
            await session.commit()
        revoked_replay = await client.post(
            f"/orders/{browser_order}/online-payment", json={}, headers=browser_headers,
        )
        assert revoked_replay.status_code == 401
        assert online["posts"] == 2


@pytest.mark.anyio
async def test_admin_and_master_binding_reject_stale_tab_and_preserve_bearer(account_app, database):
    async with AsyncClient(transport=ASGITransport(app=account_app), base_url=ORIGIN) as guest:
        assert (await guest.get("/test/optional-admin")).json() == {"id": None}
        guest_mismatch = await guest.get(
            "/test/optional-admin", headers={"X-Expected-Principal": "admin:123"},
        )
        assert guest_mismatch.status_code == 409
        assert guest_mismatch.json()["detail"] == "principal_context_changed"
        assert "set-cookie" not in guest_mismatch.headers

    async with database() as session:
        admin_b = AdminUser(
            email="barber@example.com",
            hashed_password=get_password_hash(PASSWORD),
            is_active=True,
            is_superuser=False,
        )
        session.add(admin_b)
        await session.flush()
        master = Master(admin_user_id=admin_b.id, full_name="Synthetic Barber")
        session.add(master)
        await session.commit()
        master_id = master.id

    async with (
        AsyncClient(transport=ASGITransport(app=account_app), base_url=ORIGIN) as client_a,
        AsyncClient(transport=ASGITransport(app=account_app), base_url=ORIGIN) as client_b,
    ):
        login_a = await client_a.post(
            "/backoffice/auth/session",
            json={"username": USERNAME, "password": PASSWORD},
            headers={"Origin": ORIGIN},
        )
        login_b = await client_b.post(
            "/backoffice/auth/session",
            json={"username": "barber@example.com", "password": PASSWORD},
            headers={"Origin": ORIGIN},
        )
        assert login_a.status_code == login_b.status_code == 200
        admin_a = (await client_a.get("/backoffice/auth/me")).json()["id"]
        admin_b_id = (await client_b.get("/backoffice/auth/me")).json()["id"]
        assert admin_a != admin_b_id
        cookie_b = client_b.cookies.get(ADMIN_COOKIE)
        assert cookie_b
        client_a.cookies.set(ADMIN_COOKIE, cookie_b, domain="soulcuts.test", path="/")
        stale = {"Origin": ORIGIN, "X-Expected-Principal": f"admin:{admin_a}"}

        for path in ("/test/protected-admin", "/test/optional-admin", "/test/protected-master"):
            response = await client_a.get(path, headers=stale)
            assert response.status_code == 409, (path, response.text)
            assert response.json()["detail"] == "principal_context_changed"
            assert response.headers["cache-control"] == "no-store"
            assert "set-cookie" not in response.headers
        bootstrap = await client_a.get("/backoffice/auth/me")
        assert bootstrap.status_code == 200 and bootstrap.json()["id"] == admin_b_id
        stale_bootstrap = await client_a.get("/backoffice/auth/me", headers=stale)
        assert stale_bootstrap.status_code == 409
        assert "set-cookie" not in stale_bootstrap.headers

        logout_stale = await client_a.delete("/backoffice/auth/session", headers=stale)
        assert logout_stale.status_code == 409
        assert "set-cookie" not in logout_stale.headers
        assert client_a.cookies.get(ADMIN_COOKIE) == cookie_b
        expected_b = {"X-Expected-Principal": f"admin:{admin_b_id}"}
        assert (await client_b.get("/test/protected-admin", headers=expected_b)).json() == {"id": admin_b_id}
        assert (await client_b.get("/test/protected-master", headers=expected_b)).json() == {"id": master_id}

        logged_out = await client_b.delete(
            "/backoffice/auth/session",
            headers={"Origin": ORIGIN, **expected_b},
        )
        assert logged_out.status_code == 204 and "set-cookie" in logged_out.headers
        logout_without_cookie = await client_b.delete(
            "/backoffice/auth/session",
            headers={"Origin": ORIGIN, **expected_b},
        )
        assert logout_without_cookie.status_code == 204
        assert "set-cookie" not in logout_without_cookie.headers
        no_op_logout = await client_b.delete(
            "/backoffice/auth/session", headers={"Origin": ORIGIN},
        )
        assert no_op_logout.status_code == 204 and "set-cookie" not in no_op_logout.headers
        client_b.cookies.set(ADMIN_COOKIE, cookie_b, domain="soulcuts.test", path="/")
        invalid_cookie_logout = await client_b.delete(
            "/backoffice/auth/session",
            headers={"Origin": ORIGIN, **expected_b},
        )
        assert invalid_cookie_logout.status_code == 204
        assert "set-cookie" in invalid_cookie_logout.headers
        client_b.cookies.set(ADMIN_COOKIE, cookie_b, domain="soulcuts.test", path="/")
        expire_access_cookie(client_b, ADMIN_COOKIE)
        expired_admin_cookie = client_b.cookies.get(ADMIN_COOKIE)
        invalid_optional = await client_b.get("/test/optional-admin", headers=expected_b)
        assert invalid_optional.status_code == 401
        assert "set-cookie" not in invalid_optional.headers
        assert client_b.cookies.get(ADMIN_COOKIE) == expired_admin_cookie

        assert (await client_b.post("/backoffice/auth/login", data={
            "username": "barber@example.com", "password": PASSWORD,
        })).status_code == 404


@pytest.mark.anyio
async def test_legacy_admin_token_endpoints_are_removed(account_app):
    async with AsyncClient(transport=ASGITransport(app=account_app), base_url=ORIGIN) as client:
        login = await client.post("/backoffice/auth/login", data={"username": USERNAME, "password": PASSWORD})
        refresh = await client.post("/backoffice/auth/refresh", json={"refresh_token": "unused"})
        assert login.status_code == refresh.status_code == 404


@pytest.mark.anyio
@pytest.mark.parametrize("change", ["password", "role"])
async def test_admin_epoch_change_revokes_browser_sessions(account_app, database, change):
    async with AsyncClient(transport=ASGITransport(app=account_app), base_url=ORIGIN) as browser_client:
        browser_login = await browser_client.post(
            "/backoffice/auth/session",
            json={"username": USERNAME, "password": PASSWORD},
            headers={"Origin": ORIGIN},
        )
        assert browser_login.status_code == 200
        browser_principal_id = (await browser_client.get("/backoffice/auth/me")).json()["id"]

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
            assert "set-cookie" not in denied.headers
            expire_access_cookie(revoked_browser, ADMIN_COOKIE)
            browser_refresh = await revoked_browser.post(
                "/backoffice/auth/session/renew",
                json={"recent_user_activity": False},
                headers={
                    "Origin": ORIGIN,
                    "X-Expected-Principal": f"admin:{browser_principal_id}",
                    "X-Refresh-Id": "refresh-test-password-0001",
                },
            )
            assert browser_refresh.status_code == 401
            assert browser_refresh.json()["detail"]["code"] == "session_expired"
            assert "set-cookie" not in browser_refresh.headers

        async with AsyncClient(transport=ASGITransport(app=account_app), base_url=ORIGIN) as new_browser_client:
            new_browser = await new_browser_client.post(
                "/backoffice/auth/session",
                json={
                    "username": USERNAME,
                    "password": "replacement-password" if change == "password" else PASSWORD,
                },
                headers={"Origin": ORIGIN},
            )
            assert new_browser.status_code == 200
            assert (await new_browser_client.get("/backoffice/auth/me")).status_code == 200
