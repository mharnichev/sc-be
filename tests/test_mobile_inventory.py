import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from sqlalchemy.exc import IntegrityError

from app.api.v1.routes.inventory import backoffice_router
from app.core.database import get_db_session
from app.dependencies.auth import get_current_admin_user, get_inventory_poster
from app.models.admin_user import AdminUser
from app.models.booking import Master
from app.models.product import Product
from app.models.brand import Brand
from app.schemas.inventory import InventoryProductCreateRequest, InventoryProductResponse
from app.services.browser_access_tokens import AdminPrincipal
from app.services.inventory import InventoryService, inventory_service, normalize_barcode


def card(**overrides):
    data = dict(id=7, name="Pomade", slug="pomade", price=0, stock_quantity=5,
                reserved_quantity=2, allow_backorder=False, brand=None, barcode=None)
    data.update(overrides)
    return Product(**data)


def admin_principal(
    identifier: int,
    *,
    is_superuser: bool = False,
    can_post_inventory: bool = False,
    can_accept_qr_payments: bool = False,
    can_record_sales: bool = False,
) -> AdminPrincipal:
    return AdminPrincipal(
        id=identifier,
        session_version=0,
        is_active=True,
        is_locked=False,
        mfa_verified=False,
        totp_required=False,
        is_superuser=is_superuser,
        can_manage_admin_users=False,
        can_post_inventory=can_post_inventory,
        can_accept_qr_payments=can_accept_qr_payments,
        can_record_sales=can_record_sales,
        can_manage_shipments=False,
        can_fiscalize_returns=False,
        can_fiscalize_sales=False,
        can_manage_fiscal_settings=False,
        master_id=None,
        email=f"admin-{identifier}@example.test",
    )


def live_admin_record(principal: AdminPrincipal) -> AdminUser:
    return AdminUser(
        id=principal.id,
        email=f"admin-{principal.id}@example.test",
        hashed_password="synthetic-test-hash",
        is_active=principal.is_active,
        can_manage_admin_users=principal.can_manage_admin_users,
        totp_required=principal.totp_required,
        session_version=principal.session_version,
        is_superuser=principal.is_superuser,
        can_post_inventory=principal.can_post_inventory,
        can_accept_qr_payments=principal.can_accept_qr_payments,
        can_record_sales=principal.can_record_sales,
        can_manage_shipments=principal.can_manage_shipments,
        can_fiscalize_returns=principal.can_fiscalize_returns,
        can_fiscalize_sales=principal.can_fiscalize_sales,
        can_manage_fiscal_settings=principal.can_manage_fiscal_settings,
    )


class AuthorizationSession:
    def __init__(self, admin_user: AdminUser, *, master_id: int | None = None):
        self.admin_user = admin_user
        self.master_id = master_id

    async def scalar(self, statement):
        entity = statement.column_descriptions[0].get("entity")
        if entity is AdminUser:
            return self.admin_user
        if entity is Master:
            return self.master_id
        raise AssertionError(f"Unexpected authorization lookup: {entity}")

    async def scalars(self, statement):
        entity = statement.column_descriptions[0].get("entity")
        assert entity is AdminUser
        return Result([self.admin_user])


class Result:
    def __init__(self, value):
        self.value = value

    def scalar_one_or_none(self):
        return self.value

    def scalar_one(self):
        return self.value

    def all(self):
        return self.value


class Session:
    def __init__(self, results, error=None):
        self.results = list(results)
        self.statements = []
        self.commits = 0
        self.rollbacks = 0
        self.added = []
        self.error = error

    async def execute(self, statement):
        self.statements.append(statement)
        return Result(self.results.pop(0))

    async def get(self, model, key):
        return None

    def add(self, value):
        value.id = 7
        self.added.append(value)

    async def commit(self):
        self.commits += 1
        if self.error:
            raise self.error

    async def rollback(self):
        self.rollbacks += 1


@pytest.mark.parametrize("code", ["00001234", "Ab-c", " 00 ab "])
def test_scanner_text_is_preserved(code):
    assert normalize_barcode(code) == code


@pytest.mark.anyio
async def test_exact_lookup_and_unknown_code():
    product = card(barcode="000123")
    session = Session([product, None])
    assert await InventoryService().get_product_by_barcode(session, "000123") is product
    assert list(session.statements[0].compile().params.values()) == ["000123"]
    with pytest.raises(HTTPException) as error:
        await InventoryService().get_product_by_barcode(session, "123")
    assert error.value.status_code == 404


