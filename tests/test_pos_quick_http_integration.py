"""Actual FastAPI wire/auth/strict DTO/privacy against disposable migrated PG."""
import asyncio
from datetime import UTC,datetime,timedelta
from decimal import Decimal
from uuid import uuid4
import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import select,text,func
from sqlalchemy.exc import DBAPIError
from app.api.v1.routes.master_mono import backoffice_router as master_mono_router
from app.api.v1.routes.pos import router
from app.core.database import get_db_session
from app.core.security import create_access_token
from app.models.admin_user import AdminUser
from app.models.admin_user import AdminUser
from app.models.brand import Brand
from app.models.product import Product
from app.models.pos import POSCheckoutIntent
from app.models.order import Order
from tests.test_master_mono_integration import receipt
from tests.test_shop_fiscal_integration import checkout_dependencies as real_price_checkout_dependencies
from tests.test_pos_quick_checkout import database,template_database,checkout_dependencies,mock_provider,sellers,product,call,payload,ready
from app.services import pos

pytestmark=pytest.mark.anyio
@pytest.fixture(scope='module')
def anyio_backend():return 'asyncio'

@pytest.fixture
async def client(database):
    app=FastAPI();app.include_router(router,prefix='/api/v1/backoffice')
    app.include_router(master_mono_router, prefix='/api/v1/backoffice')
    async def dependency():
        async with database() as session:yield session
    app.dependency_overrides[get_db_session]=dependency
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://local.test') as c:yield c

def auth(actor=2,**extras):return {'Authorization':'Bearer '+create_access_token(str(actor)),**extras}
BASE='/api/v1/backoffice/pos'

async def test_full_wire_and_forbidden_input(client,database,product,checkout_dependencies,mock_provider):
    assert (await client.get(BASE+'/capabilities')).status_code==401
    for actor in (1,2):
        cap=await client.get(BASE+'/capabilities',headers=auth(actor));assert cap.status_code==200 and cap.json()['mode']=='mono_checkbox'
    body=payload(product).model_dump(mode='json');headers=auth(**{'Idempotency-Key':str(uuid4())})
    for extra in ({'actor_id':1},{'simulation':True},{'customer_name':'extra'},{'quantity':True},
                  {'page_url':'https://client.vendor.com/pay'},{'payment_url_source':'mono_authenticated_create_v1'}):
        denied=await client.post(BASE+'/checkouts',json={**body,**extra},headers=headers)
        assert denied.status_code==422 and denied.json()=={'detail':{'code':'invalid_command'}}
    made=await client.post(BASE+'/checkouts',json=body,headers=headers)
    assert made.status_code==201,made.text
    retried=await client.post(BASE+'/checkouts',json=body,headers=headers)
    assert retried.status_code==200 and retried.json()['order_id']==made.json()['order_id']
    view=made.json();assert len(view['items'])==1 and view['items'][0]['quantity']==1
    assert made.headers['Cache-Control']=='private, no-store'
    assert (await client.get(BASE+'/checkouts/'+view['checkout_id'],headers=auth(3))).status_code==404
    recovered=await client.get(BASE+'/checkouts/by-intent/'+body['intent_id'],headers=auth())
    assert recovered.json()['order_id']==view['order_id']
    invalid=await client.post(BASE+'/checkouts/'+view['checkout_id']+'/handover',json={'expected_revision':view['revision'],'reason':'sensitive-reason'},headers=headers)
    assert invalid.status_code==422 and 'sensitive' not in invalid.text
    assert mock_provider['post_calls']==1

async def test_search_brand_sku_barcode_literal_and_server_price(client,database,product,checkout_dependencies,mock_provider):
    async with database() as s:
        brand=Brand(name='SyntheticBrand',slug=uuid4().hex);s.add(brand);await s.flush()
        p=await s.get(Product,product.id);p.brand_id=brand.id;p.sku='POS_EXACT_17';p.barcode='0000000170001';p.package_size='100 ml';p.image_url='/media/products/synthetic.webp';await s.commit()
    for term in ('SyntheticBrand','POS_EXACT_17','0000000170001'):
        result=await client.get(BASE+'/products',params={'q':term},headers=auth())
        assert result.status_code==200 and result.json()['total']==1,result.text
        item=result.json()['items'][0]
        assert item['amount_minor']==10000 and item['barcode']=='0000000170001' and item['variant_label']=='100 ml'
        assert item['image_url'] and item['effective_shop_price'] is None
        assert item['display_image_urls'] == [item['image_url']]
    wildcard=await client.get(BASE+'/products',params={'q':'%'},headers=auth())
    assert wildcard.json()['total']==0

