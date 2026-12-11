"""Actual auth/HTTP/PG checks in an explicitly isolated schema; no provider I/O."""
from datetime import UTC,datetime,timedelta
from types import SimpleNamespace
import httpx
import pytest
from fastapi import FastAPI,HTTPException
from sqlalchemy import select,func,text
from app.api.v1.routes import catalog_attributes,products,inventory,pos
from app.core.database import get_db_session
from app.core.security import create_scoped_access_token
from app.models.admin_user import AdminUser
from app.models.booking import Master
from app.models.product import Product
from app.models.shop import ProductImage,ProductImageVariant
from app.models.upload import Upload
from test_inventory_integration import database,anyio_backend

@pytest.fixture
async def catalog(database):
    async with database() as s:
        s.add_all([AdminUser(id=2,email='master@example.test',hashed_password='unused',is_active=True,is_superuser=False,can_record_sales=True,can_accept_qr_payments=True,can_post_inventory=True,can_manage_fiscal_settings=True),AdminUser(id=3,email='manager@example.test',hashed_password='unused',is_active=True,is_superuser=False),AdminUser(id=4,email='inactive@example.test',hashed_password='unused',is_active=False,is_superuser=False)])
        await s.flush();s.add_all([Master(id=1,full_name='Test master',admin_user_id=2),Master(id=2,full_name='Superuser with master link',admin_user_id=1)])
        s.add(Product(name='Synthetic pomade',slug='synthetic-pomade',sku='SYN-1',barcode='0001',price=100,image_url='/media/original.webp',attributes_json={'image_urls':['/media/original.webp']},stock_quantity=4,is_active=True))
        await s.flush();s.add(ProductImageVariant(product_id=1,source_key='legacy:synthetic',source_url='/media/original.webp',source_fingerprint='a'*64,preset='studio_light',recipe_version='test-only',status='succeeded',output_url='/media/processed.webp',is_preferred=True));await s.commit()
    app=FastAPI();app.include_router(products.backoffice_router,prefix='/api/v1/backoffice/products');app.include_router(inventory.backoffice_router,prefix='/api/v1/backoffice/inventory')
    app.include_router(products.public_router, prefix="/api/v1/public/products")
    app.include_router(catalog_attributes.backoffice_router, prefix="/api/v1/backoffice/catalog-attributes")
    app.include_router(pos.router, prefix="/api/v1/backoffice")
    async def db():
        async with database() as s:yield s
    app.dependency_overrides[get_db_session]=db
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://isolated.test') as client:yield client

def auth(uid=2,scope='admin'):
    return {'Authorization':'Bearer '+create_scoped_access_token(str(uid),scope)}

def writes():
    base='/api/v1/backoffice/products'
    return [('POST',base,{'json':{'name':'New synthetic','slug':'new-synthetic','price':12}}),('PUT',base+'/1',{'json':{'name':'Changed','price':1,'image_url':'/changed.webp','is_active':False}}),('DELETE',base+'/1',{}),('POST',base+'/1/images',{'files':{'file':('photo.png',b'synthetic-not-dispatched','image/png')}}),('PUT',base+'/1/images/1/file',{'files':{'file':('photo.png',b'synthetic-not-dispatched','image/png')}}),('PATCH',base+'/1/images/reorder',{'json':{'image_ids':[1]}}),('PATCH',base+'/1/images/1',{'json':{'alt':'changed','is_active':False}}),('DELETE',base+'/1/images/1',{}),('POST','/api/v1/backoffice/inventory/products',{'json':{'name':'Synthetic new','barcode':'0002'},'headers':{'Idempotency-Key':'catalog-test-only'}}),('PUT','/api/v1/backoffice/inventory/products/1/barcode',{'json':{'barcode':'new-code'}}),('PATCH','/api/v1/backoffice/inventory/products/1/settings',{'json':{'barcode':'new-code','allow_backorder':True}})]

async def facts(database):
    async with database() as s:
        return [(await s.execute(text('SELECT md5(row_to_json(p)::text) FROM products p ORDER BY id'))).scalars().all(),*[await s.scalar(select(func.count()).select_from(model)) for model in (ProductImageVariant,ProductImage,Upload)]]

