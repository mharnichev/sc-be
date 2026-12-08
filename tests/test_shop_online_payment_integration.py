"""Durable Shop dispatch and owner access against disposable migrated localhost PG.

All provider traffic uses httpx.MockTransport, including invoice/create.
"""
import asyncio
import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from pydantic import SecretStr
from sqlalchemy import func, select, text
from sqlalchemy.exc import DBAPIError

from app.core.config import settings
from app.core.database import get_db_session
from app.dependencies.auth import get_optional_current_customer
from app.models.admin_user import AdminUser
from app.models.customer import Customer
from app.models.order import Order, OrderPayment, OrderStatus
from app.models.product import Product
from app.models.shop_online_payment import ShopOnlinePaymentRequest
from app.models.shop_mono_checkbox import ShopMonoCheckboxReceipt
from app.schemas.shop_online_payment import OnlinePaymentRecovery
from app.services import shop_online_payment as service, shop_payments as payments, shop_sales as sales, mono_checkbox_poll as poll
from app.services.monobank_provider import MonobankGateway
from app.services.browser_access_tokens import CustomerPrincipal
from app.services.order import OrderService
from app.api.v1.routes.shop_online_payment import public_router
from tests.test_shop_fiscal_integration import template_database, database, checkout_dependencies  # noqa: F401
from tests.test_shop_sales_integration import seed, execute
from app.schemas.shop_sales import ShopPhysicalCommand

pytestmark = pytest.mark.anyio


@pytest.fixture(scope="module")
def anyio_backend():
    return "asyncio"


@pytest.fixture
def online(monkeypatch):
    for name, value in dict(app_env="test", shop_order_operations_enabled=True, shop_payments_enabled=True,
        shop_mono_checkbox_enabled=True, shop_checkbox_enabled=False, shop_checkbox_profile=None,
        shop_fiscal_mock_enabled=False, shop_monobank_live_transport_enabled=False, shop_checkout_enabled=False,
        shop_online_payment_enabled=True, shop_online_payment_invoice_create_enabled=True,
        shop_online_payment_link_confirmed=True, shop_online_payment_operator_id=1,
        shop_online_payment_fiscal_policy={"id":"synthetic-shop-tax8","tax_codes":[8],"unit":"шт."},
        mono_checkbox_auto_enabled=True, master_mono_enabled=False).items():
        monkeypatch.setattr(settings, name, value)
    monkeypatch.setattr(sales, "fiscal_policy", sales.UnavailableFiscalPolicy())
    token = "synthetic-online-only"
    profile = dict(id="synthetic-online", merchant_id="synthetic-merchant", environment="production",
        token_sha256=sha256(token.encode()).hexdigest(), external_fiscalization_disabled=False)
    monkeypatch.setattr(settings, "shop_monobank_token", SecretStr(token))
    monkeypatch.setattr(settings, "shop_monobank_profile", profile)
    state = dict(posts=0, calls=[], unknown=False, status="processing", checks=[], reference=None, amount=10000, readiness_hook=None, transport=None)
    def handler(request):
        state['calls'].append((request.method, request.url.path))
        if request.url.path.endswith('/details'):
            if state['readiness_hook']:
                state['readiness_hook']()
            return httpx.Response(200,json={"merchantId":profile['merchant_id']})
        if request.method == 'POST':
            assert request.url.path == '/api/merchant/invoice/create'
            body=json.loads(request.content)
            state.update(posts=state['posts']+1, reference=body['merchantPaymInfo']['reference'], amount=body['amount'], create_body=body)
            if state['unknown']:
                raise httpx.ReadTimeout('synthetic lost acknowledgement')
            invoice_id = state.get('invoice_id', 'syntheticOnlineInvoice')
            return httpx.Response(200,json={"invoiceId":invoice_id, "pageUrl":state.get("page_url", f"https://pay.mbnk.biz/{invoice_id}")})
        if request.url.path.endswith('/statement'):
            return httpx.Response(200, json={"list": state.get('statement', [])})
        if request.url.path.endswith('/fiscal-checks'):
            return httpx.Response(200,json={"checks":state['checks']})
        if request.url.params.get('invoiceId') == 'unavailableCandidate':
            return httpx.Response(404)
        if state.get('status_unavailable'):
            return httpx.Response(503)
        now=state.get("payment_event_at") or datetime.now(UTC).isoformat()
        return httpx.Response(200,json=dict(invoiceId=request.url.params['invoiceId'],reference=state['reference'],
            ccy=980,amount=state['amount'],finalAmount=state.get('final_amount', state['amount']),status=state['status'],createdDate=now,modifiedDate=now))
    transport=httpx.MockTransport(handler)
    state['transport']=transport
    monkeypatch.setattr(service,'gateway',lambda:MonobankGateway(transport=transport,create_capability='shop'))
    monkeypatch.setattr(payments,'gateway',lambda:MonobankGateway(transport=transport))
    return state


async def prepared(database):
    identifier, product = await seed(database, method='onlineCard')
    async with database() as session:
        order=await session.get(Order,identifier)
        return identifier,product,order.guest_payment_token


async def non_owner_customer_principal(database):
    async with database() as session:
        customer = Customer(phone="+380500008888", name="Synthetic non-owner",
            phone_verified_at=datetime.now(UTC), is_active=True)
        session.add(customer)
        await session.flush()
        principal = CustomerPrincipal(id=customer.id, session_version=customer.session_version,
            is_active=customer.is_active, is_verified=customer.is_verified)
        await session.commit()
        return principal


async def start(database, identifier, token, key=None):
    async with database() as session:
        return await service.start(session, identifier, None, token, key or str(uuid4()))


