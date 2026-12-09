from __future__ import annotations

from dataclasses import FrozenInstanceError
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import jwt
import pytest
from fastapi import HTTPException, Response
from starlette.requests import Request

from app.api.v1.routes import auth as auth_routes
from app.core.config import settings
from app.core.security import decode_token
from app.dependencies.auth import _resolve_admin, get_current_master
from app.models.admin_user import AdminUser
from app.services.auth import ADMIN_ACCESS_SCOPE, AuthService
from app.services.sales_access import current_admin_actor, load_active_poller_operator
from app.utils.customer_sessions import customer_token_allowed, issue_customer_token


async def call_auth_me(*, current_user, session):
    request = Request({"type": "http", "method": "GET", "headers": []})
    return await auth_routes.me(request=request, response=Response(), current_user=current_user, session=session)


class FakeSession:
    def __init__(self, user: AdminUser | None, master=None) -> None:
        self.user = user
        self.master = master
        self.statements = []

    async def get(self, model, user_id: int):  # noqa: ANN001
        if model is AdminUser and self.user and self.user.id == user_id:
            return self.user
        return None

    async def scalar(self, statement):  # noqa: ANN001
        query = str(statement)
        if "FROM admin_users" in query:
            return self.user
        if "FROM masters" in query:
            return getattr(self.master, "id", None)
        return None

    async def execute(self, statement):  # noqa: ANN001
        self.statements.append(statement)
        return SimpleNamespace(scalar_one_or_none=lambda: self.master)


class RefreshingAdminSession:
    def __init__(self, user: SimpleNamespace) -> None:
        self.user = user

    async def scalar(self, statement):  # noqa: ANN001
        self.user.session_version += 1
        return self.user


def current_user(*, is_superuser: bool = False, can_post_inventory: bool = False, can_accept_qr_payments: bool = False, can_record_sales: bool = False, can_manage_shipments: bool = False, can_fiscalize_sales: bool = False, can_fiscalize_returns: bool = False, can_manage_fiscal_settings: bool = False) -> SimpleNamespace:
    now = datetime.now(UTC)
    return SimpleNamespace(
        id=42,
        session_version=0,
        email="admin@example.com",
        is_active=True,
        is_locked=False,
        totp_required=False,
        totp_enabled=False,
        can_manage_admin_users=False,
        is_superuser=is_superuser,
        can_post_inventory=can_post_inventory,
        can_accept_qr_payments=can_accept_qr_payments,
        can_record_sales=can_record_sales,
        can_manage_shipments=can_manage_shipments,
        can_fiscalize_sales=can_fiscalize_sales,
        can_fiscalize_returns=can_fiscalize_returns,
        can_manage_fiscal_settings=can_manage_fiscal_settings,
        created_at=now,
        updated_at=now,
    )


def test_customer_bearer_token_is_rejected_for_inactive_customer() -> None:
    customer = SimpleNamespace(id=123, is_active=False, session_version=0)
    token = issue_customer_token(customer)

    assert not customer_token_allowed(customer, token)


def test_customer_bearer_token_remains_valid_for_active_customer() -> None:
    customer = SimpleNamespace(id=123, is_active=True, session_version=0)
    token = issue_customer_token(customer)

    assert customer_token_allowed(customer, token)


def test_internal_admin_access_token_uses_admin_scope() -> None:
    user = AdminUser(id=123, email="admin@example.com", hashed_password="hash", is_active=True, is_superuser=True)
    access_payload = decode_token(AuthService().issue_access_token(user))

    assert access_payload["sub"] == "123"
    assert access_payload["scope"] == ADMIN_ACCESS_SCOPE


@pytest.mark.parametrize("totp_required,totp_enabled", [(True, False), (False, True)])
def test_legacy_admin_token_cannot_be_issued_when_mfa_is_active(totp_required: bool, totp_enabled: bool) -> None:
    user = AdminUser(
        id=123,
        email="admin@example.com",
        hashed_password="hash",
        is_active=True,
        totp_required=totp_required,
        totp_secret_encrypted="encrypted-secret" if totp_enabled else None,
        totp_enabled_at=datetime.now(UTC) if totp_enabled else None,
    )

    with pytest.raises(HTTPException) as exc_info:
        AuthService().issue_access_token(user)

    assert exc_info.value.status_code == 401