@pytest.mark.anyio
async def test_master_all_catalog_write_paths_are_403_before_side_effects(catalog,database,monkeypatch):
    async def forbidden(*args,**kwargs):raise AssertionError('Mutation service reached by master')
    for service,names in [(products.service,['create_product','update_product','delete_product']),(products.product_image_service,['create_image','replace_file','reorder_images','update_image','delete_image']),(inventory.inventory_service,['create_product_card','bind_barcode','update_product_settings'])]:
        for name in names:monkeypatch.setattr(service,name,forbidden)
    before=await facts(database)
    for method,path,kwargs in writes():
        kw=dict(kwargs);kw['headers']={**auth(),**kw.get('headers',{})}
        r=await catalog.request(method,path,**kw);assert r.status_code==403,(method,path,r.text)
    # Missing product does not bypass role denial or expose its existence.
    assert (await catalog.delete('/api/v1/backoffice/products/999',headers=auth())).status_code==403
    assert await facts(database)==before

@pytest.mark.anyio
@pytest.mark.parametrize('uid',[1,3])
async def test_manager_and_superuser_master_reach_all_existing_write_services(catalog,monkeypatch,uid):
    async def reached(*args,**kwargs):raise HTTPException(418,'Synthetic service reached; no writes')
    for service,names in [(products.service,['create_product','update_product','delete_product']),(products.product_image_service,['create_image','replace_file','reorder_images','update_image','delete_image']),(inventory.inventory_service,['create_product_card','bind_barcode'])]:
        for name in names:monkeypatch.setattr(service,name,reached)
    for method,path,kwargs in writes()[:-1]:
        kw=dict(kwargs);kw['headers']={**auth(uid),**kw.get('headers',{})}
        r=await catalog.request(method,path,**kw);assert r.status_code==418,(method,path,r.text)

@pytest.mark.anyio
async def test_actual_auth_requires_active_admin_and_reads_stay_available(catalog):
    for headers in ({},auth(4),auth(2,'customer')):
        assert (await catalog.put('/api/v1/backoffice/products/1',json={'name':'Changed'},headers=headers)).status_code==401
    for uid in (1,2,3):
        for path in ('/api/v1/backoffice/products/1','/api/v1/backoffice/products','/api/v1/backoffice/inventory/stock','/api/v1/backoffice/inventory/products/barcode/0001'):
            r=await catalog.get(path,headers=auth(uid));assert r.status_code==200,r.text
            body=r.json();body=body['items'][0] if 'items' in body else body
            assert body['image_url']=='/media/original.webp'
            assert body['display_image_url']=='/media/processed.webp'
            assert body['display_image_urls']==['/media/processed.webp']

@pytest.mark.anyio
async def test_manager_crud_preserves_original_photo_and_processed_display(catalog):
    r=await catalog.put('/api/v1/backoffice/products/1',json={'name':'Manager renamed'},headers=auth(3));assert r.status_code==200,r.text
    assert r.json()['image_url']=='/media/original.webp' and r.json()['display_image_url']=='/media/processed.webp'
    r=await catalog.post('/api/v1/backoffice/products',json={'name':'Manager new','slug':'manager-new','price':11},headers=auth(3));assert r.status_code==201,r.text
    pid=r.json()['id'];r=await catalog.delete(f'/api/v1/backoffice/products/{pid}',headers=auth(3));assert r.status_code==204,r.text
    assert (await catalog.get(f'/api/v1/backoffice/products/{pid}',headers=auth(3))).status_code==404