async def test_concurrent_keys_restart_and_lost_response_never_repeat_post(database, checkout_dependencies, online):
    identifier,_,token=await prepared(database)
    online['unknown']=True
    key=str(uuid4())
    results=await asyncio.gather(*(start(database,identifier,token,key) for _ in range(2)))
    assert {r.status for r in results} == {'creation_unknown'}
    online['unknown']=False
    assert (await start(database,identifier,token)).status=='creation_unknown'
    assert online['posts']==1
    async with database() as session:
        assert await session.scalar(select(func.count()).select_from(ShopOnlinePaymentRequest))==1
        with pytest.raises(HTTPException) as denied:
            await OrderService().update_status(session,identifier,OrderStatus.cancelled,admin_user_id=1)
        assert denied.value.status_code==409
    async with database() as session:
        with pytest.raises(DBAPIError):
            await session.execute(text('UPDATE shop_online_payment_requests SET reference=reference'))
            await session.commit()


async def test_exact_recovery_uses_get_only(database, checkout_dependencies, online):
    identifier,_,token=await prepared(database)
    online['unknown']=True
    await start(database,identifier,token)
    async with database() as session:
        order=await session.get(Order,identifier)
        actor=await session.get(AdminUser,1)
        online['reference']='00000000-0000-4000-8000-000000000000'
        with pytest.raises(HTTPException):
            await service.recover(session,actor,identifier,OnlinePaymentRecovery(expected_revision=order.revision,invoice_id='syntheticOnlineInvoice'),str(uuid4()))
    async with database() as session:
        order=await session.get(Order,identifier)
        online['reference']=order.shop_online_payment_request.reference
        result=await service.recover(session,await session.get(AdminUser,1),identifier,
            OnlinePaymentRecovery(expected_revision=order.revision,invoice_id='syntheticOnlineInvoice'),str(uuid4()))
        assert result.status=='waiting' and result.page_url
    assert online['posts']==1


async def test_owner_routes_scope_revocation_and_no_provider_reads(database, checkout_dependencies, online):
    identifier,_,token=await prepared(database)
    app=FastAPI();app.include_router(public_router)
    async def db():
        async with database() as session: yield session
    app.dependency_overrides[get_db_session]=db
    app.dependency_overrides[get_optional_current_customer]=lambda:None
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://test') as client:
        for candidate in [None,'invalid']:
            response=await client.get(f'/orders/{identifier}/online-payment',headers={'X-Order-Payment-Token':candidate} if candidate else {})
            assert response.status_code==404
        async with database() as session:
            order=await session.get(Order,identifier)
            tracking=order.guest_tracking_url.rsplit('/',1)[-1]
        assert (await client.get(f'/orders/{identifier}/online-payment',headers={'X-Order-Payment-Token':tracking})).status_code==404
        result=await client.get(f'/orders/{identifier}/online-payment',headers={'X-Order-Payment-Token':token})
        assert result.status_code==200 and result.headers['cache-control']=='no-store'
        assert result.json()['status']=='not_started' and online['calls']==[]
        customer = await non_owner_customer_principal(database)
        app.dependency_overrides[get_optional_current_customer]=lambda:customer
        assert (await client.get(f'/orders/{identifier}/online-payment',headers={'X-Order-Payment-Token':token})).status_code==404
        app.dependency_overrides[get_optional_current_customer]=lambda:None
        async with database() as session:
            order=await session.get(Order,identifier);order.guest_tracking_revoked_at=datetime.now(UTC);await session.commit()
        assert (await client.get(f'/orders/{identifier}/online-payment',headers={'X-Order-Payment-Token':token})).status_code==404


@pytest.mark.parametrize('flag',['shop_online_payment_enabled','shop_online_payment_invoice_create_enabled','shop_online_payment_link_confirmed','mono_checkbox_auto_enabled'])
async def test_closed_flags_cannot_dispatch(database,checkout_dependencies,online,monkeypatch,flag):
    identifier,_,token=await prepared(database)
    monkeypatch.setattr(settings,flag,False)
    with pytest.raises(HTTPException):await start(database,identifier,token)
    assert online['posts']==0


async def test_disabled_operator_cod_and_profile_drift_fail_closed(database,checkout_dependencies,online,monkeypatch):
    identifier,_,token=await prepared(database)
    async with database() as session:
        actor=await session.get(AdminUser,1);actor.is_active=False;await session.commit()
    with pytest.raises(HTTPException):await start(database,identifier,token)
    async with database() as session:
        actor=await session.get(AdminUser,1);actor.is_active=True
        order=await session.get(Order,identifier);order.payment_method='cashOnDelivery';await session.commit()
    with pytest.raises(HTTPException):await start(database,identifier,token)
    assert online['posts']==0
    async with database() as session:
        order=await session.get(Order,identifier);order.payment_method='onlineCard';await session.commit()
    await start(database,identifier,token)
    profile=dict(settings.shop_monobank_profile,id='other-profile')
    monkeypatch.setattr(settings,'shop_monobank_profile',profile)
    with pytest.raises(HTTPException):await start(database,identifier,token)
    assert online['posts']==1