@pytest.mark.anyio
@pytest.mark.parametrize(("scanned", "stored"), [
    ("0738678003398", "738678003398"),
    ("738678003398", "0738678003398"),
])
async def test_barcode_lookup_falls_back_to_equivalent_upc_a_or_ean_13(scanned, stored):
    product = card(barcode=stored)
    session = Session([None, product])
    assert await InventoryService().get_product_by_barcode(session, scanned) is product
    assert [list(stmt.compile().params.values()) for stmt in session.statements] == [[scanned], [stored]]


@pytest.mark.anyio
@pytest.mark.parametrize("code", ["0738678003398", "738678003398"])
async def test_barcode_lookup_prefers_exact_match(code):
    product = card(barcode=code)
    session = Session([product])
    assert await InventoryService().get_product_by_barcode(session, code) is product
    assert len(session.statements) == 1


@pytest.mark.anyio
async def test_invalid_upc_check_digit_does_not_trigger_fallback():
    session = Session([None])
    with pytest.raises(HTTPException) as error:
        await InventoryService().get_product_by_barcode(session, "0738678003399")
    assert error.value.status_code == 404
    assert len(session.statements) == 1


@pytest.mark.anyio
async def test_bind_is_audited_without_changing_stock_and_is_replay_safe():
    product = card()
    session = Session([product, None, product, product, product])
    service = InventoryService()
    await service.bind_barcode(session, 7, "000123", 11)
    await service.bind_barcode(session, 7, "000123", 12)
    assert product.barcode == "000123"
    assert product.barcode_bound_by_user_id == 11
    assert (product.stock_quantity, product.reserved_quantity) == (5, 2)
    assert session.commits == 1
    assert session.statements[0]._for_update_arg is not None


@pytest.mark.anyio
@pytest.mark.parametrize("existing,duplicate", [("other", None), (None, 12)])
async def test_bind_conflicts(existing, duplicate):
    session = Session([card(barcode=existing), duplicate])
    with pytest.raises(HTTPException) as error:
        await InventoryService().bind_barcode(session, 7, "000123", 11)
    assert error.value.status_code == 409
    assert session.commits == 0


@pytest.mark.anyio
async def test_concurrent_barcode_unique_constraint_becomes_conflict():
    session = Session([card(), None], IntegrityError("insert", {}, Exception("unique")))
    with pytest.raises(HTTPException) as error:
        await InventoryService().bind_barcode(session, 7, "000123", 11)
    assert error.value.status_code == 409
    assert session.rollbacks == 1


@pytest.mark.anyio
async def test_create_card_zero_stock_and_idempotent_replay():
    data = InventoryProductCreateRequest(name="Pomade", barcode="000123").model_dump(mode="json")
    product = card(barcode="000123", created_by_user_id=11, creation_payload=data)
    session = Session([None, product, product, product])
    service = InventoryService()
    await service.create_product_card(session, data=data, admin_user_id=11, idempotency_key="create-1")
    created = session.added[0]
    assert (created.stock_quantity, created.reserved_quantity) == (0, 0)
    assert created.is_active is False
    assert created.created_by_user_id == created.barcode_bound_by_user_id == 11
    await service.create_product_card(session, data=data, admin_user_id=11, idempotency_key="create-1")
    assert session.commits == 1
    with pytest.raises(HTTPException) as error:
        await service.create_product_card(Session([product]), data={**data, "name": "Changed"}, admin_user_id=11, idempotency_key="create-1")
    assert error.value.status_code == 409


@pytest.mark.anyio
async def test_inventory_post_permission():
    user = admin_principal(10)
    session = AuthorizationSession(live_admin_record(user))
    with pytest.raises(HTTPException) as error:
        await get_inventory_poster(user, session)
    assert error.value.status_code == 403
    allowed = [
        admin_principal(11, is_superuser=True),
        admin_principal(12, can_post_inventory=True),
    ]
    for user in allowed:
        live_session = AuthorizationSession(live_admin_record(user))
        current_user = await get_inventory_poster(user, live_session)
        assert current_user.id == user.id