@pytest.mark.anyio
async def test_catalog_attribute_permissions_and_product_assignments(catalog):
    base = "/api/v1/backoffice/catalog-attributes"
    attribute_payload = {"name": "Фініш", "is_filterable": True}
    for headers, expected in (({}, 401), (auth(2, "customer"), 401), (auth(2), 403)):
        assert (await catalog.post(base, json=attribute_payload, headers=headers)).status_code == expected

    manager = auth(3)
    created = await catalog.post(base, json=attribute_payload, headers=manager)
    assert created.status_code == 201, created.text
    attribute = created.json()
    value_route = f"{base}/{attribute['id']}/values"
    assert (await catalog.post(value_route, json={"name": "Матовий"}, headers=auth(2))).status_code == 403
    value_response = await catalog.post(value_route, json={"name": "Матовий"}, headers=manager)
    assert value_response.status_code == 201, value_response.text
    value_id = value_response.json()["id"]

    item = "/api/v1/backoffice/products/1"
    assigned = await catalog.put(item, json={"attribute_value_ids": [value_id]}, headers=manager)
    assert assigned.status_code == 200 and assigned.json()["attribute_value_ids"] == [value_id]
    invalid = await catalog.put(item, json={"attribute_value_ids": [2147483647], "name": "Ignored"}, headers=manager)
    assert invalid.status_code == 400
    assert (await catalog.get(item, headers=manager)).json()["name"] == "Synthetic pomade"
    edited = await catalog.put(item, json={"name": "Renamed"}, headers=manager)
    assert edited.json()["attribute_value_ids"] == [value_id]
    assert (await catalog.put(item, json={"attribute_value_ids": []}, headers=manager)).json()["attribute_value_ids"] == []


@pytest.mark.anyio
async def test_catalog_attribute_creation_persists_initial_value_atomically(catalog):
    base = "/api/v1/backoffice/catalog-attributes"
    manager = auth(3)
    payload = {"name": "Покриття корпусу", "is_filterable": False}

    invalid = await catalog.post(base, json={**payload, "initial_value": {"name": "!!!"}}, headers=manager)
    assert invalid.status_code == 400
    attributes = (await catalog.get(base, headers=manager)).json()
    assert not any(attribute["name"] == payload["name"] for attribute in attributes)

    created = await catalog.post(
        base,
        json={**payload, "initial_value": {"name": "Матове покриття"}},
        headers=manager,
    )
    assert created.status_code == 201, created.text
    attribute = created.json()
    (value,) = attribute["values"]
    assert value["attribute_id"] == attribute["id"]
    assert value["name"] == "Матове покриття"

    assigned = await catalog.put(
        "/api/v1/backoffice/products/1",
        json={"attribute_value_ids": [value["id"]]},
        headers=manager,
    )
    assert assigned.status_code == 200
    assert assigned.json()["attribute_value_ids"] == [value["id"]]


@pytest.mark.anyio
async def test_new_master_link_takes_effect_on_next_request(catalog,database):
    assert (await catalog.put('/api/v1/backoffice/products/1',json={'name':'Before role change'},headers=auth(3))).status_code==200
    async with database() as s:
        s.add(Master(id=3,full_name='Newly linked master',admin_user_id=3));await s.commit()
    # Same JWT, current DB role: no process-local permission cache or token role trust.
    assert (await catalog.put('/api/v1/backoffice/products/1',json={'name':'Forbidden'},headers=auth(3))).status_code==403
    async with database() as s:assert (await s.get(Product,1)).name=='Before role change'

@pytest.mark.anyio
async def test_inventory_write_responses_have_real_processed_projection(catalog,database):
    async with database() as s:
        (await s.get(Product,1)).barcode=None
        await s.commit()
    r=await catalog.put('/api/v1/backoffice/inventory/products/1/barcode',json={'barcode':'NEW-0001'},headers=auth(3));assert r.status_code==200,r.text
    assert r.json()['image_url']=='/media/original.webp' and r.json()['display_image_urls']==['/media/processed.webp']
    r=await catalog.patch('/api/v1/backoffice/inventory/products/1/settings',json={'barcode':'NEW-0001','allow_backorder':False},headers=auth(1));assert r.status_code==200,r.text
    assert r.json()['display_image_url']=='/media/processed.webp'
    r=await catalog.post('/api/v1/backoffice/inventory/products',json={'name':'New inventory card','barcode':'NEW-0002','image_url':'/media/new-original.webp'},headers={**auth(3),'Idempotency-Key':'new-card-with-photo'});assert r.status_code==201,r.text
    assert r.json()['display_image_urls']==['/media/new-original.webp']