async def test_poll_late_receipt_and_physical_stock_once(database,checkout_dependencies,online):
    identifier,product,token=await prepared(database)
    result=await start(database,identifier,token)
    assert result.status=='waiting' and online['posts']==1
    online['status']='success'
    assert await poll.poll_once(database)=={'checked':1,'blocked':0}
    async with database() as session:
        state=await service.read(session,identifier,None,token)
        assert state.status=='paid_receipt_pending' and state.paid
        p=await session.get(Product,product);assert p.stock_quantity==4 and p.reserved_quantity==1
        await session.execute(text("UPDATE mono_checkbox_poll_state SET last_attempt_at=now()-interval '2 hours'"));await session.commit()
    online['checks']=[dict(id=str(uuid4()),status='done',type='sale',fiscalizationSource='checkbox',taxUrl='https://cabinet.tax.gov.ua/cashregs/check?id=synthetic')]
    assert await poll.poll_once(database)=={'checked':1,'blocked':0}
    async with database() as session:
        state=await service.read(session,identifier,None,token)
        assert state.status=='accepted' and state.receipt_accepted
        receipt=await session.scalar(select(ShopMonoCheckboxReceipt))
        assert receipt.snapshot['reports_imported'] is False and receipt.snapshot['structured_totals_verified'] is False
        order=await sales.load_order(session,identifier);revision=order.revision
    command=ShopPhysicalCommand(expected_revision=revision,evidence='synthetic pickup')
    key=str(uuid4())
    await execute(database,identifier,command,'handover',key=key)
    await execute(database,identifier,command,'handover',key=key)
    async with database() as session:
        p=await session.get(Product,product);assert p.stock_quantity==3 and p.reserved_quantity==0
        assert await session.scalar(select(func.count()).select_from(OrderPayment))==1


def test_discount_basket_splits_exact_cents(online):
    order=SimpleNamespace(total_amount=Decimal('9.99'),items=[
        SimpleNamespace(id=1,quantity=2,total_price=Decimal('8.00'),price=Decimal('4.00'),product_name='One',product_id=1),
        SimpleNamespace(id=2,quantity=1,total_price=Decimal('4.00'),price=Decimal('4.00'),product_name='Two',product_id=2)])
    basket,policy=service.basket_for(order)
    assert sum(line['total'] for line in basket)==999
    assert all(line['qty']*line['sum']==line['total'] and line['tax']==[8] for line in basket)
    assert sum(line['qty'] for line in basket)==3


async def test_expired_invoice_hides_payment_link_without_new_creation(database,checkout_dependencies,online):
    identifier,_,token=await prepared(database)
    await start(database,identifier,token)
    online['status']='expired'
    assert await poll.poll_once(database)=={'checked':1,'blocked':0}
    async with database() as session:
        state=await service.read(session,identifier,None,token)
        assert state.status=='requires_review' and state.page_url is None and not state.paid
    assert (await start(database,identifier,token)).status=='requires_review'
    assert online['posts']==1


async def test_authenticated_customer_ownership_and_expired_guest_token(database,checkout_dependencies,online):
    from app.models.customer import Customer
    from app.core.security import create_scoped_token
    identifier,_,token=await prepared(database)
    expired=create_scoped_token(identifier,'guest_order_payment',datetime.now(UTC)-timedelta(seconds=1))
    async with database() as session:
        with pytest.raises(HTTPException):await service.read(session,identifier,None,expired)
        owner=Customer(phone='+380500001231',name='Synthetic')
        session.add(owner);await session.flush()
        order=await session.get(Order,identifier);order.customer_id=owner.id;await session.commit()
        owner_id=owner.id
    async with database() as session:
        assert (await service.read(session,identifier,SimpleNamespace(id=owner_id))).status=='not_started'
        with pytest.raises(HTTPException):await service.read(session,identifier,SimpleNamespace(id=owner_id+1))
        with pytest.raises(HTTPException):await service.read(session,identifier,None,token)
        started=await service.start(session,identifier,SimpleNamespace(id=owner_id),None,str(uuid4()))
        assert started.status=='waiting'
        request=await session.scalar(select(ShopOnlinePaymentRequest))
        assert request.initiator=='customer' and request.customer_id==owner_id


async def test_invalid_supplied_customer_auth_is_not_guest_fallback(database,checkout_dependencies,online):
    identifier,_,token=await prepared(database)
    app=FastAPI();app.include_router(public_router)
    async def db():
        async with database() as session:yield session
    app.dependency_overrides[get_db_session]=db
    app.dependency_overrides[get_optional_current_customer]=lambda:None
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://test') as client:
        result=await client.get(f'/orders/{identifier}/online-payment',headers={'Authorization':'Bearer invalid','X-Order-Payment-Token':token})
        assert result.status_code==401 and result.headers['cache-control']=='no-store'
    assert online['calls']==[]


@pytest.mark.parametrize('flag',['mono_checkbox_auto_enabled','shop_online_payment_link_confirmed','shop_online_payment_invoice_create_enabled'])
async def test_flags_revoked_during_readiness_prevent_post(database,checkout_dependencies,online,monkeypatch,flag):
    identifier,_,token=await prepared(database)
    online['readiness_hook']=lambda:monkeypatch.setattr(settings,flag,False)
    state=await start(database,identifier,token)
    assert state.status=='creation_failed' and online['posts']==0
    assert state.reason=='invoice_pre_dispatch_failed'
    assert not state.actions.start and not state.actions.retry and not state.actions.change_method
    assert state.actions.contact_support and state.page_url is None
    async with database() as session:
        assert (await service.read(session, identifier, None, token)).status == 'creation_failed'
    assert online['posts'] == 0
    async with database() as session:
        assert await session.scalar(select(func.count()).select_from(ShopOnlinePaymentRequest))==1