def test_http_master_can_scan_but_cannot_modify_catalog_or_post(monkeypatch):
    app = FastAPI()
    app.include_router(backoffice_router, prefix="/inventory")
    principal = {"value": admin_principal(11, can_record_sales=True, can_accept_qr_payments=True)}
    session = AuthorizationSession(live_admin_record(principal["value"]), master_id=1)
    app.dependency_overrides[get_current_admin_user] = lambda: principal["value"]
    app.dependency_overrides[get_db_session] = lambda: session

    def set_master_permissions(*, can_accept_qr_payments: bool):
        principal["value"] = admin_principal(
            11,
            can_record_sales=True,
            can_accept_qr_payments=can_accept_qr_payments,
        )
        session.admin_user = live_admin_record(principal["value"])

    product = card(barcode="000123")

    async def lookup(*args, **kwargs):
        return product

    async def bind(*args, **kwargs):
        raise AssertionError("Master reached barcode mutation")

    async def create(*args, **kwargs):
        raise AssertionError("Master reached product creation")

    monkeypatch.setattr(inventory_service, "get_product_by_barcode", lookup)
    monkeypatch.setattr(inventory_service, "bind_barcode", bind)
    monkeypatch.setattr(inventory_service, "create_product_card", create)
    with TestClient(app) as client:
        lookup_url = "/inventory/products/barcode/000123"
        assert client.get(lookup_url).json()["barcode"] == "000123"
        set_master_permissions(can_accept_qr_payments=False)
        assert client.get(lookup_url).status_code == 403
        set_master_permissions(can_accept_qr_payments=True)
        assert client.put("/inventory/products/7/barcode", json={"barcode": "000123"}).status_code == 403
        assert client.post("/inventory/products", json={"name": "Pomade", "barcode": "000123"}, headers={"Idempotency-Key": "create-1"}).status_code == 403
        assert client.post("/inventory/receipts/7/post", headers={"Idempotency-Key": "post-1"}).status_code == 403
        assert client.patch("/inventory/products/7/settings", json={"barcode": "000123", "allow_backorder": False}).status_code == 403
        assert client.post("/inventory/counts", json={"reason": "Count"}, headers={"Idempotency-Key": "count-1"}).status_code == 403
        assert client.patch("/inventory/users/11/permissions", json={"can_post_inventory": True}).status_code == 403
        assert client.put("/inventory/products/7/barcode", json={"barcode": 123}).status_code == 403
        assert client.put("/inventory/products/7/barcode", json={"barcode": "   "}).status_code == 403


def test_rich_selection_response():
    product = card(brand=Brand(name="Brand", slug="brand"), brand_id=2, model_name="Clay", package_size="100 ml", volume_ml=100, image_url="/photo.jpg")
    response = InventoryProductResponse.model_validate(product)
    assert response.brand_name == "Brand"
    assert response.model_name == "Clay"
    assert response.available == 3


@pytest.mark.anyio
async def test_search_by_name_or_sku_is_paginated():
    product = card(sku="SKU-1")

    class ListResult:
        def scalars(self):
            return self

        def all(self):
            return [product]

    class SearchSession:
        async def scalar(self, statement):
            self.count_statement = statement
            return 23

        async def execute(self, statement):
            self.statement = statement
            return ListResult()

    session = SearchSession()
    products, total = await InventoryService().list_stock(session, page=2, page_size=10, search="SKU-1")
    sql = str(session.statement.compile())
    params = session.statement.compile().params
    assert products == [product] and total == 23
    assert "products.name" in sql and "products.sku" in sql
    assert "%SKU-1%" in params.values()
    assert session.statement._offset_clause.value == 10
    assert session.statement._limit_clause.value == 10


def test_http_requires_auth_and_poster_can_post(monkeypatch):
    app = FastAPI()
    app.include_router(backoffice_router, prefix='/inventory')
    app.dependency_overrides[get_db_session] = lambda: None
    with TestClient(app) as client:
        assert client.get('/inventory/stock').status_code == 401
    user = admin_principal(1, is_superuser=True)
    app.dependency_overrides[get_current_admin_user] = lambda: user
    authorization_session = AuthorizationSession(live_admin_record(user))
    app.dependency_overrides[get_db_session] = lambda: authorization_session
    calls = []
    async def post(session, receipt_id, admin_user_id, key, *, record_payment, expected_revision):
        assert record_payment is False and expected_revision is None
        from datetime import UTC, datetime
        calls.append((receipt_id, admin_user_id, key))
        now = datetime.now(UTC)
        return dict(id=receipt_id, reason='Delivery', status='posted', posted_by_user_id=admin_user_id,
                    posted_at=now, created_at=now, updated_at=now, items=[])
    monkeypatch.setattr(inventory_service, 'post_receipt', post)
    # This test isolates authorization/dispatch; real projection consistency is
    # covered through PostgreSQL HTTP in test_inventory_receipt_changes_integration.
    async def project(_session, receipts):
        from app.schemas.inventory import ReceiptResponse
        return [ReceiptResponse.model_validate(receipt) for receipt in receipts]
    monkeypatch.setattr('app.api.v1.routes.inventory.project_receipts', project)
    with TestClient(app) as client:
        response = client.post('/inventory/receipts/3/post', headers={'Idempotency-Key': 'post-3'})
        assert response.status_code == 200
        assert response.json()['posted_by_user_id'] == 1
        assert calls == [(3, 1, 'post-3')]
