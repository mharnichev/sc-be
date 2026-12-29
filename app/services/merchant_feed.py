"""Google Merchant RSS for the Ukrainian storefront."""
from hashlib import sha256
from html import unescape
import re
from typing import Literal
from urllib.parse import quote, urljoin, urlsplit
from xml.etree import ElementTree as ET

import nh3

from app.models.product import Product
from app.services.catalog_assembly import _category_path, product_image_urls
from app.services.catalog_visibility import CatalogVisibility
from app.services.shop_promotion import ShopPriceResult


def public_gtin(barcode: str | None) -> str | None:
    if not barcode or len(barcode) not in (8, 12, 13, 14) or not barcode.isascii() or not barcode.isdecimal():
        return None
    checksum = sum(int(digit) * (3 if index % 2 == 0 else 1) for index, digit in enumerate(reversed(barcode[:-1])))
    return barcode if (-checksum) % 10 == int(barcode[-1]) else None


def offer_availability(product: Product, purchasable: bool) -> Literal["InStock", "OutOfStock", "BackOrder"]:
    if not purchasable:
        return "OutOfStock"
    return "InStock" if product.available_quantity > 0 else "BackOrder"


def _text(value: str) -> str:
    return " ".join(re.sub(r"[\x00-\x1f\ud800-\udfff\ufffe\uffff]", " ", value).split())


def _description(value: str) -> str:
    spaced = re.sub(r"(?i)<(?:br\s*/?|/(?:p|li|div|h[1-6]))>", " ", value)
    return _text(unescape(nh3.clean(spaced, tags=set())))[:5000]


def _images(product: Product, origin: str) -> list[str]:
    images = []
    for source in product_image_urls(product):
        try:
            url = urljoin(origin, source.strip())
            parts = urlsplit(url)
            if parts.scheme in ("https", "http") and parts.hostname and not parts.username and parts.path:
                images.append(url.replace(" ", "%20"))
        except ValueError:
            continue
    return list(dict.fromkeys(images))[:11]


def merchant_xml(
    products: list[Product], prices: dict[int, ShopPriceResult], visibility: CatalogVisibility, origin: str,
) -> bytes:
    shop = origin.rstrip("/") + "/shop/"
    root = ET.Element("rss", {"version": "2.0", "xmlns:g": "http://base.google.com/ns/1.0"})
    channel = ET.SubElement(root, "channel")
    ET.SubElement(channel, "title").text = "Soul Cuts"
    ET.SubElement(channel, "link").text = shop
    ET.SubElement(channel, "description").text = "Каталог товарів Soul Cuts"
    for p in products:
        price = prices[p.id]
        availability = offer_availability(p, visibility.is_available_for_purchase(p))
        # Google requires a shipping date for backorders. The catalog has no date.
        if availability == "BackOrder" or price.price <= 0:
            continue
        images = _images(p, origin)
        title = _text(p.model_name or p.name)[:150]
        description = _description(p.description or "") or _description(p.short_description or "")
        if not images or not title or not description or not p.slug:
            continue
        fields = {
            "id": str(p.id),
            "title": title,
            "description": description,
            "link": shop + "products/" + quote(p.slug, safe=""),
            "image_link": images[0],
            "availability": "in_stock" if availability == "InStock" else "out_of_stock",
            "condition": "new",
            "price": f"{price.price:.2f} UAH",
            "brand": p.brand.name[:70] if p.brand else None,
            "gtin": public_gtin(p.barcode),
            "product_type": " > ".join(c.name for c in _category_path(p.category_id, visibility.categories_by_id))[:750],
        }
        if price.base_price > price.price:
            fields["price"] = f"{price.base_price:.2f} UAH"
            fields["sale_price"] = f"{price.price:.2f} UAH"
        if p.variant_group_key and p.volume_ml:
            # Match merchantGroupId in the storefront's ProductGroup JSON-LD.
            key = p.variant_group_key
            fields["item_group_id"] = key if len(key) <= 50 else "g-" + sha256(key.encode()).hexdigest()[:48]
            fields["size"] = f"{p.volume_ml} ml"
        item = ET.SubElement(channel, "item")
        for field, value in fields.items():
            if value:
                ET.SubElement(item, "g:" + field).text = _text(value)
        for image in images[1:]:
            ET.SubElement(item, "g:additional_image_link").text = _text(image)
    return ET.tostring(root, encoding="utf-8", xml_declaration=True)
