"""Add trigram candidates for public product search.

Revision ID: 0187_catalog_search_trgm
Revises: 0186_local_editorial
Create Date: 2026-12-11
"""

from alembic import op


revision = "0187_catalog_search_trgm"
down_revision = "0186_local_editorial"
branch_labels = None
depends_on = None


INDEX_NAME = "ix_products_active_search_trgm"


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '3s'")
    op.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm")
    op.execute(
        f"""
        CREATE INDEX {INDEX_NAME}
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


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '3s'")
    op.drop_index(INDEX_NAME, table_name="products")