async def test_production_poll_transport_path_uses_https_authority(database,checkout_dependencies,online,monkeypatch):
    identifier,_,token=await prepared(database)
    original_client=httpx.AsyncClient
    def mocked_client(*args,**kwargs):
        kwargs['transport']=online['transport']
        return original_client(*args,**kwargs)
    monkeypatch.setattr(httpx,'AsyncClient',mocked_client)
    monkeypatch.setattr(settings,'app_env','production')
    monkeypatch.setattr(settings,'shop_monobank_live_transport_enabled',True)
    monkeypatch.setattr(service,'gateway',lambda:MonobankGateway(create_capability='shop'))
    monkeypatch.setattr(payments,'gateway',lambda:MonobankGateway())
    assert (await start(database,identifier,token)).status=='waiting'
    online['status']='success'
    online['checks']=[dict(id=str(uuid4()),status='done',type='sale',fiscalizationSource='checkbox')]
    assert await poll.poll_once(database)=={'checked':1,'blocked':0}
    async with database() as session:
        state=await service.read(session,identifier,None,token)
        assert state.receipt_accepted
        receipt=await session.scalar(select(ShopMonoCheckboxReceipt))
        assert receipt.authority=='provider' and receipt.proof['transport']=='https'
    assert online['posts']==1


async def test_linked_barber_cannot_be_shop_automation_operator(database,checkout_dependencies,online):
    from app.models.booking import Master
    identifier,_,token=await prepared(database)
    async with database() as session:
        actor=await session.get(AdminUser,1)
        actor.is_superuser=False;actor.can_record_sales=True
        session.add(Master(admin_user_id=1,full_name='Synthetic barber'))
        await session.commit()
    with pytest.raises(HTTPException) as denied:
        await start(database,identifier,token)
    assert denied.value.status_code==403 and online['posts']==0


async def test_operator_permissions_revoked_after_readiness_prevent_dispatch(database,checkout_dependencies,online,monkeypatch):
    identifier,_,token=await prepared(database)
    original=MonobankGateway.readiness
    async def readiness(provider):
        result=await original(provider)
        async with database() as session:
            actor=await session.get(AdminUser,1);actor.is_active=False;await session.commit()
        return result
    monkeypatch.setattr(MonobankGateway,'readiness',readiness)
    assert (await start(database,identifier,token)).status=='creation_failed'
    assert online['posts']==0


async def test_scoped_online_issuer_coexists_with_cod_internal_policy(database,checkout_dependencies,online,monkeypatch):
    from app.services import shop_mono_checkbox as direct, shop_fiscal
    monkeypatch.setattr(settings,'shop_fiscal_mock_enabled',True)
    identifier,_,token=await prepared(database)
    assert (await start(database,identifier,token)).status=='waiting'
    cod_id,_=await seed(database,method='cashOnDelivery')
    async with database() as session:
        online_order=await sales.load_order(session,identifier)
        cod_order=await sales.load_order(session,cod_id)
        assert direct.selected(online_order) and not direct.selected(cod_order)
        assert isinstance(sales.effective_fiscal_policy(online_order),direct.DirectFiscalPolicy)
        assert sales.effective_fiscal_policy(cod_order) is shop_fiscal.bound_policy
        with pytest.raises(HTTPException) as denied:direct.deny_internal_issuer(online_order)
        assert denied.value.detail['code']=='mono_checkbox_external_issuer_required'
        assert online_order.shop_online_payment_request.policy['tax_codes']==[8]
        assert not direct.configuration_reasons(online_order)
        assert not cod_order.shop_payment_intent
    assert online['posts']==1


def test_scoped_selection_retains_existing_internal_facts_and_legacy_global(online,monkeypatch):
    from app.services import shop_mono_checkbox as direct
    order=SimpleNamespace(payment_method='onlineCard',shop_checkbox_binding=object())
    assert not direct.selected(order)
    order.shop_payment_intent=SimpleNamespace(mode='prepayment',profile=settings.shop_monobank_profile,profile_hash=service.digest(settings.shop_monobank_profile))
    assert direct.selected(order)
    assert 'mono_checkbox_fiscal_mode_conflict' in direct.configuration_reasons(order)
    monkeypatch.setattr(settings,'shop_online_payment_enabled',False)
    assert direct.selected(order)  # persisted external binding survives closure
    assert not direct.selected(SimpleNamespace(payment_method='cashOnDelivery',shop_checkbox_binding=object()))
    assert not direct.selected(SimpleNamespace(payment_method='cashOnDelivery',shop_financial_returns=[object()]))
    assert direct.selected(SimpleNamespace(payment_method='cashOnDelivery'))  # unbound legacy global mode


async def test_tax_policy_revoked_during_readiness_prevents_dispatch(database,checkout_dependencies,online,monkeypatch):
    identifier,_,token=await prepared(database)
    online['readiness_hook']=lambda:monkeypatch.setattr(settings,'shop_online_payment_fiscal_policy',{'id':'invalid','tax_codes':[9],'unit':'шт.'})
    assert (await start(database,identifier,token)).status=='creation_failed'
    assert online['posts']==0


async def start_iframe(database, identifier, token, key=None):
    async with database() as session:
        return await service.start(session, identifier, None, token, key or str(uuid4()), presentation='iframe')


