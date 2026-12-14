"""Invalidate public catalog pages only on commits affecting their inputs."""

from alembic import op

revision = "0191_catalog_cache_revision"
down_revision = "0190_category_redirect_forms"
branch_labels = None
depends_on = None

_TABLES = (
    "brands", "categories", "products", "product_images", "product_image_variants", "product_reviews",
    "catalog_attributes", "catalog_attribute_values", "product_catalog_attribute_values",
    "shop_promotions", "shop_promotion_products", "shop_promotion_categories", "shop_promotion_brands",
)


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '3s'")
    # Bound the version vector without serializing every inventory transaction on
    # one row. All statements in a transaction share a slot and a full 64-bit xid.
    op.execute("""
        CREATE TABLE catalog_cache_revision (
            slot smallint PRIMARY KEY CHECK (slot BETWEEN 0 AND 63),
            revision bigint NOT NULL
        )
    """)
    op.execute("""
        CREATE FUNCTION touch_catalog_cache_revision() RETURNS trigger
        LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
        DECLARE
            xid_value bigint := pg_current_xact_id()::text::bigint;
        BEGIN
            INSERT INTO catalog_cache_revision (slot, revision)
            VALUES (mod(xid_value, 64), xid_value)
            ON CONFLICT (slot) DO UPDATE SET revision = EXCLUDED.revision
            WHERE catalog_cache_revision.revision <> EXCLUDED.revision;
            RETURN NULL;
        END
        $$
    """)
    for table in _TABLES:
        op.execute(f"""
            CREATE TRIGGER touch_catalog_cache_revision
            AFTER INSERT OR UPDATE OR DELETE OR TRUNCATE ON {table}
            FOR EACH STATEMENT EXECUTE FUNCTION touch_catalog_cache_revision()
        """)


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '3s'")
    for table in reversed(_TABLES):
        op.execute(f"DROP TRIGGER touch_catalog_cache_revision ON {table}")
    op.execute("DROP FUNCTION touch_catalog_cache_revision()")
    op.drop_table("catalog_cache_revision")
