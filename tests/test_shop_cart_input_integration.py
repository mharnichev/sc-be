"""The additive cart limit also holds for concurrent direct API requests."""
import asyncio
import secrets
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import func, select

from app.api.v1.routes import customers
from app.core.config import settings
from app.core.database import get_db_session
from app.dependencies.auth import get_current_customer
from app.models.account_session import AccountSession
from app.models.customer import Customer
from app.models.product import Product
from app.models.shop import CustomerCartItem
from app.services.account_sessions import CUSTOMER_BROWSER, CUSTOMER_COOKIE
from app.utils.customer_sessions import issue_customer_token, session_version, token_hash
from tests.test_inventory_integration import database, anyio_backend  # noqa: F401


@pytest.mark.anyio
async def test_concurrent_additions_cannot_exceed_999(database, monkeypatch):
    monkeypatch.setattr(settings, 'app_env', 'test')
    monkeypatch.setattr(settings, 'shared_ingress_limits_enabled', False)
    async with database() as session:
        customer = Customer(name='Synthetic Buyer', phone='+380671234567')
        product = Product(name='Synthetic product', slug='input-test-product', price=Decimal('100.00'),
                          stock_quantity=1500, reserved_quantity=0, allow_backorder=False)
        session.add_all([customer, product])
        await session.commit()
        customer_id, product_id = customer.id, product.id
    app = FastAPI()
    app.include_router(customers.public_router, prefix='/customers')
    async def sessions():
        async with database() as session:
            yield session
    app.dependency_overrides[get_db_session] = sessions
    app.dependency_overrides[get_current_customer] = lambda: SimpleNamespace(id=customer_id)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url='http://local.test') as client:
        responses = await asyncio.wait_for(asyncio.gather(*(
            client.post('/customers/cart', json={'product_id': product_id, 'quantity': 600}) for _ in range(2)
        )), timeout=10)
        assert sorted(response.status_code for response in responses) == [201, 422], [r.text for r in responses]
        for invalid in [True, 1000, 1.5, '2']:
            response = await client.post('/customers/cart', json={'product_id': product_id, 'quantity': invalid})
            assert response.status_code == 422
    async with database() as session:
        quantities = (await session.execute(select(CustomerCartItem.quantity).where(
            CustomerCartItem.customer_id == customer_id, CustomerCartItem.product_id == product_id,
        ))).scalars().all()
        assert quantities == [600]


@pytest.mark.anyio
async def test_cart_merge_uses_max_and_retries_without_adding(database, monkeypatch):
    monkeypatch.setattr(settings, 'app_env', 'test')
    monkeypatch.setattr(settings, 'shared_ingress_limits_enabled', False)
    async with database() as session:
        customer = Customer(name='Synthetic Buyer', phone='+380671234568')
        other_customer = Customer(name='Other Buyer', phone='+380671234569')
        existing_product = Product(name='Existing product', slug='merge-existing-product', price=Decimal('100.00'),
                                   stock_quantity=20, reserved_quantity=0, allow_backorder=False)
        guest_product = Product(name='Guest product', slug='merge-guest-product', price=Decimal('100.00'),
                                stock_quantity=20, reserved_quantity=0, allow_backorder=False)
        new_product = Product(name='New product', slug='merge-new-product', price=Decimal('100.00'),
                               stock_quantity=20, reserved_quantity=0, allow_backorder=False)
        hidden_product = Product(name='Hidden product', slug='merge-hidden-product', price=Decimal('100.00'),
                                 stock_quantity=20, reserved_quantity=0, allow_backorder=False, is_active=False)
        other_product = Product(name='Other customer product', slug='merge-other-product', price=Decimal('100.00'),
                                stock_quantity=20, reserved_quantity=0, allow_backorder=False)
        session.add_all([customer, other_customer, existing_product, guest_product, new_product, hidden_product,
                         other_product])
        await session.flush()
        session.add_all([
            CustomerCartItem(customer_id=customer.id, product_id=existing_product.id, quantity=5),
            CustomerCartItem(customer_id=customer.id, product_id=guest_product.id, quantity=1),
            CustomerCartItem(customer_id=other_customer.id, product_id=other_product.id, quantity=7),
        ])
        await session.commit()
        customer_id = customer.id
        other_customer_id = other_customer.id
        existing_product_id = existing_product.id
        guest_product_id = guest_product.id
        new_product_id = new_product.id
        hidden_product_id = hidden_product.id
        other_product_id = other_product.id
        missing_product_id = (await session.scalar(select(func.max(Product.id))) or 0) + 1

    app = FastAPI()
    app.include_router(customers.public_router, prefix='/customers')
    async def sessions():
        async with database() as session:
            yield session
    app.dependency_overrides[get_db_session] = sessions
    invalid_body = {'customer_id': other_customer_id, 'items': [
        {'product_id': existing_product_id, 'quantity': 2},
        {'product_id': guest_product_id, 'quantity': 3},
        {'product_id': new_product_id, 'quantity': 2},
        {'product_id': hidden_product_id, 'quantity': 4},
        {'product_id': missing_product_id, 'quantity': 4},
    ]}
    body = {'customer_id': other_customer_id, 'items': [
        {'product_id': existing_product_id, 'quantity': 2},
        {'product_id': guest_product_id, 'quantity': 3},
        {'product_id': new_product_id, 'quantity': 2},
    ]}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url='http://local.test') as client:
        guest_response = await client.post('/customers/cart/merge', json=body)
        assert guest_response.status_code == 401
        app.dependency_overrides[get_current_customer] = lambda: SimpleNamespace(id=customer_id)
        rejected = await client.post('/customers/cart/merge', json=invalid_body)
        assert rejected.status_code == 409
        assert rejected.json()['detail'] == 'One or more cart items are unavailable; no cart changes were made'
        async with database() as session:
            before_retry = dict((await session.execute(select(
                CustomerCartItem.product_id, CustomerCartItem.quantity
            ).where(CustomerCartItem.customer_id == customer_id))).all())
            assert before_retry == {existing_product_id: 5, guest_product_id: 1}
            assert await session.scalar(select(CustomerCartItem.quantity).where(
                CustomerCartItem.customer_id == other_customer_id,
                CustomerCartItem.product_id == other_product_id,
            )) == 7
        responses = await asyncio.wait_for(asyncio.gather(*(
            client.post('/customers/cart/merge', json=body) for _ in range(2)
        )), timeout=10)
        assert [response.status_code for response in responses] == [204, 204]

    async with database() as session:
        quantities = dict((await session.execute(select(
            CustomerCartItem.product_id, CustomerCartItem.quantity
        ).where(CustomerCartItem.customer_id == customer_id))).all())
        assert quantities == {existing_product_id: 5, guest_product_id: 3, new_product_id: 2}
        assert await session.scalar(select(CustomerCartItem.quantity).where(
            CustomerCartItem.customer_id == other_customer_id,
            CustomerCartItem.product_id == other_product_id,
        )) == 7