async def test_widget_route_durable_mode_same_invoice_reopen_and_key_conflict(database, checkout_dependencies, online):
    from tests.test_shop_online_payment_actions_integration import app_for
    from app.models.shop_sales import ShopOperationAudit
    identifier, _, token = await prepared(database)
    raw_url = 'https://pay.mbnk.biz/widget/opaque-token?mode=frame'
    online['page_url'] = raw_url
    key = str(uuid4())
    headers = {'X-Order-Payment-Token':token, 'Idempotency-Key':key}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app_for(database)), base_url='http://test') as client:
        caps = await client.get('/orders/online-payment-capabilities')
        assert caps.json() == {'enabled':True,'presentation_modes':['redirect','iframe'],'iframe_min_width':576,'iframe_min_height':576}
        rejected = await client.post(f'/orders/{identifier}/online-payment', json={'presentation':'iframe','embed_url':raw_url}, headers=headers)
        assert rejected.status_code == 422 and online['posts'] == 0
        result = await client.post(f'/orders/{identifier}/online-payment', json={'presentation':'iframe'}, headers=headers)
        assert result.status_code == 200, result.text
        assert result.headers['cache-control'] == 'no-store'
        body = result.json()
        assert body['presentation_mode'] == 'iframe' and body['embed_url'] == raw_url
        assert body['redirect_url'] == body['page_url'] == 'https://pay.mbnk.biz/syntheticOnlineInvoice'
        assert body['paid'] is False and body['receipt_accepted'] is False
        await client.get(f'/orders/{identifier}/online-payment', headers=headers)
        replay = await client.post(f'/orders/{identifier}/online-payment', json={'presentation':'iframe'}, headers=headers)
        assert replay.json() == body
        conflict = await client.post(f'/orders/{identifier}/online-payment', json={}, headers=headers)
        assert conflict.status_code == 409
        headers['Idempotency-Key'] = str(uuid4())
        fresh = await client.post(f'/orders/{identifier}/online-payment', json={}, headers=headers)
        assert fresh.json() == body
    calls = list(online['calls'])
    for _ in range(3):
        async with database() as session:
            reloaded = await service.read(session, identifier, None, token)
            assert reloaded.embed_url == raw_url
    assert online['calls'] == calls and online['posts'] == 1
    async with database() as session:
        audit = await session.scalar(select(ShopOperationAudit).where(ShopOperationAudit.operation == 'online_presentation_selected'))
        request = await session.scalar(select(ShopOnlinePaymentRequest).where(ShopOnlinePaymentRequest.order_id == identifier))
        assert audit.facts == {"schema_version": 2, "order_id": identifier, "request_id": request.id,
            "intent_id": request.intent_id, "reference": request.reference, "presentation": "iframe",
            "validity_seconds": service.SHOP_INVOICE_VALIDITY}
        with pytest.raises(DBAPIError):
            await session.execute(text("UPDATE shop_operation_audits SET facts=facts WHERE id=:id"), {'id':audit.id})
            await session.commit()


async def test_widget_lost_response_concurrent_keys_and_get_only_recovery_are_redirect_only(database, checkout_dependencies, online):
    identifier, _, token = await prepared(database)
    online['unknown'] = True
    key = str(uuid4())
    results = await asyncio.gather(*(start_iframe(database, identifier, token, key) for _ in range(2)))
    assert {s.status for s in results} == {'creation_unknown'}
    assert all(s.embed_url is None and s.redirect_url is None and s.page_url is None for s in results)
    assert online['posts'] == 1
    online['unknown'] = False
    assert (await start_iframe(database, identifier, token)).status == 'creation_unknown'
    async with database() as session:
        order = await session.get(Order, identifier)
        recovered = await service.recover(session, await session.get(AdminUser,1), identifier,
            OnlinePaymentRecovery(expected_revision=order.revision,invoice_id='syntheticOnlineInvoice'),str(uuid4()))
        assert recovered.presentation_mode == 'redirect' and recovered.embed_url is None
        assert recovered.redirect_url == recovered.page_url == 'https://pay.mbnk.biz/syntheticOnlineInvoice'
    assert online['posts'] == 1


async def test_legacy_redirect_hash_mode_never_upgrades_and_paid_hides_all_urls(database, checkout_dependencies, online):
    from app.models.order import OrderIntent
    from app.services.order_documents import digest, operation_key
    identifier, _, token = await prepared(database)
    key = str(uuid4())
    legacy = await start(database, identifier, token, key)
    assert legacy.presentation_mode == 'redirect' and legacy.embed_url is None
    assert legacy.redirect_url == legacy.page_url
    assert 'displayType' not in online['create_body']
    async with database() as session:
        intent = await session.get(OrderIntent, operation_key(key, f'shop-online:{identifier}'))
        assert intent.payload_hash == digest({'order_id':identifier})
    unchanged = await start_iframe(database, identifier, token)
    assert unchanged.presentation_mode == 'redirect' and unchanged.embed_url is None
    assert online['posts'] == 1
    online['status'] = 'success'
    await poll.poll_once(database)
    async with database() as session:
        paid = await service.read(session, identifier, None, token)
        assert paid.paid is True
        assert paid.embed_url is None and paid.redirect_url is None and paid.page_url is None


async def test_conflicting_presentation_audit_hides_urls_and_requires_review(database, checkout_dependencies, online):
    from app.models.shop_sales import ShopOperationAudit
    identifier, _, token = await prepared(database)
    await start_iframe(database, identifier, token)
    async with database() as session:
        audit = await session.scalar(select(ShopOperationAudit).where(ShopOperationAudit.operation=='online_presentation_selected'))
        session.add(ShopOperationAudit(order_id=identifier, operator_id=1, operation=audit.operation,
            request_key=uuid4().hex, facts=audit.facts, created_at=datetime.now(UTC)))
        await session.commit()
    async with database() as session:
        state = await service.read(session, identifier, None, token)
        assert state.status == 'requires_review'
        assert state.embed_url is None and state.redirect_url is None and state.page_url is None
    assert online['posts'] == 1