async def test_database_identity_immutable_and_source_not_editable(database,product,checkout_dependencies,mock_provider):
    view=await call(database,pos.create,payload(product),str(uuid4()))
    async with database() as s:
        for statement in ('UPDATE pos_checkout_intents SET actor_id=1','DELETE FROM pos_checkout_intents'):
            with pytest.raises(DBAPIError):await s.execute(text(statement))
            await s.rollback()
        assert await s.scalar(select(func.count()).select_from(POSCheckoutIntent))==1
        assert (await s.get(Order,view['order_id'])).created_by_user_id==2

async def test_filter_wire_counts_and_date_validation(client,database,product,checkout_dependencies,mock_provider):
    await call(database,pos.create,payload(product),str(uuid4()))
    rows=await client.get(BASE+'/sales',params={'order_status':'pending','page_size':1,'employee_user_id':2},headers=auth(1))
    assert rows.status_code==200 and rows.json()['total']==1 and rows.json()['items'][0]['order_status']=='pending',rows.text
    assert (await client.get(BASE+'/sales',params={'order_status':'ready_to_handover'},headers=auth(1))).status_code==422
    invalid=await client.get(BASE+'/sales',params={'date_from':'2026-11-10','date_to':'2026-11-01'},headers=auth(1))
    assert invalid.status_code==422
    assert (await client.get(BASE+'/sales',headers=auth())).status_code==403


@pytest.mark.parametrize("owner, cancelled", [(1, False), (2, False), (2, True)])
async def test_manager_recovers_existing_invoice_from_sale_detail(
    client, database, product, checkout_dependencies, mock_provider, owner, cancelled, monkeypatch,
):
    from app.core.config import settings
    from app.services.mono_checkbox_poll import poll_once
    mock_provider["create_error"] = 500
    made = await client.post(
        BASE + "/checkouts", json=payload(product).model_dump(mode="json"),
        headers=auth(owner, **{"Idempotency-Key": str(uuid4())}),
    )
    assert made.status_code == 201, made.text
    sale = made.json()
    assert sale["payment"]["status"] == "unknown" and sale["payment"]["qr_payload"] is None
    assert sale["actions"]["can_recover_invoice"] is (owner == 1)
    if owner == 2:
        assert sale["invoice_recovery"] is None
        assert (await client.get(BASE + "/checkouts/" + sale["checkout_id"], headers=auth(1))).status_code == 404

    history_url = BASE + "/sales/" + str(sale["order_id"])
    assert (await client.get(history_url, headers=auth(2))).status_code == 403
    before_reads = list(mock_provider["calls"])
    detail = await client.get(history_url, headers=auth(1))
    assert detail.status_code == 200 and detail.headers["Cache-Control"] == "private, no-store"
    history = detail.json()
    assert mock_provider["calls"] == before_reads
    assert not any(history["actions"].values())
    recovery = history["invoice_recovery"]
    assert set(recovery) == {"reference", "requested_at", "can_attach"}
    assert recovery["can_attach"] and recovery["reference"] == mock_provider["reference"]
    assert datetime.fromisoformat(recovery["requested_at"]).tzinfo is not None

    # A paid or cancelled invoice must never be offered for payment after attachment.
    mock_provider["status"] = "created" if cancelled else "success"
    if cancelled:
        mock_provider["cancellations"] = [{"status": "success"}]
    recovery_url = f"/api/v1/backoffice/master-mono/orders/{sale['order_id']}/recover-invoice"
    command = {"expected_revision": history["revision"], "invoice_id": mock_provider["invoice_id"]}
    key = str(uuid4())
    forged = await client.post(recovery_url, headers=auth(1, **{"Idempotency-Key": key}),
        json={**command, "payment_url": "https://client.vendor.com/pay",
              "payment_url_source": "mono_authenticated_create_v1"})
    assert forged.status_code == 422 and mock_provider["calls"] == before_reads
    denied = await client.post(recovery_url, json=command, headers=auth(2, **{"Idempotency-Key": key}))
    assert denied.status_code == 403 and mock_provider["calls"] == before_reads
    attached, concurrent = await asyncio.gather(*(
        client.post(recovery_url, json=command, headers=auth(1, **{"Idempotency-Key": key}))
        for _ in range(2)
    ))
    assert attached.status_code == concurrent.status_code == 200, (attached.text, concurrent.text)
    assert attached.headers["Cache-Control"] == concurrent.headers["Cache-Control"] == "private, no-store"
    assert attached.json()["revision"] == concurrent.json()["revision"] == history["revision"] + 1
    assert not attached.json()["paid"] and attached.json()["payment_url"] is None
    assert mock_provider["post_calls"] == 1
    assert all(method == "GET" for method, _ in mock_provider["calls"][len(before_reads):])
    current = (await client.get(history_url, headers=auth(1))).json()
    assert current["invoice_recovery"] is None and not any(current["actions"].values())
    assert current["employee"]["user_id"] == owner
    assert current["payment"]["status"] == "unknown" and current["receipt"]["status"] == "not_requested"
    own = (await client.get(BASE + "/checkouts/" + sale["checkout_id"], headers=auth(owner))).json()
    assert own["actions"]["can_refresh"] and own["payment"]["qr_payload"] is None
    replay = await client.post(recovery_url, json=command, headers=auth(1, **{"Idempotency-Key": key}))
    assert replay.status_code == 200 and replay.json()["revision"] == current["revision"]
    conflict = await client.post(
        recovery_url, json={**command, "expected_revision": current["revision"]},
        headers=auth(1, **{"Idempotency-Key": key}),
    )
    assert conflict.status_code == 409 and conflict.json()["detail"]["code"] == "idempotency_conflict"
    if cancelled:
        assert mock_provider["post_calls"] == 1
        return

    monkeypatch.setattr(settings, "mono_checkbox_auto_enabled", True)
    mock_provider["checks"] = [receipt()]
    assert await poll_once(database) == {"checked": 1, "blocked": 0}
    verified = (await client.get(history_url, headers=auth(1))).json()
    assert verified["payment"]["status"] == "paid" and verified["receipt"]["status"] == "accepted"
    assert not any(verified["actions"].values())
    assert mock_provider["post_calls"] == 1


