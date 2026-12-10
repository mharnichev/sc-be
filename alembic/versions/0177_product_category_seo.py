"""Add editorial SEO fields and content timestamps to products and categories."""

from alembic import op
import sqlalchemy as sa


revision = "0177_product_category_seo"
down_revision = "0176_admin_mfa_security"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Keep the autocommit operation first so its implicit commit cannot split
    # this revision after any schema changes. The drop makes retries safe after
    # an interrupted concurrent index build.
    with op.get_context().autocommit_block():
        op.execute("SET lock_timeout = '3s'")
        op.execute("DROP INDEX CONCURRENTLY IF EXISTS ix_product_reviews_product_created_at_id")
        op.execute(
            "CREATE INDEX CONCURRENTLY ix_product_reviews_product_created_at_id "
            "ON product_reviews (product_id, created_at, id)"
        )
        op.execute("RESET lock_timeout")

    op.execute("SET LOCAL lock_timeout = '3s'")
    for table_name in ("products", "categories"):
        op.add_column(table_name, sa.Column("seo_title", sa.String(length=255), nullable=True))
        op.add_column(table_name, sa.Column("seo_description", sa.String(length=500), nullable=True))
        op.add_column(
            table_name,
            sa.Column(
                "is_indexable",
                sa.Boolean(),
                server_default=sa.text("true"),
                nullable=False,
            ),
        )
        op.add_column(
            table_name,
            sa.Column(
                "content_updated_at",
                sa.DateTime(timezone=True),
                nullable=True,
            ),
        )

    op.execute(
        """
        CREATE FUNCTION touch_product_content_updated_at() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP = 'INSERT' THEN
                NEW.content_updated_at := COALESCE(NEW.content_updated_at, now());
                RETURN NEW;
            END IF;

            IF ROW(
                NEW.name, NEW.name_en, NEW.old_name, NEW.model_name,
                NEW.product_type, NEW.product_type_en, NEW.package_size, NEW.slug,
                NEW.description, NEW.description_en, NEW.ingredients, NEW.ingredients_en,
                NEW.usage, NEW.usage_en, NEW.short_description, NEW.short_description_en,
                NEW.seo_title, NEW.seo_description, NEW.is_indexable,
                NEW.price, NEW.shop_price, NEW.recommended_retail_price, NEW.sku,
                NEW.is_top, NEW.top_score,
                NEW.is_active, NEW.image_url, NEW.external_url, NEW.availability_status,
                NEW.attributes_json::jsonb, NEW.variant_group_key, NEW.volume_ml,
                NEW.brand_id, NEW.category_id, NEW.allow_backorder
            ) IS DISTINCT FROM ROW(
                OLD.name, OLD.name_en, OLD.old_name, OLD.model_name,
                OLD.product_type, OLD.product_type_en, OLD.package_size, OLD.slug,
                OLD.description, OLD.description_en, OLD.ingredients, OLD.ingredients_en,
                OLD.usage, OLD.usage_en, OLD.short_description, OLD.short_description_en,
                OLD.seo_title, OLD.seo_description, OLD.is_indexable,
                OLD.price, OLD.shop_price, OLD.recommended_retail_price, OLD.sku,
                OLD.is_top, OLD.top_score,
                OLD.is_active, OLD.image_url, OLD.external_url, OLD.availability_status,
                OLD.attributes_json::jsonb, OLD.variant_group_key, OLD.volume_ml,
                OLD.brand_id, OLD.category_id, OLD.allow_backorder
            ) THEN
                NEW.content_updated_at := clock_timestamp();
            END IF;
            RETURN NEW;
        END;
        $$
        """
    )
    op.execute(
        """
        CREATE FUNCTION touch_category_content_updated_at() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP = 'INSERT' THEN
                NEW.content_updated_at := COALESCE(NEW.content_updated_at, now());
                RETURN NEW;
            END IF;

            IF ROW(
                NEW.name, NEW.name_en, NEW.slug, NEW.description, NEW.description_en,
                NEW.seo_title, NEW.seo_description, NEW.is_indexable,
                NEW.is_active, NEW.parent_id
            ) IS DISTINCT FROM ROW(
                OLD.name, OLD.name_en, OLD.slug, OLD.description, OLD.description_en,
                OLD.seo_title, OLD.seo_description, OLD.is_indexable,
                OLD.is_active, OLD.parent_id
            ) THEN
                NEW.content_updated_at := clock_timestamp();
            END IF;
            RETURN NEW;
        END;
        $$
        """
    )
    op.execute(
        """
        CREATE TRIGGER products_touch_content_updated_at
        BEFORE INSERT OR UPDATE OF
            name, name_en, old_name, model_name, product_type, product_type_en,
            package_size, slug, description, description_en, ingredients, ingredients_en,
            usage, usage_en, short_description, short_description_en, seo_title,
            seo_description, is_indexable, price, shop_price, recommended_retail_price,
            sku, is_active, image_url, external_url, availability_status, attributes_json,
            is_top, top_score,
            variant_group_key, volume_ml, brand_id, category_id, allow_backorder
        ON products
        FOR EACH ROW EXECUTE FUNCTION touch_product_content_updated_at()
        """
    )
    op.execute(
        """
        CREATE TRIGGER categories_touch_content_updated_at
        BEFORE INSERT OR UPDATE OF
            name, name_en, slug, description, description_en, seo_title,
            seo_description, is_indexable, is_active, parent_id
        ON categories
        FOR EACH ROW EXECUTE FUNCTION touch_category_content_updated_at()
        """
    )

def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute("SET lock_timeout = '3s'")
        op.execute("DROP INDEX CONCURRENTLY IF EXISTS ix_product_reviews_product_created_at_id")
        op.execute("RESET lock_timeout")
    op.execute("SET LOCAL lock_timeout = '3s'")
    op.execute("DROP TRIGGER categories_touch_content_updated_at ON categories")
    op.execute("DROP TRIGGER products_touch_content_updated_at ON products")
    op.execute("DROP FUNCTION touch_category_content_updated_at()")
    op.execute("DROP FUNCTION touch_product_content_updated_at()")
    for table_name in ("categories", "products"):
        op.drop_column(table_name, "content_updated_at")
        op.drop_column(table_name, "is_indexable")
        op.drop_column(table_name, "seo_description")
        op.drop_column(table_name, "seo_title")
