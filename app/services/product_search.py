from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Any

from sqlalchemy import and_, func, literal_column, or_
from sqlalchemy.sql.elements import ColumnElement

from app.models.product import Product


ProductSearchField = ColumnElement[Any]

_PRODUCT_SEARCH_FIELDS: tuple[ProductSearchField, ...] = (
    Product.name,
    Product.name_en,
    Product.old_name,
    Product.model_name,
    Product.product_type,
    Product.product_type_en,
    Product.description,
    Product.description_en,
    Product.short_description,
    Product.short_description_en,
    Product.sku,
)
_LISTING_SEARCH_FIELDS: tuple[ProductSearchField, ...] = (
    Product.name,
    Product.old_name,
    Product.model_name,
    Product.product_type,
    Product.description,
    Product.short_description,
    Product.sku,
)
_USEFUL_TRIGRAM_PATTERN = re.compile(r"[^\W_]{3}")


def _combined_search_text() -> ColumnElement[str]:
    empty_text = literal_column("''")
    separator = literal_column("' '")
    expression = func.coalesce(_PRODUCT_SEARCH_FIELDS[0], empty_text)
    for field in _PRODUCT_SEARCH_FIELDS[1:]:
        expression = expression.concat(separator).concat(func.coalesce(field, empty_text))
    return expression


_PRODUCT_SEARCH_TEXT = _combined_search_text()


def _has_useful_trigram(term: str) -> bool:
    """Avoid low-yield patterns and LIKE escapes that can anchor to field ends."""
    return "\\" not in term and _USEFUL_TRIGRAM_PATTERN.search(term) is not None


def _product_search_clause(term: str, fields: Sequence[ProductSearchField]) -> ColumnElement[bool]:
    pattern = f"%{term}%"
    legacy_match = or_(*(field.ilike(pattern) for field in fields))
    if not _has_useful_trigram(term):
        return legacy_match
    # This wider expression supplies GIN candidates; the route-specific OR keeps
    # exact legacy behavior, including matches that cannot cross field boundaries.
    return and_(_PRODUCT_SEARCH_TEXT.ilike(pattern), legacy_match)


def product_search_clause(term: str) -> ColumnElement[bool]:
    return _product_search_clause(term, _PRODUCT_SEARCH_FIELDS)


def product_listing_search_clause(term: str) -> ColumnElement[bool]:
    return _product_search_clause(term, _LISTING_SEARCH_FIELDS)