async def test_recovery_metadata_respects_existing_profile_guard(client, product, checkout_dependencies, mock_provider, monkeypatch):
    from app.core.config import settings

    mock_provider["create_error"] = 500
    response = await client.post(
        BASE + "/checkouts", json=payload(product).model_dump(mode="json"),
        headers=auth(1, **{"Idempotency-Key": str(uuid4())}),
    )
    assert response.status_code == 201
    sale = response.json()
    detail_url = BASE + "/sales/" + str(sale["order_id"])
    monkeypatch.setattr(settings, "master_mono_invoice_create_enabled", False)
    assert (await client.get(detail_url, headers=auth(1))).json()["invoice_recovery"]["can_attach"]
    monkeypatch.setattr(settings, "master_mono_checkbox_link_confirmed", False)
    detail = (await client.get(detail_url, headers=auth(1))).json()
    assert not detail["invoice_recovery"]["can_attach"]
    assert "master_mono_disabled" in detail["blocking_reasons"]
    own = (await client.get(BASE + "/checkouts/" + sale["checkout_id"], headers=auth(1))).json()
    assert not own["actions"]["can_recover_invoice"]
    assert mock_provider["post_calls"] == 1



@pytest.mark.parametrize("failure, status, code", [
    ("monobank_unavailable", 503, "master_mono_recovery_unavailable"),
    ("monobank_proof_invalid", 409, "master_mono_recovery_mismatch"),
    ("monobank_not_found", 404, "master_mono_recovery_invoice_not_found"),
])
async def test_recovery_provider_failure_preserves_unbound_sale(
    client, product, checkout_dependencies, mock_provider, monkeypatch, failure, status, code,
):
    from app.services.monobank_provider import MonobankError, MonobankGateway

    mock_provider["create_error"] = 500
    made = await client.post(
        BASE + "/checkouts", json=payload(product).model_dump(mode="json"),
        headers=auth(1, **{"Idempotency-Key": str(uuid4())}),
    )
    assert made.status_code == 201
    sale = made.json()

    async def inspect_fails(self, invoice_id):
        raise MonobankError(failure)

    monkeypatch.setattr(MonobankGateway, "inspect_invoice", inspect_fails)
    result = await client.post(
        f"/api/v1/backoffice/master-mono/orders/{sale['order_id']}/recover-invoice",
        json={"expected_revision": sale["revision"], "invoice_id": mock_provider["invoice_id"]},
        headers=auth(1, **{"Idempotency-Key": str(uuid4())}),
    )
    assert result.status_code == status and result.json()["detail"]["code"] == code
    detail = (await client.get(BASE + "/sales/" + str(sale["order_id"]), headers=auth(1))).json()
    assert detail["revision"] == sale["revision"] and detail["invoice_recovery"]["can_attach"]
    assert detail["payment"]["invoice_id"] is None and mock_provider["post_calls"] == 1


