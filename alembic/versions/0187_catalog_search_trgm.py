"""Add trigram candidates for public product search.

Revision ID: 0187_catalog_search_trgm
Revises: 0186_local_editorial
Create Date: 2026-12-11
"""

import re

from alembic import op
import sqlalchemy as sa


revision = "0187_catalog_search_trgm"
down_revision = "0186_local_editorial"
branch_labels = None
depends_on = None


INDEX_NAME = "ix_products_active_search_trgm"
SEARCH_FIELDS = (
    "name",
    "name_en",
    "old_name",
    "model_name",
    "product_type",
    "product_type_en",
    "description",
    "description_en",
    "short_description",
    "short_description_en",
    "sku",
)
INDEX_STATE_SQL = sa.text(
    """
    SELECT index_state.indisvalid,
           index_state.indisready,
           index_state.indnatts,
           index_state.indnkeyatts,
           table_class.relname AS table_name,
           index_class.relnamespace = table_class.relnamespace AS same_schema,
           index_class.relowner = table_class.relowner AS same_owner,
           access_method.amname AS access_method,
           operator_class.opcname AS operator_class,
           pg_get_expr(index_state.indexprs, index_state.indrelid) AS index_expression,
           pg_get_expr(index_state.indpred, index_state.indrelid) AS index_predicate
    FROM pg_class AS index_class
    JOIN pg_index AS index_state ON index_state.indexrelid = index_class.oid
    JOIN pg_class AS table_class ON table_class.oid = index_state.indrelid
    JOIN pg_am AS access_method ON access_method.oid = index_class.relam
    JOIN pg_opclass AS operator_class ON operator_class.oid = index_state.indclass[0]
    WHERE index_class.relname = :index_name
      AND pg_table_is_visible(index_class.oid)
    """
)


def _normalized_sql(expression: str) -> str:
    without_type_casts = re.sub(r"::(?:character varying|varchar|text)", "", expression.lower())
    parts = without_type_casts.split("'")
    parts[::2] = [re.sub(r"[\s()]+", "", part) for part in parts[::2]]
    return "'".join(parts)


def _expected_index_definition(state) -> bool:
    index_expression = state["index_expression"]
    index_predicate = state["index_predicate"]
    if not isinstance(index_expression, str) or not isinstance(index_predicate, str):
        return False
    expression_parts = []
    for field in SEARCH_FIELDS:
        if expression_parts:
            expression_parts.append("' '")
        expression_parts.append(f"coalesce({field},'')")
    expected_expression = "||".join(expression_parts)
    return (
        state["table_name"] == "products"
        and state["same_schema"]
        and state["same_owner"]
        and state["access_method"] == "gin"
        and state["operator_class"] == "gin_trgm_ops"
        and state["indnatts"] == 1
        and state["indnkeyatts"] == 1
        and _normalized_sql(index_expression) == _normalized_sql(expected_expression)
        and _normalized_sql(index_predicate) == "is_activeistrue"
    )


def _remove_previous_index() -> bool:
    state = op.get_bind().execute(INDEX_STATE_SQL, {"index_name": INDEX_NAME}).mappings().one_or_none()
    if state is None:
        return False
    if not _expected_index_definition(state):
        raise RuntimeError(f"Existing index {INDEX_NAME} has an unexpected definition")
    if state["indisvalid"] and state["indisready"]:
        return True
    op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {INDEX_NAME}")
    return False


def _create_search_index() -> None:
    with op.get_context().autocommit_block():
        op.execute("SET lock_timeout = '3s'")
        try:
            if not _remove_previous_index():
                op.execute(
                    f"""
                    CREATE INDEX CONCURRENTLY {INDEX_NAME}
                    ON products USING gin (
                        (
                            COALESCE(name, '') || ' ' ||
                            COALESCE(name_en, '') || ' ' ||
                            COALESCE(old_name, '') || ' ' ||
                            COALESCE(model_name, '') || ' ' ||
                            COALESCE(product_type, '') || ' ' ||
                            COALESCE(product_type_en, '') || ' ' ||
                            COALESCE(description, '') || ' ' ||
                            COALESCE(description_en, '') || ' ' ||
                            COALESCE(short_description, '') || ' ' ||
                            COALESCE(short_description_en, '') || ' ' ||
                            COALESCE(sku, '')
                        ) gin_trgm_ops
                    )
                    WHERE is_active IS TRUE
                    """
                )
        finally:
            op.execute("RESET lock_timeout")


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '3s'")
    op.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm")
    _create_search_index()


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute("SET lock_timeout = '3s'")
        try:
            op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {INDEX_NAME}")
        finally:
            op.execute("RESET lock_timeout")