@pytest.mark.anyio
async def test_backoffice_sale_prices_depend_on_admin_role(catalog, database):
    from decimal import Decimal

    async with database() as session:
        product = await session.get(Product, 1)
        product.purchase_unit_cost = Decimal("250.00")
        product.shop_price = Decimal("720.00")
        await session.commit()

    for actor, site_price in ((1, "720.00"), (2, None), (3, None)):
        for path in (
            "/api/v1/backoffice/products?search=Synthetic",
            "/api/v1/backoffice/products/1",
            "/api/v1/backoffice/inventory/stock?search=SYN-1",
            "/api/v1/backoffice/inventory/products/barcode/0001",
        ):
            response = await catalog.get(path, headers=auth(actor))
            assert response.status_code == 200, response.text
            product = response.json()
            product = product["items"][0] if "items" in product else product
            assert product["barbershop_price"] == ("499.00" if actor in (1, 2) else None)
            assert product["effective_shop_price"] == site_price
            if "shop_price" in product:
                assert product["shop_price"] == site_price
            if actor == 2 and "price" in product:
                assert product["price"] == "499.00"


@pytest.mark.anyio
async def test_admin_sets_and_clears_barbershop_price_for_both_pos_roles(catalog, database):
    from decimal import Decimal

    from app.models.shop_promotion import ShopPromotion, ShopPromotionDiscountType, ShopPromotionTrigger

    async with database() as session:
        item = await session.get(Product, 1)
        item.purchase_unit_cost = Decimal("250.00")
        item.shop_price = Decimal("720.00")
        session.add(ShopPromotion(
            name="Barbershop override test", code="BARBER10", trigger=ShopPromotionTrigger.promocode,
            discount_type=ShopPromotionDiscountType.percent, discount_value=Decimal("10"),
            products=[item], is_active=True,
        ))
        await session.commit()

    editor = "/api/v1/backoffice/products/1"
    quote = "/api/v1/backoffice/pos/cart/quote"
    response = await catalog.put(editor, json={"barbershop_price_override": "234.50"}, headers=auth(1))
    assert response.status_code == 200, response.text
    assert response.json()["barbershop_price_override"] == "234.50"

    for value in ("999.00", None):
        denied = await catalog.put(editor, json={"barbershop_price_override": value}, headers=auth(3))
        assert denied.status_code == 403, denied.text
    saved = await catalog.get(editor, headers=auth(1))
    assert saved.json()["barbershop_price"] == saved.json()["barbershop_price_override"] == "234.50"
    assert (await catalog.get(editor, headers=auth(2))).json()["barbershop_price_override"] is None

    for uid in (1, 2):
        result = await catalog.post(quote, headers=auth(uid), json={
            "items": [{"product_id": 1, "quantity": 1}], "promo_code": "BARBER10",
        })
        assert result.status_code == 200, result.text
        assert (result.json()["subtotal_minor"], result.json()["amount_minor"]) == (23450, 21105)

    cleared = await catalog.put(editor, json={"barbershop_price_override": None}, headers=auth(1))
    assert cleared.status_code == 200, cleared.text
    reread = await catalog.get(editor, headers=auth(1))
    assert reread.json()["barbershop_price_override"] is None
    assert reread.json()["barbershop_price"] == "499.00"
    assert reread.json()["effective_shop_price"] == "720.00"
    public = await catalog.get("/api/v1/public/products/1")
    assert public.status_code == 200, public.text
    assert public.json()["price"] == "720.00"
    assert "barbershop_price_override" not in public.json()
    for uid, expected in ((1, 72000), (2, 49900)):
        result = await catalog.post(quote, headers=auth(uid), json={"items": [{"product_id": 1, "quantity": 1}]})
        assert result.status_code == 200, result.text
        assert result.json()["amount_minor"] == expected


@pytest.mark.anyio
@pytest.mark.parametrize("stored", ["738678003398", "0738678003398"])
async def test_master_barcode_lookup_accepts_upc_a_and_ean_13(catalog, database, stored):
    async with database() as session:
        product = await session.get(Product, 1)
        product.barcode = stored
        await session.commit()

    endpoint = "/api/v1/backoffice/inventory/products/barcode/"
    for scanned in ("738678003398", "0738678003398"):
        response = await catalog.get(endpoint + scanned, headers=auth(2))
        assert response.status_code == 200, response.text
        assert response.json()["id"] == 1
        assert response.json()["barcode"] == stored

    invalid = await catalog.get(endpoint + "0738678003399", headers=auth(2))
    assert invalid.status_code == 404