@pytest.mark.parametrize("actor", [1, 2])
async def test_unknown_sale_remains_discoverable_during_another_explicit_sale(
    client, database, product, checkout_dependencies, mock_provider, actor,
):
    from app.models.master_mono import MasterMonoBinding, MasterMonoCreateRequest

    async with database() as session:
        item = await session.get(Product, product.id)
        item.stock_quantity = 2
        await session.commit()

    async def create(body, key):
        return await client.post(
            BASE + "/checkouts", json=body, headers=auth(actor, **{"Idempotency-Key": key}),
        )

    async def read(path, **params):
        response = await client.get(BASE + path, headers=auth(actor), params=params)
        assert response.status_code == 200, response.text
        return response.json()

    original_body, original_key = payload(product).model_dump(mode="json"), str(uuid4())
    mock_provider["create_error"] = 500
    original = await create(original_body, original_key)
    assert original.status_code == 201, original.text
    parked = original.json()
    parked_path = "/checkouts/" + parked["checkout_id"]
    intent_path = "/checkouts/by-intent/" + original_body["intent_id"]
    assert parked["payment"]["status"] == "unknown" and parked["payment"]["invoice_id"] is None
    assert parked["payment"]["qr_payload"] is None and "creation_unknown" in parked["blocking_reasons"]
    assert not parked["actions"]["can_start_new"] and not parked["actions"]["can_resume"]

    async def original_facts():
        async with database() as session:
            request = await session.scalar(select(MasterMonoCreateRequest).where(
                MasterMonoCreateRequest.order_id == parked["order_id"],
            ))
            root = await session.get(POSCheckoutIntent, parked["checkout_id"])
            order = await session.get(Order, parked["order_id"])
            return (request.id, request.reference, request.operator_id, root.intent_id,
                    order.created_by_user_id, order.revision, order.status)

    saved_facts = await original_facts()
    calls_before_navigation = list(mock_provider["calls"])
    # Independent HTTP reads model repeated selection and reload without any command.
    first_open, reloaded, active_before = await asyncio.gather(
        read(parked_path), read(intent_path), read("/checkouts/active"),
    )
    assert first_open == reloaded == parked
    assert active_before["total"] == 1 and active_before["items"] == [parked]
    assert mock_provider["calls"] == calls_before_navigation

    # Two explicit new intents compete for the unit left after the first reserve.
    mock_provider.update(create_error=None, invoice_id="synthetic_distinct_sale")
    one, two = await asyncio.gather(
        create(payload(product).model_dump(mode="json"), str(uuid4())),
        create(payload(product).model_dump(mode="json"), str(uuid4())),
    )
    assert sorted([one.status_code, two.status_code]) == [201, 409], (one.text, two.text)
    winner, loser = (one, two) if one.status_code == 201 else (two, one)
    assert loser.json()["detail"]["code"] == "out_of_stock"
    other = winner.json()
    assert other["order_id"] != parked["order_id"] and other["intent_id"] != parked["intent_id"]
    assert other["payment"]["invoice_id"] == "synthetic_distinct_sale"
    assert mock_provider["post_calls"] == 2

    before_reads = list(mock_provider["calls"])
    front, back = await asyncio.gather(
        read("/checkouts/active", page=1, page_size=1),
        read("/checkouts/active", page=2, page_size=1),
    )
    assert front["total"] == back["total"] == 2
    assert [front["items"][0]["checkout_id"], back["items"][0]["checkout_id"]] == [
        other["checkout_id"], parked["checkout_id"],
    ]
    first = await read("/checkouts/active", sort="priority", page_size=1)
    second = await read("/checkouts/active", sort="priority", page=2, page_size=1)
    assert first["items"] == [parked] and second["items"] == [other]
    assert first["total"] == second["total"] == 2
    assert (await read("/checkouts/active", product_id=[product.id + 999, product.id]))["total"] == 2
    private = await client.get(BASE + "/checkouts/active", headers=auth(3),
                               params={"sort": "priority", "product_id": product.id})
    assert private.status_code == 200 and private.json()["total"] == 0
    for params in ({"sort": "bad"}, {"product_id": 0}, {"product_id": list(range(1, 22))}):
        invalid = await client.get(BASE + "/checkouts/active", headers=auth(actor), params=params)
        assert invalid.status_code == 422
    assert (await read("/checkouts/active", product_id=product.id + 999))["total"] == 0
    assert await read(parked_path) == await read(intent_path) == parked
    assert (await client.get(BASE + parked_path, headers=auth(3))).status_code == 404
    replay = await create(original_body, original_key)
    assert replay.status_code == 200 and replay.json() == parked
    assert mock_provider["calls"] == before_reads

    async def command(operation, revision):
        return await client.post(
            BASE + "/checkouts/" + other["checkout_id"] + "/" + operation,
            json={"expected_revision": revision}, headers=auth(actor, **{"Idempotency-Key": str(uuid4())}),
        )

    mock_provider.update(status="success", checks=[receipt()])
    paid = await command("refresh", other["revision"])
    assert paid.status_code == 200 and paid.json()["actions"]["can_handover"]
    assert (await read("/checkouts/active", sort="priority", page_size=1))["items"] == [paid.json()]
    completed = await command("handover", paid.json()["revision"])
    assert completed.status_code == 200 and completed.json()["actions"]["can_start_new"]
    assert (await read("/checkouts/active"))["items"] == [parked]
    assert await original_facts() == saved_facts
    async with database() as session:
        item = await session.get(Product, product.id)
        assert (item.stock_quantity, item.reserved_quantity) == (1, 1)
        assert await session.scalar(select(func.count()).select_from(MasterMonoCreateRequest)) == 2
        assert await session.scalar(select(func.count()).select_from(MasterMonoBinding)) == 1
    assert mock_provider["post_calls"] == 2


