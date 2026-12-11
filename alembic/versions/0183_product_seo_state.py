"""Record public stock transitions and identifiers without locking sitemap rows during checkout."""

import sqlalchemy as sa
from alembic import op


revision = "0183_product_seo_state"
down_revision = "0182_master_public_lastmod"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '3s'")
    op.add_column("products", sa.Column("public_state_updated_at", sa.DateTime(timezone=True), nullable=True))
    op.execute("""
        CREATE FUNCTION touch_product_public_state() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            NEW.public_state_updated_at := clock_timestamp();
            RETURN NEW;
        END;
        $$
    """)
    op.execute("""
        CREATE TRIGGER products_touch_public_state
        BEFORE UPDATE OF stock_quantity, reserved_quantity, barcode ON products
        FOR EACH ROW WHEN (
            (OLD.stock_quantity > OLD.reserved_quantity) IS DISTINCT FROM
            (NEW.stock_quantity > NEW.reserved_quantity)
            OR OLD.barcode IS DISTINCT FROM NEW.barcode
        ) EXECUTE FUNCTION touch_product_public_state()
    """)
    op.execute("""
        CREATE INDEX ix_products_sitemap_public_state
        ON products (((id - 1) / 10000 + 1), public_state_updated_at DESC) INCLUDE (id)
        WHERE public_state_updated_at IS NOT NULL AND is_active AND is_indexable
    """)


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '3s'")
    op.execute("DROP TRIGGER products_touch_public_state ON products")
    op.execute("DROP FUNCTION touch_product_public_state()")
    op.drop_index("ix_products_sitemap_public_state", table_name="products")
    op.drop_column("products", "public_state_updated_at")