@pytest.mark.anyio
@pytest.mark.parametrize("totp_required,totp_enabled", [(True, False), (False, True)])
async def test_legacy_admin_bearer_token_is_rejected_when_mfa_is_active(totp_required: bool, totp_enabled: bool) -> None:
    user = AdminUser(
        id=123,
        email="admin@example.com",
        hashed_password="hash",
        is_active=True,
        session_version=0,
        totp_required=totp_required,
        totp_secret_encrypted="encrypted-secret" if totp_enabled else None,
        totp_enabled_at=datetime.now(UTC) if totp_enabled else None,
    )
    token = jwt.encode(
        {"sub": str(user.id), "scope": "admin", "sv": 0, "exp": datetime.now(UTC) + timedelta(minutes=1)},
        settings.secret_key,
        algorithm="HS256",
    )

    resolved = await _resolve_admin(Request({"type": "http", "method": "GET", "headers": []}), token, FakeSession(user))

    assert resolved is None


@pytest.mark.anyio
async def test_backoffice_rejects_jwt_without_admin_scope() -> None:
    user = AdminUser(id=123, email="admin@example.com", hashed_password="hash", is_active=True,
                     is_superuser=True, session_version=0)
    token = jwt.encode(
        {"sub": str(user.id), "exp": datetime.now(UTC) + timedelta(minutes=1)},
        settings.secret_key,
        algorithm="HS256",
    )
    request = Request({"type": "http", "method": "GET", "headers": []})

    assert await _resolve_admin(request, token, FakeSession(user)) is None


@pytest.mark.anyio
async def test_live_admin_guard_compares_snapshot_before_refreshing_orm_row() -> None:
    actor = current_user()
    actor.session_version = 0

    with pytest.raises(HTTPException) as exc_info:
        await current_admin_actor(RefreshingAdminSession(actor), actor)

    assert exc_info.value.status_code == 401


@pytest.mark.anyio
async def test_poller_operator_snapshot_uses_current_active_permissions() -> None:
    actor = current_user(can_record_sales=True, can_accept_qr_payments=True)

    snapshot = await load_active_poller_operator(FakeSession(actor), actor.id)

    assert snapshot.id == actor.id
    assert snapshot.session_version == actor.session_version
    assert snapshot.is_active and snapshot.can_record_sales and snapshot.can_accept_qr_payments
    with pytest.raises(FrozenInstanceError):
        snapshot.can_record_sales = False  # type: ignore[misc]


@pytest.mark.anyio
async def test_poller_operator_snapshot_rejects_inactive_operator() -> None:
    actor = current_user(can_record_sales=True, can_accept_qr_payments=True)
    actor.is_active = False

    with pytest.raises(HTTPException) as exc_info:
        await load_active_poller_operator(FakeSession(actor), actor.id)

    assert exc_info.value.status_code == 401


@pytest.mark.anyio
async def test_get_current_master_allows_inactive_linked_master() -> None:
    master = SimpleNamespace(id=7, is_active=False)
    session = FakeSession(current_user(), master=master)

    resolved = await get_current_master(current_user=SimpleNamespace(id=42), session=session)

    assert resolved is master
    query = str(session.statements[0].compile(compile_kwargs={"literal_binds": True}))
    assert "masters.admin_user_id = 42" in query
    assert "masters.is_active" not in query.partition("WHERE")[2]


@pytest.mark.anyio
async def test_get_current_master_rejects_unlinked_user() -> None:
    with pytest.raises(HTTPException) as exc_info:
        await get_current_master(current_user=current_user(), session=FakeSession(current_user()))

    assert exc_info.value.status_code == 403