async def test_sale_detail_expired_close_requires_superuser_and_fresh_command(client, product, mock_provider):
    mock_provider["page_url"] = None
    made = await client.post(BASE + "/checkouts", headers=auth(**{"Idempotency-Key": str(uuid4())}),
        json=payload(product).model_copy(update={"expected_amount_minor": 19900}).model_dump(mode="json"))
    assert made.status_code == 201, made.text
    view = made.json()
    assert "can_check_expired_close" not in view and view["payment"]["status"] == "unknown"
    detail_url = f'{BASE}/sales/{view["order_id"]}'
    close_url = f'/api/v1/backoffice/master-mono/orders/{view["order_id"]}/close-expired-unpaid'
    provider_calls = list(mock_provider["calls"])
    assert (await client.get(detail_url, headers=auth(2))).status_code == 403
    assert (await client.post(close_url, headers=auth(2, **{"Idempotency-Key": str(uuid4())}),
        json={"expected_revision": view["revision"]})).status_code == 403
    detail = await client.get(detail_url, headers=auth(1))
    assert detail.status_code == 200, detail.text
    assert detail.json()["can_check_expired_close"] is True and detail.json()["payment"]["status"] == "unknown"
    assert mock_provider["invoice_id"] not in detail.text
    headers = auth(1, **{"Idempotency-Key": str(uuid4())})
    stale = await client.post(close_url, headers=headers, json={"expected_revision": view["revision"] + 1})
    assert stale.status_code == 409 and stale.json()["detail"]["code"] == "revision_conflict"
    assert mock_provider["calls"] == provider_calls

    refused = await client.post(close_url, headers=headers, json={"expected_revision": view["revision"]})
    assert refused.status_code == 409 and refused.json()["detail"]["code"] == "master_mono_close_unpaid_unproven"
    mock_provider.update(status="expired", final_amount=None)
    body = {"expected_revision": view["revision"]}
    closed = await client.post(close_url, headers=headers, json=body)
    assert closed.status_code == 200 and closed.json()["status"] == "cancelled"
    provider_calls = list(mock_provider["calls"])
    assert (await client.post(close_url, headers=headers, json=body)).json() == closed.json()
    closed_detail = (await client.get(detail_url, headers=auth(1))).json()
    assert closed_detail["stock_outcome"] == "reserve_released"
    assert closed_detail["operations"][0]["actor"]["user_id"] == 1
    assert not closed_detail["manual_cancel_reason"]
    assert closed_detail["can_check_expired_close"] is False and closed_detail["order_status"] == "cancelled"
    assert mock_provider["calls"] == provider_calls


@pytest.mark.parametrize("create_error", [500, None])
async def test_sale_detail_hides_expired_close_without_eligible_candidate(client, product, mock_provider, create_error):
    mock_provider["create_error"] = create_error
    made = await client.post(BASE + "/checkouts", headers=auth(**{"Idempotency-Key": str(uuid4())}),
        json=payload(product).model_copy(update={"expected_amount_minor": 19900}).model_dump(mode="json"))
    assert made.status_code == 201, made.text
    calls = list(mock_provider["calls"])
    detail = await client.get(f'{BASE}/sales/{made.json()["order_id"]}', headers=auth(1))
    assert detail.status_code == 200 and detail.json()["can_check_expired_close"] is False
    assert not detail.json()["can_manual_cancel"]
    assert mock_provider["calls"] == calls