async def test_legacy_persisted_request_without_presentation_audit_is_redirect_only(database, checkout_dependencies, online):
    from copy import deepcopy
    from app.models.shop_payments import ShopPaymentIntent
    from app.services.order_documents import digest
    identifier, _, token = await prepared(database)
    async with database() as session:
        order = await sales.load_order(session, identifier, lock=True)
        profile = service.gateway().profile
        now = datetime.now(UTC)
        binding = ShopPaymentIntent(id=str(uuid4()),order_id=identifier,mode='prepayment',reference=str(uuid4()),
            amount_minor=10000,profile_id=profile['id'],profile=deepcopy(profile),profile_hash=digest(profile),
            authority='test',transport='mock_http',operator_id=1,created_at=now)
        session.add(binding)
        await session.flush()
        basket, policy = service.basket_for(order)
        session.add(ShopOnlinePaymentRequest(order_id=identifier,intent_id=binding.id,operator_id=1,
            customer_id=None,initiator='guest',reference=binding.reference,amount_minor=10000,
            profile_id=binding.profile_id,profile_hash=binding.profile_hash,profile=deepcopy(profile),
            authority='test',transport='mock_http',basket=basket,basket_hash=digest(basket),policy=policy,created_at=now))
        await session.flush()
        binding.invoice_id='syntheticOnlineInvoice'
        await session.commit()
    state = await start_iframe(database, identifier, token)
    assert state.presentation_mode == 'redirect' and state.embed_url is None
    assert state.redirect_url == state.page_url == 'https://pay.mbnk.biz/syntheticOnlineInvoice'
    assert online['calls'] == [] and online['posts'] == 0


@pytest.mark.parametrize('bank_status', ['success','expired'])
async def test_widget_server_paid_or_review_state_hides_all_payment_urls(database, checkout_dependencies, online, bank_status):
    identifier, _, token = await prepared(database)
    await start_iframe(database, identifier, token)
    online['status'] = bank_status
    assert await poll.poll_once(database) == {'checked':1,'blocked':0}
    async with database() as session:
        state = await service.read(session, identifier, None, token)
    assert state.paid == (bank_status == 'success')
    assert state.status == ('paid_receipt_pending' if bank_status == 'success' else 'requires_review')
    assert state.embed_url is None and state.redirect_url is None and state.page_url is None
    assert online['posts'] == 1


@pytest.mark.parametrize('field', ['page_url','invoice_id','nested_proof_hash','mode'])
async def test_forged_creation_proof_never_exposes_an_iframe(database, checkout_dependencies, online, monkeypatch, field):
    from app.services.order_documents import digest
    original = service.gateway
    def gateway():
        provider = original()
        create = provider.create_invoice
        async def forged(*args, **kwargs):
            proof = await create(*args, **kwargs)
            if field == 'page_url':
                proof['page_url'] = 'https://evil.test/widget'
            elif field == 'invoice_id':
                proof['invoice_id'] = 'other_invoice'
            elif field == 'mode':
                proof['display_type'] = 'redirect'
            else:
                proof['invoice_verification']['proof_hash'] = '0'*64
            proof['proof_hash'] = digest({k:v for k,v in proof.items() if k != 'proof_hash'})
            return proof
        provider.create_invoice = forged
        return provider
    identifier, _, token = await prepared(database)
    monkeypatch.setattr(service,'gateway',gateway)
    state = await start_iframe(database, identifier, token)
    assert state.status == 'creation_unknown'
    assert state.embed_url is None and state.redirect_url is None and state.page_url is None
    assert online['posts'] == 1


async def test_fresh_key_replay_also_binds_requested_mode_without_a_new_invoice(database, checkout_dependencies, online):
    identifier, _, token = await prepared(database)
    await start_iframe(database, identifier, token)
    fresh_key = str(uuid4())
    existing = await start(database, identifier, token, fresh_key)
    assert existing.presentation_mode == 'iframe'
    with pytest.raises(HTTPException) as conflict:
        await start_iframe(database, identifier, token, fresh_key)
    assert conflict.value.status_code == 409
    assert online['posts'] == 1


async def test_candidate_survives_failed_auxiliary_lookup(database, checkout_dependencies, online):
    identifier, _, token = await prepared(database)
    online['status_unavailable'] = True
    state = await start_iframe(database, identifier, token)
    assert state.status == 'creation_unknown' and state.page_url is None
    async with database() as session:
        order = await sales.load_order(session, identifier)
        assert order.shop_payment_intent.invoice_id is None
        fact = await service.attempt_fact(session, identifier, state.attempt_id, 'online_invoice_candidate')
        assert fact.facts == {'request_id': state.attempt_id, 'invoice_id': 'syntheticOnlineInvoice'}
    assert (await start_iframe(database, identifier, token)).status == 'creation_unknown'
    assert online['posts'] == 1