@pytest.mark.anyio
@pytest.mark.parametrize("master_is_active", [True, False])
async def test_auth_me_returns_barber_linkage_for_active_or_inactive_master(master_is_active: bool) -> None:
    session = FakeSession(None, master=SimpleNamespace(id=7, is_active=master_is_active))

    response = await call_auth_me(current_user=current_user(), session=session)

    assert response.role == "barber"
    assert response.master_id == 7
    assert response.can_post_inventory is False
    query = str(session.statements[0].compile(compile_kwargs={"literal_binds": True}))
    assert "masters.admin_user_id = 42" in query
    assert "masters.is_active" not in query.partition("WHERE")[2]


@pytest.mark.anyio
async def test_auth_me_returns_admin_role_for_unlinked_superuser() -> None:
    response = await call_auth_me(
        current_user=current_user(is_superuser=True),
        session=FakeSession(None),
    )

    assert response.role == "admin"
    assert response.master_id is None


@pytest.mark.anyio
async def test_auth_me_returns_admin_role_for_linked_superuser() -> None:
    response = await call_auth_me(
        current_user=current_user(is_superuser=True),
        session=FakeSession(None, master=SimpleNamespace(id=7, is_active=False)),
    )

    assert response.role == "admin"
    assert response.master_id is None


@pytest.mark.anyio
async def test_auth_me_returns_no_role_for_unlinked_non_superuser() -> None:
    response = await call_auth_me(
        current_user=current_user(is_superuser=False),
        session=FakeSession(None),
    )

    assert response.role is None
    assert response.master_id is None


@pytest.mark.anyio
@pytest.mark.parametrize("is_superuser,can_post_inventory,expected", [
    (False, False, False), (False, True, True), (True, False, True),
])
async def test_auth_me_returns_effective_inventory_permission(is_superuser, can_post_inventory, expected) -> None:
    response = await call_auth_me(
        current_user=current_user(is_superuser=is_superuser, can_post_inventory=can_post_inventory),
        session=FakeSession(None),
    )
    assert response.can_post_inventory is expected


@pytest.mark.anyio
@pytest.mark.parametrize("is_superuser,can_record_sales,expected", [
    (False, False, False), (False, True, True), (True, False, True),
])
async def test_auth_me_returns_effective_sales_permission(is_superuser, can_record_sales, expected) -> None:
    response = await call_auth_me(
        current_user=current_user(is_superuser=is_superuser, can_record_sales=can_record_sales),
        session=FakeSession(None),
    )
    assert response.can_record_sales is expected


@pytest.mark.anyio
@pytest.mark.parametrize("is_superuser,can_manage_shipments,expected", [
    (False, False, False), (False, True, True), (True, False, True), (True, True, True),
])
async def test_auth_me_returns_effective_shipment_permission(is_superuser, can_manage_shipments, expected):
    response = await call_auth_me(
        current_user=current_user(is_superuser=is_superuser, can_manage_shipments=can_manage_shipments),
        session=FakeSession(None),
    )
    assert response.can_manage_shipments is expected


@pytest.mark.anyio
@pytest.mark.parametrize("superuser, sales, settings, expected", [(False, False, False, (False, False)), (False, True, False, (True, False)), (False, False, True, (False, True)), (True, False, False, (True, True))])
async def test_me_exposes_effective_fiscal_permissions(superuser, sales, settings, expected):
    user = current_user(is_superuser=superuser, can_fiscalize_sales=sales, can_manage_fiscal_settings=settings)
    result = await call_auth_me(current_user=user, session=FakeSession(None))
    assert (result.can_fiscalize_sales, result.can_manage_fiscal_settings) == expected


@pytest.mark.anyio
@pytest.mark.parametrize("is_superuser,can_fiscalize_returns,expected", [
    (False, False, False), (False, True, True), (True, False, True), (True, True, True),
])
async def test_auth_me_returns_effective_return_permission(is_superuser, can_fiscalize_returns, expected):
    response = await call_auth_me(
        current_user=current_user(is_superuser=is_superuser, can_fiscalize_returns=can_fiscalize_returns),
        session=FakeSession(None),
    )
    assert response.can_fiscalize_returns is expected