async def test_my_sales_is_paginated_private_history_and_reopens_only_existing_checkouts(
    client, database, product, real_price_checkout_dependencies, mock_provider,
):
    from app.models.inventory import InventoryMovement
    from app.models.master_mono import MasterMonoCreateRequest
    from app.models.order import OrderPayment

    async with database() as session:
        item = await session.get(Product, product.id)
        item.sku = "POS_OWN_HISTORY"
        item.purchase_unit_cost = Decimal("50.00")
        await session.commit()

    async def checkout(actor_id=2, *, item=product, amount=9900):
        body = payload(item).model_copy(update={"expected_amount_minor": amount}).model_dump(mode="json")
        response = await client.post(BASE + "/checkouts", json=body,
            headers=auth(actor_id, **{"Idempotency-Key": str(uuid4())}))
        assert response.status_code == 201, response.text
        return response.json(), body

    first, _ = await checkout()
    accepted = await ready(database, mock_provider, first)
    handover = await client.post(BASE + f'/checkouts/{first["checkout_id"]}/handover',
        json={"expected_revision": accepted["revision"]}, headers=auth(2, **{"Idempotency-Key": str(uuid4())}))
    assert handover.status_code == 200 and handover.json()["order_status"] == "completed"

    mock_provider.update(invoice_id="synthetic_closed_invoice", status="created", page_url=None, checks=[])
    closing, closing_body = await checkout()
    mock_provider.update(status="expired", final_amount=None)
    closed = await client.post(f'/api/v1/backoffice/master-mono/orders/{closing["order_id"]}/close-expired-unpaid',
        json={"expected_revision": closing["revision"]}, headers=auth(1, **{"Idempotency-Key": str(uuid4())}))
    assert closed.status_code == 200, closed.text
    calls_after_close = list(mock_provider["calls"])
    replay = await client.post(BASE + "/checkouts", json=closing_body,
        headers=auth(2, **{"Idempotency-Key": str(uuid4())}))
    assert replay.status_code == 200 and replay.json()["order_id"] == closing["order_id"]
    assert mock_provider["calls"] == calls_after_close

    mock_provider.update(invoice_id="synthetic_unknown_invoice", status="created", create_error=500)
    unknown, _ = await checkout()
    mock_provider.pop("page_url")
    mock_provider.update(invoice_id="synthetic_pending_invoice", create_error=None)
    async with database() as session:
        higher_price = Product(name="Second inventory product", slug="pos-history-higher-price",
            sku="POS_OWN_HISTORY_ALT", price=Decimal("120.00"), shop_price=Decimal("120.00"),
            purchase_unit_cost=Decimal("60.00"), stock_quantity=3)
        session.add(higher_price)
        await session.commit()
    pending, _ = await checkout(item=higher_price, amount=11900)
    mock_provider.pop("final_amount")  # The expired invoice's empty final amount cannot carry over.
    await ready(database, mock_provider, pending)
    mock_provider.update(invoice_id="synthetic_other_seller_invoice", status="created", checks=[])
    foreign, _ = await checkout(3, item=higher_price, amount=11900)

    # Use an exact timestamp tie across both owners to verify a deterministic secondary order.
    async with database() as session:
        await session.execute(text("UPDATE orders SET created_at = '2026-01-01T12:00:00Z'"))
        await session.commit()

    async def facts():
        async with database() as session:
            return tuple([
                await session.scalar(select(func.count()).select_from(model))
                for model in (Order, POSCheckoutIntent, MasterMonoCreateRequest, OrderPayment, InventoryMovement)
            ])
    ledger_before = await facts()
    bank_before = list(mock_provider["calls"])
    path = BASE + "/my-sales"
    assert (await client.get(path)).status_code == 401
    assert (await client.get(BASE + "/sales", headers=auth(2))).status_code == 403
    assert (await client.get(path, headers=auth(1))).json()["total"] == 0
    dated = await client.get(path, headers=auth(2), params={
        "date_from": "2026-01-01", "date_to": "2026-01-01", "order_status": "pending", "page_size": 1,
    })
    assert dated.status_code == 200
    assert dated.json()["total"] == 2 and len(dated.json()["items"]) == 1
    outside = await client.get(path, headers=auth(2), params={"date_to": "2025-12-31"})
    assert outside.json()["total"] == 0
    invalid = await client.get(path, headers=auth(2), params={"date_from": "2026-02-01", "date_to": "2026-01-01"})
    assert invalid.status_code == 422
    pages = []
    for number in (1, 2, 3):
        response = await client.get(path, headers=auth(2), params={"page": number, "page_size": 2})
        assert response.status_code == 200, response.text
        assert response.headers["Cache-Control"] == "private, no-store"
        value = response.json()
        assert (value["total"], value["page"], value["page_size"]) == (4, number, 2)
        assert not {"invoice_id", "qr_payload", "invoice_recovery"} & {k for item in value["items"] for k in item}
        pages.extend(value["items"])
    assert [row["order_id"] for row in pages] == [pending["order_id"], unknown["order_id"], closing["order_id"], first["order_id"]]
    assert all(row["employee"]["user_id"] == 2 for row in pages)
    assert [(row["order_status"], row["payment_status"], row["handover_status"]) for row in pages] == [
        ("pending", "paid", "ready"), ("pending", "unknown", "not_ready"),
        ("cancelled", "expired", "not_ready"), ("completed", "paid", "handed_over"),
    ]
    assert (pages[0]["status"], pages[0]["receipt_status"]) == ("ready_to_handover", "accepted")
    assert pages[1]["status"] == "requires_review"

    async def list_sales(**params):
        response = await client.get(path, headers=auth(2), params=params)
        assert response.status_code == 200, response.text
        return response.json()

    active = await list_sales(scope="active", sort="oldest", page_size=1)
    assert active["total"] == 2 and [r["order_id"] for r in active["items"]] == [unknown["order_id"]]
    active_second = await list_sales(scope="active", sort="oldest", page=2, page_size=1)
    assert active_second["total"] == 2 and [r["order_id"] for r in active_second["items"]] == [pending["order_id"]]
    for scope, order in (("completed", first), ("cancelled", closing)):
        rows = await list_sales(scope=scope, page_size=1)
        assert rows["total"] == 1 and rows["items"][0]["order_id"] == order["order_id"]
    highest = await list_sales(sort="amount_desc", page_size=1)
    assert highest["items"][0]["order_id"] == pending["order_id"]
    cheapest = await list_sales(sort="amount_asc", q="pos_own_history")
    assert cheapest["total"] == 4
    assert [r["order_id"] for r in cheapest["items"]] == [
        unknown["order_id"], closing["order_id"], first["order_id"], pending["order_id"],
    ]
    assert (await list_sales(q=str(foreign["order_id"])))["total"] == 0
    assert (await list_sales(q=str(first["order_id"])))["items"][0]["order_id"] == first["order_id"]
    assert (await list_sales(q="%"))["total"] == 0
    assert (await list_sales(page=10**21))["items"] == []
    for params in ({"scope": "ready"}, {"sort": "employee_id"}, {"q": "x" * 121}, {"q": chr(0)}):
        denied = await client.get(path, headers=auth(2), params=params)
        assert denied.status_code == 422 and denied.json()["detail"]["code"] == "invalid_command"
    other = (await client.get(path, headers=auth(3))).json()
    assert other["total"] == 1 and other["items"][0]["order_id"] == foreign["order_id"]

    for row in pages:
        state = await client.get(BASE + f'/checkouts/{row["checkout_id"]}', headers=auth(2))
        assert state.status_code == 200 and state.json()["intent_id"] == row["intent_id"]
        assert state.json()["order_id"] == row["order_id"]
        denied = await client.get(BASE + f'/checkouts/{row["checkout_id"]}', headers=auth(3))
        assert denied.status_code == 404
    closed_state = (await client.get(BASE + f'/checkouts/{closing["checkout_id"]}', headers=auth(2))).json()
    assert closed_state["actions"] == {
        "can_close": False,
        "can_resume": False, "can_refresh": False, "can_handover": False, "can_verify_invoice": False,
        "can_recover_invoice": False, "can_start_new": True,
    }
    assert "master_mono_sale_closed" in closed_state["blocking_reasons"]
    assert closed_state["payment"]["invoice_id"] is closed_state["payment"]["qr_payload"] is None
    unknown_state = (await client.get(BASE + f'/checkouts/{unknown["checkout_id"]}', headers=auth(2))).json()
    assert not any(unknown_state["actions"].values())
    assert (await client.get(path, headers=auth(2), params={"page_size": 101})).status_code == 422
    assert await facts() == ledger_before
    assert mock_provider["calls"] == bank_before