async def test_unbound_resolution_discovers_then_closes_and_quarantines_late_payment(
        database, checkout_dependencies, online, monkeypatch):
    from tests.test_shop_payment_resolutions_integration import open_case, close_unpaid, assertion, cb
    from app.schemas import shop_payment_resolutions as dto
    from app.services import shop_payment_resolutions as resolutions

    monkeypatch.setattr(settings, 'shop_payment_resolutions_enabled', True)
    monkeypatch.setattr(settings, 'shop_payment_resolution_manual_policy', dict(id='test-closure',
        approved=True, environment='test', issuer='TestBank', account='TestAccount',
        document_types=['bank_closure_statement']))
    identifier, product_id, token = await prepared(database)
    online['unknown'] = True
    assert (await start(database, identifier, token)).status == 'creation_unknown'
    case = await open_case(database, identifier, 'invoice_review')
    assert case.known_invoice_ids == [] and case.actions['discover'] and not case.actions['correct_invoice']
    async with database() as session:
        initial_on_hand = (await session.get(Product, product_id)).stock_quantity
    online['statement'] = [
        {"invoiceId": candidate, "reference": online['reference'], "status": "failure"}
        for candidate in ('syntheticOnlineInvoice', 'unavailableCandidate')
    ]
    online['status'] = 'expired'
    # This mock status endpoint defaults finalAmount to the total; expired
    # observations must prove that no funds were captured.
    online['final_amount'] = 0

    async def discover(case):
        now = datetime.now(UTC)
        payload = dto.DiscoverCommand(expected_revision=case.revision, **assertion(),
            start=now-timedelta(seconds=30), end=now)
        return await cb.call(database, resolutions.command, case.id, payload, str(uuid4()), 'discover')

    statement = online.pop('statement')
    empty = await discover(case)
    assert empty.known_invoice_ids == [] and not empty.observations
    online['statement'] = statement
    case = await discover(empty)
    assert case.known_invoice_ids == ['syntheticOnlineInvoice', 'unavailableCandidate']
    assert case.observations[-2]['proof']['status'] == 'expired'
    assert case.observations[-1]['error_code'] == 'monobank_not_found'
    async with database() as session:
        order = await sales.load_order(session, identifier)
        intent = SimpleNamespace(id=order.shop_payment_intent.id, reference=order.shop_payment_intent.reference)
        assert order.shop_payment_intent.invoice_id is None
    case, payload, key = await close_unpaid(database, case, SimpleNamespace(intent=intent), return_command=True)
    assert case.status == 'closed_unpaid'
    assert await cb.call(database, resolutions.command, case.id, payload, key, 'close_unpaid') == case
    online.update(status='success', final_amount=online['amount'])
    case = await discover(case)
    assert case.status == 'financial_exception' and case.exceptions[-1]['reason'] == 'late_success'
    async with database() as session:
        order = await sales.load_order(session, identifier)
        product = await session.get(Product, product_id)
        assert order.status == OrderStatus.cancelled and not order.payments
        assert product.stock_quantity == initial_on_hand and product.reserved_quantity == 0
    assert online['posts'] == 1


async def test_documentary_close_cannot_cross_inflight_invoice_post(database, checkout_dependencies, online, monkeypatch):
    from tests.test_shop_payment_resolutions_integration import open_case, close_unpaid

    monkeypatch.setattr(settings, 'shop_payment_resolutions_enabled', True)
    monkeypatch.setattr(settings, 'shop_payment_resolution_manual_policy', dict(id='test-closure',
        approved=True, environment='test', issuer='TestBank', account='TestAccount',
        document_types=['bank_closure_statement']))
    identifier, product_id, token = await prepared(database)
    async with database() as session:
        initial_reserved = (await session.get(Product, product_id)).reserved_quantity
    began, release = asyncio.Event(), asyncio.Event()
    transport = online['transport']
    original = transport.handle_async_request

    async def pause_post(request):
        if request.method == 'POST':
            began.set()
            await release.wait()
        return await original(request)

    monkeypatch.setattr(transport, 'handle_async_request', pause_post)
    task = asyncio.create_task(start(database, identifier, token))
    try:
        await asyncio.wait_for(began.wait(), timeout=5)
        case = await open_case(database, identifier, 'invoice_review')
        assert not case.actions['close_unpaid']
        async with database() as session:
            order = await sales.load_order(session, identifier)
            intent = SimpleNamespace(id=order.shop_payment_intent.id, reference=order.shop_payment_intent.reference)
        with pytest.raises(HTTPException) as failure:
            await close_unpaid(database, case, SimpleNamespace(intent=intent))
        assert failure.value.detail['code'] == 'resolution_dispatch_in_flight'
        async with database() as session:
            assert (await session.get(Product, product_id)).reserved_quantity == initial_reserved
    finally:
        release.set()
        result = await task
    assert result.status == 'creation_unknown' and not result.page_url and online['posts'] == 1


async def test_late_verified_status_survives_concurrent_documentary_close(
        database, checkout_dependencies, online, monkeypatch):
    from tests.test_shop_payment_resolutions_integration import open_case, close_unpaid, inspect

    monkeypatch.setattr(settings, 'shop_payment_resolutions_enabled', True)
    monkeypatch.setattr(settings, 'shop_payment_resolution_manual_policy', dict(id='test-closure',
        approved=True, environment='test', issuer='TestBank', account='TestAccount',
        document_types=['bank_closure_statement']))
    identifier, _, token = await prepared(database)
    online['unknown'] = True
    assert (await start(database, identifier, token)).status == 'creation_unknown'
    case = await open_case(database, identifier, 'invoice_review')
    async with database() as session:
        order = await sales.load_order(session, identifier)
        intent = SimpleNamespace(id=order.shop_payment_intent.id, reference=order.shop_payment_intent.reference)
    began, release = asyncio.Event(), asyncio.Event()
    transport = online['transport']
    original = transport.handle_async_request
    online['status'] = 'success'

    async def pause_status(request):
        if request.url.path.endswith('/invoice/status'):
            began.set()
            await release.wait()
        return await original(request)

    monkeypatch.setattr(transport, 'handle_async_request', pause_status)
    task = asyncio.create_task(inspect(database, case, 'syntheticOnlineInvoice'))
    try:
        await asyncio.wait_for(began.wait(), timeout=5)
        closed = await close_unpaid(database, case, SimpleNamespace(intent=intent))
        assert closed.status == 'closed_unpaid'
    finally:
        release.set()
        reviewed = await task
    assert reviewed.status == 'financial_exception' and reviewed.exceptions[-1]['reason'] == 'late_success'


