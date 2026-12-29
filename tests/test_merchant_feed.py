from decimal import Decimal
from unittest.mock import AsyncMock, Mock
from xml.etree import ElementTree as ET

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.v1.routes import products
from app.models.brand import Brand
from app.models.product import Product
from app.services.catalog_visibility import CatalogVisibility
from app.services.shop_promotion import ShopPriceResult


def test_merchant_rss(monkeypatch):
    def product(i, **kwargs):
        return Product(
            id=i, is_active=True, name="A & B", slug=f"pomade-{i}", price=Decimal("100"),
            brand=Brand(name="A & B"), description="<p>One &amp; two</p><p>Three\x01</p>",
            attributes_json={"image_urls": ["/media/1.webp?a=b&c=d", "/media/2.webp"]},
            **kwargs,
        )

    items = [
        product(1, stock_quantity=1, barcode="5901234123457", volume_ml=30, variant_group_key="x"*64),
        product(2, stock_quantity=1, reserved_quantity=1, barcode="5901234123458"),
        product(3, stock_quantity=0, allow_backorder=True),
        product(4, stock_quantity=0),
        product(5, stock_quantity=1),
    ]
    items[3].attributes_json = {}
    prices = {p.id: ShopPriceResult(p.price, p.price, Decimal(0), None) for p in items}
    prices[1] = ShopPriceResult(Decimal(100), Decimal("85.50"), Decimal("14.50"), Decimal("14.5"))
    prices[5] = ShopPriceResult(Decimal(0), Decimal(0), Decimal(0), None)
    session = Mock()
    session.scalars = AsyncMock(return_value=Mock(all=lambda: items))
    monkeypatch.setattr(CatalogVisibility, "load", AsyncMock(return_value=CatalogVisibility({}, {})))
    monkeypatch.setattr(products.shop_promotion_service, "price_catalog", AsyncMock(return_value=prices))
    monkeypatch.setattr(products.settings, "public_site_url", "https://example.org/")
    app = FastAPI()
    app.include_router(products.public_router, prefix="/products")
    app.dependency_overrides[products.get_db_session] = lambda: session
    response = TestClient(app).get("/products/google-merchant.xml")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/xml")
    first, second = ET.fromstring(response.content).findall("./channel/item")
    g = "{http://base.google.com/ns/1.0}"
    assert first.findtext(g+"title") == "A & B"
    assert first.findtext(g+"description") == "One & two Three"
    assert first.findtext(g+"link") == "https://example.org/shop/products/pomade-1"
    assert first.findtext(g+"image_link") == "https://example.org/media/1.webp?a=b&c=d"
    assert first.findtext(g+"additional_image_link") == "https://example.org/media/2.webp"
    assert first.findtext(g+"price") == "100.00 UAH"
    assert first.findtext(g+"sale_price") == "85.50 UAH"
    assert first.findtext(g+"gtin") == "5901234123457"
    assert first.findtext(g+"availability") == "in_stock"
    assert len(first.findtext(g+"item_group_id")) == 50
    assert first.findtext(g+"size") == "30 ml"
    assert second.findtext(g+"availability") == "out_of_stock"
    assert second.find(g+"gtin") is None
    assert second.find(g+"sale_price") is None
