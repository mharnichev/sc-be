import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from fastapi import Depends, FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, text

from app.api.v1.routes import auth, customers
from app.core.config import settings
from app.core.database import get_db_session
from app.core.security import decode_token, get_password_hash, hash_otp_code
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
from app.services.account_sessions import ADMIN_COOKIE, CUSTOMER_COOKIE
from app.services.customer_auth import CustomerAuthService
from app.utils.customer_sessions import token_hash
from tests.test_segments_integration import anyio_backend, database  # noqa: F401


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


@pytest.fixture
async def account_app(database, monkeypatch):
    monkeypatch.setattr(settings, "cors_origins", [ORIGIN, "https://sibling.soulcuts.test"])

    async def allow_auth_attempt(*args, **kwargs):
        return None

    monkeypatch.setattr(auth, "admit_backoffice_account", allow_auth_attempt)
    app = FastAPI()
    app.include_router(auth.backoffice_router, prefix="/backoffice/auth")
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
            AdminUser(email=USERNAME, hashed_password=get_password_hash(PASSWORD), is_active=True, is_superuser=True),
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
        profile = await client.get(me_path)
        assert profile.status_code == 200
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
        if cookie == CUSTOMER_COOKIE:
            phone_payload = {"phone": NEW_PHONE, "otp_code": CODE}
            denied = await client.post("/public/customers/me/phone-change/confirm", json=phone_payload,
                                       headers={"Origin": "https://sibling.soulcuts.test", **expected})
            assert denied.status_code == 403
            phone_change = await client.post("/public/customers/me/phone-change/confirm",
                                             json=phone_payload, headers={"Origin": ORIGIN, **expected})
            assert phone_change.status_code == 200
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
        assert no_cookie_logout.status_code == 409
        assert no_cookie_logout.json()["detail"] == "principal_context_changed"
        assert "set-cookie" not in no_cookie_logout.headers
        no_op_logout = await client.request(logout_method, logout_path, headers={"Origin": ORIGIN})
        assert no_op_logout.status_code == 204 and "set-cookie" not in no_op_logout.headers
        client.cookies.set(cookie, snapshot, domain="soulcuts.test", path="/")
        denied = await client.get(me_path)
        assert denied.status_code == 401
        assert denied.headers["cache-control"] == "no-store"
        assert "set-cookie" not in denied.headers
        assert client.cookies.get(cookie) == snapshot
        assert int(denied.headers["content-length"]) == len(denied.content)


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
        assert login.status_code == (204 if cookie == ADMIN_COOKIE else 200)
        assert f"max-age={absolute_ttl_days * 86400}" in login.headers["set-cookie"].lower()
        token = client.cookies.get(cookie)
        profile = await client.get(me_path)
        assert profile.status_code == 200
        headers = {
            "Origin": ORIGIN,
            "X-Expected-Principal": f"{principal_kind}:{profile.json()['id']}",
        }

        async with database() as session:
            row = await session.scalar(select(AccountSession).where(AccountSession.token_hash == token_hash(token)))
            assert row is not None
            row.expires_at = datetime.now(UTC) + timedelta(days=idle_ttl_days, minutes=-90)
            original_expiry = row.expires_at
            original_absolute_expiry = row.absolute_expires_at
            await session.commit()

        before_metadata = datetime.now(UTC)
        metadata_check = await client.post(renew_path, json={"recent_user_activity": False}, headers=headers)
        assert metadata_check.status_code == 200
        assert "set-cookie" not in metadata_check.headers
        assert metadata_check.headers["cache-control"] == "no-store, private"
        metadata = metadata_check.json()
        assert datetime.fromisoformat(metadata["expires_at"]) == original_expiry
        assert datetime.fromisoformat(metadata["absolute_expires_at"]) == original_absolute_expiry
        assert datetime.fromisoformat(metadata["renew_after"]) >= before_metadata - timedelta(seconds=1)

        renewed = await client.post(renew_path, json={"recent_user_activity": True}, headers=headers)
        assert renewed.status_code == 200
        assert "set-cookie" not in renewed.headers
        body = renewed.json()
        renewed_expiry = datetime.fromisoformat(body["expires_at"])
        assert renewed_expiry > original_expiry
        assert datetime.fromisoformat(body["absolute_expires_at"]) == original_absolute_expiry
        renewed_at = datetime.now(UTC)
        assert renewed_at < datetime.fromisoformat(body["renew_after"]) <= renewed_at + timedelta(hours=1, seconds=5)

        throttled = await client.post(renew_path, json={"recent_user_activity": True}, headers=headers)
        assert throttled.status_code == 200
        assert datetime.fromisoformat(throttled.json()["expires_at"]) == renewed_expiry
        assert client.cookies.get(cookie) == token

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
        assert login.status_code == (204 if cookie == ADMIN_COOKIE else 200)
        token = tab_a.cookies.get(cookie)
        tab_b.cookies.set(cookie, token, domain="soulcuts.test", path="/")
        profile = await tab_a.get(me_path)
        expected = f"{principal_kind}:{profile.json()['id']}"
        headers = {"Origin": ORIGIN, "X-Expected-Principal": expected}
        async with database() as session:
            row = await session.scalar(select(AccountSession).where(AccountSession.token_hash == token_hash(token)))
            assert row is not None
            row.expires_at = datetime.now(UTC) + timedelta(days=idle_ttl_days, minutes=-90)
            await session.commit()

        renewals = await asyncio.wait_for(asyncio.gather(
            tab_a.post(renew_path, json={"recent_user_activity": True}, headers=headers),
            tab_b.post(renew_path, json={"recent_user_activity": True}, headers=headers),
        ), timeout=10)
        assert [response.status_code for response in renewals] == [200, 200]
        assert all("set-cookie" not in response.headers for response in renewals)
        assert renewals[0].json()["expires_at"] == renewals[1].json()["expires_at"]
        assert renewals[0].json()["renew_after"] == renewals[1].json()["renew_after"]
        async with database() as session:
            row = await session.scalar(select(AccountSession).where(AccountSession.token_hash == token_hash(token)))
            assert row is not None
            assert row.expires_at == datetime.fromisoformat(renewals[0].json()["expires_at"])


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
        assert login.status_code == (204 if cookie == ADMIN_COOKIE else 200)
        token = client.cookies.get(cookie)
        profile = await client.get(me_path)
        headers = {
            "Origin": ORIGIN,
            "X-Expected-Principal": f"{principal_kind}:{profile.json()['id']}",
        }
        async with database() as session:
            row = await session.scalar(select(AccountSession).where(AccountSession.token_hash == token_hash(token)))
            assert row is not None
            row.absolute_expires_at = datetime.now(UTC) + timedelta(hours=2)
            row.expires_at = row.absolute_expires_at - timedelta(minutes=30)
            absolute_expiry = row.absolute_expires_at
            await session.commit()

        renewal = await client.post(renew_path, json={"recent_user_activity": True}, headers=headers)
        assert renewal.status_code == 200
        assert "set-cookie" not in renewal.headers
        assert datetime.fromisoformat(renewal.json()["expires_at"]) == absolute_expiry
        assert datetime.fromisoformat(renewal.json()["absolute_expires_at"]) == absolute_expiry
        assert renewal.json()["renew_after"] is None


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
        assert login.status_code == (204 if cookie == ADMIN_COOKIE else 200)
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
        assert missing_principal.status_code == 409
        assert "no-store" in missing_principal.headers["cache-control"]

        changed_principal = await client.post(
            renew_path,
            json={"recent_user_activity": True},
            headers={"Origin": ORIGIN, "X-Expected-Principal": f"{principal_kind}:{principal_id + 1}"},
        )
        assert changed_principal.status_code == 409
        assert "no-store" in changed_principal.headers["cache-control"]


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
        assert login.status_code == (204 if cookie == ADMIN_COOKIE else 200)
        token = client.cookies.get(cookie)
        profile = await client.get(me_path)
        principal_id = profile.json()["id"]
        async with database() as session:
            row = await session.scalar(select(AccountSession).where(AccountSession.token_hash == token_hash(token)))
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

        renewal = await client.post(
            renew_path,
            json={"recent_user_activity": True},
            headers={
                "Origin": ORIGIN,
                "X-Expected-Principal": f"{principal_kind}:{principal_id}",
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
        customer_id = login.json()["customer"]["id"]
        tab_b.cookies.set(CUSTOMER_COOKIE, token, domain="soulcuts.test", path="/")
        async with database() as session:
            row = await session.scalar(select(AccountSession).where(AccountSession.token_hash == token_hash(token)))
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
        assert renewal.status_code in {200, 401}
        assert "set-cookie" in logout.headers
        assert "set-cookie" not in renewal.headers
        async with database() as session:
            assert await session.scalar(
                select(AccountSession.token_hash).where(AccountSession.token_hash == token_hash(token))
            ) is None
        denied = await tab_b.get(
            "/public/customers/me",
            headers={"X-Expected-Principal": f"customer:{customer_id}"},
        )
        assert denied.status_code == 401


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
        assert login.status_code == (204 if cookie == ADMIN_COOKIE else 200)
        token = client.cookies.get(cookie)
        profile = await client.get(me_path)
        principal_id = profile.json()["id"]
        expected = {"Origin": ORIGIN, "X-Expected-Principal": f"{principal_kind}:{principal_id}"}
        principal_model = AdminUser if cookie == ADMIN_COOKIE else Customer
        table_name = "admin_users" if cookie == ADMIN_COOKIE else "customers"

        async with database() as locker:
            await locker.begin()
            locked_principal = await locker.scalar(
                select(principal_model).where(principal_model.id == principal_id).with_for_update()
            )
            assert locked_principal is not None
            renewal_task = asyncio.create_task(client.post(
                renew_path,
                json={"recent_user_activity": True},
                headers=expected,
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
                            AccountSession.token_hash == token_hash(token)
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
                select(AccountSession).where(AccountSession.token_hash == token_hash(token))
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
        assert logout_without_cookie.status_code == 409
        assert "set-cookie" not in logout_without_cookie.headers
        no_op_logout = await client_b.post(
            "/public/customers/auth/logout", headers={"Origin": ORIGIN},
        )
        assert no_op_logout.status_code == 204 and "set-cookie" not in no_op_logout.headers
        client_b.cookies.set(CUSTOMER_COOKIE, cookie_b, domain="soulcuts.test", path="/")
        invalid_cookie_logout = await client_b.post(
            "/public/customers/auth/logout",
            headers={"Origin": ORIGIN, "X-Expected-Principal": f"customer:{customer_b}"},
        )
        assert invalid_cookie_logout.status_code == 409
        assert "set-cookie" not in invalid_cookie_logout.headers
        async with database() as session:
            customer = await session.get(Customer, customer_b)
            bearer_token = CustomerAuthService().issue_access_token(customer)
        invalid_optional = await client_b.get(
            "/test/optional-customer",
            headers={"Authorization": f"Bearer {bearer_token}"},
        )
        assert invalid_optional.status_code == 200
        assert invalid_optional.json() == {"id": None}
        assert "set-cookie" not in invalid_optional.headers
        invalid_expected = await client_b.get(
            "/test/optional-customer", headers={"X-Expected-Principal": f"customer:{customer_b}"},
        )
        assert invalid_expected.status_code == 409
        assert invalid_expected.json()["detail"] == "principal_context_changed"
        assert "set-cookie" not in invalid_expected.headers
        invalid_protected = await client_b.get(
            "/test/protected-customer", headers={"Authorization": f"Bearer {bearer_token}"},
        )
        assert invalid_protected.status_code == 401
        assert "set-cookie" not in invalid_protected.headers
        invalid_csrf = await client_b.post("/test/optional-customer-post")
        assert invalid_csrf.status_code == 403
        assert "set-cookie" not in invalid_csrf.headers
        assert client_b.cookies.get(CUSTOMER_COOKIE) == cookie_b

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

        revoked_guest = await client.get(
            "/test/optional-customer", headers={"Authorization": f"Bearer {bearer_token}"},
        )
        assert revoked_guest.status_code == 200
        assert revoked_guest.json() == {"id": None}
        assert "set-cookie" not in revoked_guest.headers
        assert client.cookies.get(CUSTOMER_COOKIE) is not None

        revoked_expected = await client.get(
            "/test/optional-customer", headers={"X-Expected-Principal": f"customer:{customer_id}"},
        )
        assert revoked_expected.status_code == 409
        assert revoked_expected.json()["detail"] == "principal_context_changed"
        assert "set-cookie" not in revoked_expected.headers

        revoked_protected = await client.get(
            "/test/protected-customer", headers={"Authorization": f"Bearer {bearer_token}"},
        )
        assert revoked_protected.status_code == 401
        assert "set-cookie" not in revoked_protected.headers

        revoked_csrf = await client.post("/test/optional-customer-post")
        assert revoked_csrf.status_code == 403
        assert "set-cookie" not in revoked_csrf.headers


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
        assert login_a.status_code == login_b.status_code == 204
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
        assert logout_without_cookie.status_code == 409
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
        assert invalid_cookie_logout.status_code == 409
        assert "set-cookie" not in invalid_cookie_logout.headers
        invalid_optional = await client_b.get("/test/optional-admin")
        assert invalid_optional.status_code == 401
        assert "set-cookie" not in invalid_optional.headers
        assert client_b.cookies.get(ADMIN_COOKIE) == cookie_b

        async with AsyncClient(transport=ASGITransport(app=account_app), base_url=ORIGIN) as bearer_client:
            bearer_login = await bearer_client.post(
                "/backoffice/auth/login",
                data={"username": "barber@example.com", "password": PASSWORD},
            )
            assert bearer_login.status_code == 200
            bearer_response = await bearer_client.get(
                "/test/protected-admin",
                headers={
                    "Authorization": f"Bearer {bearer_login.json()['access_token']}",
                    "X-Expected-Principal": "admin:999",
                },
            )
        assert bearer_response.status_code == 200
        assert bearer_response.json() == {"id": admin_b_id}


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
            assert "set-cookie" not in denied.headers

        bearer = {"Authorization": f"Bearer {access_token}"}
        assert (await api_client.get("/backoffice/auth/me", headers=bearer)).status_code == 401
        assert (await api_client.post(
            "/backoffice/auth/refresh", json={"refresh_token": refresh_token},
        )).status_code == 401