async def test_abandoned_worker_requires_audited_recovery_after_dispatch_window(
        database, checkout_dependencies, online, monkeypatch):
    from tests.test_shop_payment_resolutions_integration import open_case, close_unpaid, assertion, cb
    from app.schemas import shop_payment_resolutions as dto
    from app.services import shop_payment_resolutions as resolutions

    monkeypatch.setattr(settings, 'shop_payment_resolutions_enabled', True)
    policy = dict(id='test-closure', approved=True, environment='test', issuer='TestBank', account='TestAccount',
        document_types=['bank_closure_statement'])
    monkeypatch.setattr(settings, 'shop_payment_resolution_manual_policy', policy)
    identifier, _, token = await prepared(database)

    class ProcessExit(BaseException):
        pass

    class EarlierClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.now(tz) - timedelta(minutes=17)

    transport = online['transport']
    original = transport.handle_async_request

    async def process_exit(request):
        if request.method == 'POST':
            online['posts'] += 1
            raise ProcessExit()
        return await original(request)

    with monkeypatch.context() as scenario:
        scenario.setattr(service, 'datetime', EarlierClock)
        scenario.setattr(transport, 'handle_async_request', process_exit)
        with pytest.raises(ProcessExit):
            await start(database, identifier, token)
    case = await open_case(database, identifier, 'invoice_review')
    assert case.actions['close_abandoned_dispatch'] and not case.actions['close_unpaid']
    async with database() as session:
        order = await sales.load_order(session, identifier)
        intent = SimpleNamespace(id=order.shop_payment_intent.id, reference=order.shop_payment_intent.reference)
    with pytest.raises(HTTPException) as failure:
        await close_unpaid(database, case, SimpleNamespace(intent=intent))
    assert failure.value.detail['code'] == 'resolution_dispatch_in_flight'
    evidence = dto.BankClosureEvidence(type='bank_closure_statement', source='Test documentary evidence',
        issuer=policy['issuer'], account=policy['account'], document_id=uuid4().hex, line_id='1',
        order_id=identifier, intent_id=intent.id, reference=intent.reference, known_invoice_ids=[],
        verified_at=datetime.now(UTC), verified=True, no_money=True, no_hold=True, all_reference_invoices_closed=True,
        abandoned_dispatch=dto.AbandonedDispatchEvidence(worker_stopped=True,
            stopped_at=datetime.now(UTC)-timedelta(minutes=16), evidence='Test worker retired and cannot resume'))
    payload = dto.CloseUnpaidCommand(expected_revision=case.revision, **assertion(),
        expected_manual_policy_id=policy['id'], expected_manual_policy_hash=resolutions.digest(policy), evidence=evidence)
    assert (await cb.call(database, resolutions.command, case.id, payload, str(uuid4()), 'close_unpaid')).status == 'closed_unpaid'
    assert online['posts'] == 1


async def test_customer_can_cancel_owned_unsubmitted_payment_once(database, checkout_dependencies, online):
    from tests.test_shop_online_payment_actions_integration import app_for

    identifier, _, token = await prepared(database)
    path = f'/orders/{identifier}/online-payment'
    headers = {'X-Order-Payment-Token': token, 'Idempotency-Key': str(uuid4())}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app_for(database)), base_url='http://test') as client:
        ready = (await client.get(path, headers=headers)).json()
        assert ready['actions']['cancel'] is True
        body = {'expected_revision': ready['revision'], 'expected_attempt_id': ready['attempt_id']}
        unauthorized = await client.post(path + '/cancellation', json=body, headers={'Idempotency-Key': str(uuid4())})
        assert unauthorized.status_code == 404
        cancelled = await client.post(path + '/cancellation', json=body, headers=headers)
        assert cancelled.status_code == 200, cancelled.text
        assert cancelled.json()['order']['status'] == 'cancelled'
        assert cancelled.json()['actions']['cancel'] is False
        assert (await client.post(path + '/cancellation', json=body, headers=headers)).json() == cancelled.json()
    assert online['posts'] == 0


async def test_shop_signed_webhook_prioritizes_canonical_payment(database, checkout_dependencies, online, monkeypatch):
    import base64

    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    from app.api.v1.routes.master_mono import public_router as webhook_router
    from app.services.master_mono_webhook import SHOP_PATH

    key = ec.generate_private_key(ec.SECP256R1())
    encoded = base64.b64encode(key.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo,
    )).decode()
    monkeypatch.setattr(settings, "shop_mono_webhook_public_key", encoded)
    callback = "https://api.example.test" + SHOP_PATH
    monkeypatch.setattr(settings, "shop_mono_webhook_url", callback)
    order_id, _, token = await prepared(database)
    await start(database, order_id, token)
    assert online["create_body"]["webHookUrl"] == callback
    assert await poll.poll_once(database) == {"checked": 1, "blocked": 0}

    app = FastAPI()
    app.include_router(webhook_router, prefix="/api/v1/public")

    async def sessions():
        async with database() as session:
            yield session

    app.dependency_overrides[get_db_session] = sessions
    event = {"invoiceId":"syntheticOnlineInvoice","reference":online["reference"],
             "amount":online["amount"],"ccy":980,"status":"success","modifiedDate":datetime.now(UTC).isoformat()}
    raw = json.dumps(event).encode()
    headers = {"X-Sign":base64.b64encode(key.sign(raw, ec.ECDSA(hashes.SHA256()))).decode()}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.post(SHOP_PATH, content=raw+b" ", headers=headers)).status_code == 401
        assert (await client.post(SHOP_PATH, content=raw, headers=headers)).status_code == 200
        async with database() as session:
            assert not (await service.read(session, order_id, None, token)).paid
        online.update(status="success", checks=[dict(id=str(uuid4()),status="done",type="sale",fiscalizationSource="checkbox")])
        assert await poll.poll_once(database) == {"checked":1,"blocked":0}
        assert (await client.post(SHOP_PATH, content=raw, headers=headers)).status_code == 200
        assert await poll.poll_once(database) == {"checked":0,"blocked":0}
    async with database() as session:
        state = await service.read(session, order_id, None, token)
        assert state.paid and state.receipt_accepted
    assert online["posts"] == 1