@pytest.mark.parametrize(("cost", "supplier", "expected"), [
    ("250.00", "280.00", "499.00"),
    ("57.50", "280.00", "115.00"),
    (None, "250.00", "499.00"),
    ("0.00", "280.00", "0.00"),
])
def test_barbershop_price_endings_and_supplier_fallback(cost, supplier, expected):
    row = Product(price=Decimal(supplier), purchase_unit_cost=Decimal(cost) if cost is not None else None)
    assert row.barbershop_price == Decimal(expected)


async def test_master_pos_and_shop_apply_their_own_base_price(
    client, database, product, real_price_checkout_dependencies, mock_provider,
):
    from app.services.order import OrderService
    from tests.test_inventory_integration import checkout_payload

    async with database() as session:
        item = await session.get(Product, product.id)
        item.purchase_unit_cost = Decimal("250.00")
        item.shop_price = Decimal("720.00")
        item.barcode = "0000012345"
        session.add(AdminUser(id=4, email="ordinary-seller@example.org", hashed_password="unused",
                              can_record_sales=True, can_accept_qr_payments=True, is_active=True))
        await session.commit()

    for uid, amount, site, barbershop in (
        (1, 72000, "720.00", "499.00"), (2, 49900, None, "499.00"), (4, 72000, None, None),
    ):
        search = await client.get(BASE + "/products", params={"q": "0000012345"}, headers=auth(uid))
        assert search.status_code == 200, search.text
        offer = search.json()["items"][0]
        assert (offer["amount_minor"], offer["barbershop_price"], offer["effective_shop_price"]) == (amount, barbershop, site)
        quoted = await client.post(BASE + "/cart/quote", headers=auth(uid),
            json={"items": [{"product_id": product.id, "quantity": 1}]})
        assert quoted.status_code == 200, quoted.text
        assert quoted.json()["amount_minor"] == amount

    body = payload(product).model_dump(mode="json")
    headers = auth(2, **{"Idempotency-Key": str(uuid4())})
    stale = await client.post(BASE + "/checkouts", json={**body, "expected_amount_minor": 72000}, headers=headers)
    assert stale.status_code == 409, stale.text
    offer = stale.json()["detail"]["current_offer"]
    assert (offer["amount_minor"], offer["barbershop_price"], offer["effective_shop_price"]) == (49900, "499.00", None)
    assert mock_provider["post_calls"] == 0

    created = await client.post(BASE + "/checkouts", json={**body, "expected_amount_minor": 49900}, headers=headers)
    assert created.status_code == 201, created.text
    assert created.json()["amount_minor"] == mock_provider["amount"] == 49900
    assert mock_provider["basket"][0]["sum"] == 49900

    async with database() as session:
        online = await OrderService().create_order(session, checkout_payload(product.id))
        assert online.channel == "shop"
        assert online.total_amount == Decimal("720.00")