@pytest.mark.anyio
async def test_cart_merge_cookie_binding_and_guest_bearer_paths(database, monkeypatch):
    monkeypatch.setattr(settings, 'app_env', 'test')
    monkeypatch.setattr(settings, 'shared_ingress_limits_enabled', False)
    monkeypatch.setattr(settings, 'cors_origins', ['https://local.test'])
    async with database() as session:
        cookie_customer = Customer(name='Cookie Buyer', phone='+380671234580')
        bearer_customer = Customer(name='Bearer Buyer', phone='+380671234581')
        product = Product(name='Binding product', slug='binding-cart-product', price=Decimal('100.00'),
                          stock_quantity=20, reserved_quantity=0, allow_backorder=False)
        session.add_all([cookie_customer, bearer_customer, product])
        await session.flush()
        cookie_value = secrets.token_urlsafe(32)
        cookie_expiry = datetime.now(UTC) + timedelta(days=1)
        session.add(AccountSession(
            token_hash=token_hash(cookie_value), kind=CUSTOMER_BROWSER,
            expires_at=cookie_expiry,
            absolute_expires_at=cookie_expiry,
            customer_id=cookie_customer.id,
            principal_version=session_version(cookie_customer),
        ))
        cookie_customer_id, bearer_customer_id, product_id = cookie_customer.id, bearer_customer.id, product.id
        bearer_token = issue_customer_token(bearer_customer)
        await session.commit()

    app = FastAPI()
    app.include_router(customers.public_router, prefix='/customers')

    async def sessions():
        async with database() as session:
            yield session

    app.dependency_overrides[get_db_session] = sessions
    body = {'items': [{'product_id': product_id, 'quantity': 4}]}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app), base_url='https://local.test',
    ) as client:
        guest = await client.post('/customers/cart/merge', json=body)
        assert guest.status_code == 401

        client.cookies.set(CUSTOMER_COOKIE, cookie_value, domain='local.test', path='/')
        bound_headers = {
            'Origin': 'https://local.test',
            'X-Expected-Principal': f'customer:{cookie_customer_id}',
        }
        merged = await client.post('/customers/cart/merge', json=body, headers=bound_headers)
        assert merged.status_code == 204

        missing_binding = await client.post(
            '/customers/cart/merge', json={'items': [{'product_id': product_id, 'quantity': 9}]},
            headers={'Origin': 'https://local.test'},
        )
        assert missing_binding.status_code == 409
        assert missing_binding.json()['detail'] == 'principal_context_changed'
        assert 'set-cookie' not in missing_binding.headers

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app), base_url='https://local.test',
    ) as bearer_client:
        bearer_merge = await bearer_client.post(
            '/customers/cart/merge', json=body,
            headers={
                'Authorization': f'Bearer {bearer_token}',
                'X-Expected-Principal': 'customer:999999',
            },
        )
        assert bearer_merge.status_code == 204

    async with database() as session:
        rows = dict((await session.execute(select(
            CustomerCartItem.customer_id, CustomerCartItem.quantity,
        ).where(CustomerCartItem.product_id == product_id))).all())
        assert rows == {cookie_customer_id: 4, bearer_customer_id: 4}