@pytest.mark.parametrize("actor", [1, 2])
async def test_valid_upc_search_prefers_exact_stored_form(client, database, product, actor):
    short = "036000291452"
    padded = "0" + short
    async with database() as session:
        item = await session.get(Product, product.id)
        item.barcode = short
        await session.commit()
        result = await client.get(BASE + "/products", headers=auth(actor), params={"q": padded})
        assert result.json()["items"][0]["barcode"] == short
        second = Product(name="A barcode match", slug=uuid4().hex, sku=uuid4().hex,
                         price=Decimal("100"), stock_quantity=2, barcode=padded)
        session.add(second)
        await session.commit()
    for scanned in (short, padded):
        result = await client.get(BASE + "/products", headers=auth(actor), params={"q": scanned, "page_size": 1})
        assert result.json()["total"] == 2
        assert result.json()["items"][0]["barcode"] == scanned


async def test_manual_cancel_unknown_sale(client, product, database, mock_provider):
    mock_provider["create_error"] = 500
    made = await client.post(BASE + "/checkouts", headers=auth(**{"Idempotency-Key": str(uuid4())}),
        json=payload(product).model_copy(update={"expected_amount_minor": 19900}).model_dump(mode="json"))
    assert made.status_code == 201, made.text
    order_id = made.json()["order_id"]
    url = f"{BASE}/sales/{order_id}"
    assert not (await client.get(url, headers=auth(1))).json()["can_manual_cancel"]
    # Age only the synthetic dispatch in this disposable database.
    async with database() as session:
        await session.execute(text("ALTER TABLE master_mono_create_requests DISABLE TRIGGER immutable_master_dispatch"))
        await session.execute(text("UPDATE master_mono_create_requests SET created_at=now()-interval '53 days' WHERE order_id=:id"), {"id": order_id})
        await session.execute(text("ALTER TABLE master_mono_create_requests ENABLE TRIGGER immutable_master_dispatch"))
        await session.commit()
    detail = (await client.get(url, headers=auth(1))).json()
    assert detail["can_manual_cancel"], detail
    headers = auth(1, **{"Idempotency-Key": str(uuid4())})
    body = dict(expected_revision=detail["revision"], reason="Тестовий продаж", reconciled=True)

    async def cancel(h=headers, **changes):
        return await client.post(url + "/cancel", headers=h, json={**body, **changes})

    assert (await cancel(auth(2, **{"Idempotency-Key": str(uuid4())}))).status_code == 403
    assert (await cancel(reason="   ")).status_code == 422
    assert (await cancel(reconciled=False)).status_code == 422
    assert (await cancel(expected_revision=detail["revision"]+1)).status_code == 409
    mock_provider["statement_status"] = 503
    assert (await cancel()).status_code == 503
    mock_provider.update(statement_status=200, statement=[dict(reference=mock_provider["reference"], invoiceId="existing")])
    assert (await cancel()).json()["detail"]["code"] == "pos_invoice_found"
    async with database() as session:
        row = await session.get(Product, product.id)
        stock = row.stock_quantity
        assert row.reserved_quantity == 1
    mock_provider["statement"] = []
    first, replay = await asyncio.gather(cancel(), cancel())
    assert first.status_code == 200, first.text
    assert replay.json() == first.json()
    assert (await cancel(auth(1, **{"Idempotency-Key": str(uuid4())}))).status_code == 409
    after = (await client.get(url, headers=auth(1))).json()
    assert after["order_status"] == "cancelled" and not after["can_manual_cancel"]
    assert after["manual_cancel_reason"] == body["reason"]
    assert after["stock_outcome"] == "reserve_released" and not after["refunded"]
    [operation] = after["operations"]
    assert operation["kind"] == "cancelled" and operation["actor"]["user_id"] == 1
    assert operation["reason"] == body["reason"] and datetime.fromisoformat(operation["at"])
    [summary] = (await client.get(BASE + "/sales", headers=auth(1))).json()["items"]
    assert summary["stock_outcome"] == "reserve_released" and not summary["refunded"]
    assert "operations" not in summary and "manual_cancel_reason" not in summary
    async with database() as session:
        row = await session.get(Product, product.id)
        assert row.reserved_quantity == 0 and row.stock_quantity == stock
        assert (await session.execute(text("SELECT actor_id, reason FROM pos_manual_cancellations WHERE order_id=:id"),
                                      {"id": order_id})).one() == (1, body["reason"])
