"""Materialize bounded sitemap entries and update them with catalog writes."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision = "0178_catalog_sitemap_read_model"
down_revision = "0177_product_category_seo"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # These source-side indexes may be large on an established catalog. Build
    # them concurrently before the transactional schema change; a retry first
    # removes an interrupted/invalid concurrent index.
    with op.get_context().autocommit_block():
        op.execute("SET lock_timeout = '3s'")
        for index_name in (
            "ix_products_category_id", "ix_products_brand_id", "ix_categories_parent_id",
        ):
            op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {index_name}")
        op.execute("CREATE INDEX CONCURRENTLY ix_products_category_id ON products (category_id)")
        op.execute("CREATE INDEX CONCURRENTLY ix_products_brand_id ON products (brand_id)")
        op.execute("CREATE INDEX CONCURRENTLY ix_categories_parent_id ON categories (parent_id)")
        op.execute("RESET lock_timeout")

    op.execute("SET LOCAL lock_timeout = '3s'")
    op.create_table(
        "seo_sitemap_entries",
        sa.Column("entity_type", sa.String(length=16), nullable=False),
        sa.Column("entity_id", sa.Integer(), nullable=False),
        sa.Column("bucket", sa.Integer(), nullable=False),
        sa.Column("url_path", sa.Text(), nullable=False),
        sa.Column("lastmod", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "image_urls",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column("is_eligible", sa.Boolean(), server_default=sa.true(), nullable=False),
        sa.CheckConstraint("entity_type IN ('product', 'category')", name="seo_sitemap_entity_type"),
        sa.CheckConstraint("entity_id > 0", name="seo_sitemap_entity_id_positive"),
        sa.CheckConstraint("bucket > 0", name="seo_sitemap_bucket_positive"),
        sa.PrimaryKeyConstraint("entity_type", "entity_id", name="pk_seo_sitemap_entries"),
    )
    op.create_index(
        "ix_seo_sitemap_entries_bucket",
        "seo_sitemap_entries",
        ["entity_type", "bucket", "entity_id"],
        postgresql_where=sa.text("is_eligible"),
    )
    op.create_table(
        "seo_sitemap_shards",
        sa.Column("entity_type", sa.String(length=16), nullable=False),
        sa.Column("bucket", sa.Integer(), nullable=False),
        sa.Column("entry_count", sa.Integer(), nullable=False),
        sa.Column("generation", sa.BigInteger(), server_default=sa.text("1"), nullable=False),
        sa.CheckConstraint("entity_type IN ('product', 'category')", name="seo_sitemap_shard_entity_type"),
        sa.CheckConstraint("bucket > 0", name="seo_sitemap_shard_bucket_positive"),
        sa.CheckConstraint("entry_count >= 0", name="seo_sitemap_shard_count_nonnegative"),
        sa.PrimaryKeyConstraint("entity_type", "bucket", name="pk_seo_sitemap_shards"),
    )

    op.execute(
        """
        CREATE FUNCTION seo_sitemap_bump_bucket(
            p_entity_type varchar, p_bucket integer, p_delta integer
        ) RETURNS void
        LANGUAGE plpgsql AS $$
        BEGIN
            INSERT INTO seo_sitemap_shards(entity_type, bucket, entry_count, generation)
            VALUES (p_entity_type, p_bucket, GREATEST(p_delta, 0), 1)
            ON CONFLICT (entity_type, bucket) DO UPDATE
            SET entry_count = seo_sitemap_shards.entry_count + p_delta,
                generation = seo_sitemap_shards.generation + 1;
        END;
        $$
        """
    )
    op.execute(
        """
        CREATE FUNCTION seo_sitemap_lock_before_write() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            PERFORM pg_advisory_xact_lock(178, 20261210);
            RETURN NULL;
        END;
        $$
        """
    )
    op.execute(
        """
        CREATE FUNCTION seo_sitemap_entry_changed() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP = 'INSERT' THEN
                IF NEW.is_eligible THEN
                    PERFORM seo_sitemap_bump_bucket(NEW.entity_type, NEW.bucket, 1);
                END IF;
                RETURN NEW;
            ELSIF TG_OP = 'DELETE' THEN
                IF OLD.is_eligible THEN
                    PERFORM seo_sitemap_bump_bucket(OLD.entity_type, OLD.bucket, -1);
                END IF;
                RETURN OLD;
            END IF;

            IF OLD.bucket IS DISTINCT FROM NEW.bucket THEN
                IF OLD.is_eligible THEN
                    PERFORM seo_sitemap_bump_bucket(OLD.entity_type, OLD.bucket, -1);
                END IF;
                IF NEW.is_eligible THEN
                    PERFORM seo_sitemap_bump_bucket(NEW.entity_type, NEW.bucket, 1);
                END IF;
            ELSIF OLD.is_eligible IS DISTINCT FROM NEW.is_eligible THEN
                PERFORM seo_sitemap_bump_bucket(
                    NEW.entity_type, NEW.bucket,
                    CASE WHEN NEW.is_eligible THEN 1 ELSE -1 END
                );
            ELSIF NEW.is_eligible AND ROW(
                NEW.url_path, NEW.lastmod, NEW.image_urls
            ) IS DISTINCT FROM ROW(
                OLD.url_path, OLD.lastmod, OLD.image_urls
            ) THEN
                PERFORM seo_sitemap_bump_bucket(NEW.entity_type, NEW.bucket, 0);
            END IF;
            RETURN NEW;
        END;
        $$
        """
    )
    op.execute(
        """
        CREATE TRIGGER seo_sitemap_entry_changed
        AFTER INSERT OR UPDATE OR DELETE ON seo_sitemap_entries
        FOR EACH ROW EXECUTE FUNCTION seo_sitemap_entry_changed()
        """
    )
    op.execute(
        """
        CREATE FUNCTION seo_sitemap_category_visible(p_category_id integer) RETURNS boolean
        LANGUAGE sql STABLE AS $$
            WITH RECURSIVE ancestors(id, parent_id, is_active, path) AS (
                SELECT c.id, c.parent_id, c.is_active, ARRAY[c.id]
                FROM categories AS c
                WHERE c.id = p_category_id
                UNION ALL
                SELECT parent.id, parent.parent_id, parent.is_active, ancestors.path || parent.id
                FROM categories AS parent
                JOIN ancestors ON parent.id = ancestors.parent_id
                WHERE NOT parent.id = ANY(ancestors.path)
            )
            SELECT CASE
                WHEN p_category_id IS NULL THEN TRUE
                ELSE COALESCE((SELECT bool_and(is_active) FROM ancestors), FALSE)
            END
        $$
        """
    )
    op.execute(
        """
        CREATE FUNCTION seo_sitemap_product_images(p_product_id integer) RETURNS jsonb
        LANGUAGE sql STABLE AS $$
            WITH product AS (
                SELECT id, image_url, attributes_json::jsonb AS attributes
                FROM products
                WHERE id = p_product_id
            ), source_urls AS (
                SELECT image.image_url AS source_url, image.sort_order::bigint AS position, image.id::bigint AS source_id
                FROM product_images AS image
                WHERE image.product_id = p_product_id
                    AND image.is_active
                    AND image.image_url IS NOT NULL
                    AND EXISTS (SELECT 1 FROM product_images WHERE product_id = p_product_id)
                UNION ALL
                SELECT legacy.image_url, legacy.ordinality::bigint, legacy.ordinality::bigint
                FROM product
                CROSS JOIN LATERAL jsonb_array_elements_text(
                    CASE WHEN jsonb_typeof(product.attributes->'image_urls') = 'array'
                        THEN product.attributes->'image_urls' ELSE '[]'::jsonb END
                ) WITH ORDINALITY AS legacy(image_url, ordinality)
                WHERE NOT EXISTS (SELECT 1 FROM product_images WHERE product_id = p_product_id)
                    AND legacy.image_url <> ''
                UNION ALL
                SELECT product.attributes->>'image_urls', 0::bigint, 0::bigint
                FROM product
                WHERE NOT EXISTS (SELECT 1 FROM product_images WHERE product_id = p_product_id)
                    AND jsonb_typeof(product.attributes->'image_urls') = 'string'
                    AND COALESCE(product.attributes->>'image_urls', '') <> ''
                    AND jsonb_typeof(product.attributes->'image_urls') <> 'array'
                UNION ALL
                SELECT product.image_url, 0::bigint, 0::bigint
                FROM product
                WHERE NOT EXISTS (SELECT 1 FROM product_images WHERE product_id = p_product_id)
                    AND NOT EXISTS (
                        SELECT 1
                        FROM jsonb_array_elements_text(
                            CASE WHEN jsonb_typeof(product.attributes->'image_urls') = 'array'
                                THEN product.attributes->'image_urls' ELSE '[]'::jsonb END
                        ) AS legacy(image_url)
                        WHERE legacy.image_url <> ''
                    )
                    AND NOT (
                        jsonb_typeof(product.attributes->'image_urls') = 'string'
                        AND COALESCE(product.attributes->>'image_urls', '') <> ''
                    )
                    AND product.image_url IS NOT NULL
            ), resolved AS (
                SELECT DISTINCT ON (COALESCE(variant.output_url, source.source_url))
                    COALESCE(variant.output_url, source.source_url) AS image_url,
                    source.position,
                    source.source_id
                FROM source_urls AS source
                LEFT JOIN LATERAL (
                    SELECT image_variant.output_url
                    FROM product_image_variants AS image_variant
                    WHERE image_variant.product_id = p_product_id
                        AND image_variant.source_url = source.source_url
                        AND image_variant.status = 'succeeded'
                        AND image_variant.is_preferred
                        AND image_variant.output_url IS NOT NULL
                    ORDER BY image_variant.id DESC
                    LIMIT 1
                ) AS variant ON TRUE
                WHERE source.source_url IS NOT NULL AND source.source_url <> ''
                ORDER BY COALESCE(variant.output_url, source.source_url), source.position, source.source_id
            )
            SELECT COALESCE(
                jsonb_agg(to_jsonb(bounded.image_url) ORDER BY bounded.position, bounded.source_id),
                '[]'::jsonb
            )
            FROM (
                SELECT image_url, position, source_id
                FROM resolved
                ORDER BY position, source_id
                LIMIT 3
            ) AS bounded
        $$
        """
    )
    op.execute(
        """
        CREATE FUNCTION seo_sitemap_refresh_product(
            p_product_id integer, p_category_lastmod timestamptz DEFAULT NULL
        ) RETURNS void
        LANGUAGE plpgsql AS $$
        DECLARE
            product_row record;
            product_bucket integer;
        BEGIN
            SELECT id, slug, category_id, is_active, is_indexable, content_updated_at
            INTO product_row
            FROM products
            WHERE id = p_product_id;

            IF NOT FOUND THEN
                DELETE FROM seo_sitemap_entries
                WHERE entity_type = 'product' AND entity_id = p_product_id;
                RETURN;
            END IF;

            product_bucket := ((product_row.id - 1) / 10000) + 1;
            INSERT INTO seo_sitemap_entries(
                entity_type, entity_id, bucket, url_path, lastmod, image_urls, is_eligible
            ) VALUES (
                'product', product_row.id, product_bucket,
                '/products/' || product_row.slug,
                GREATEST(product_row.content_updated_at, p_category_lastmod),
                seo_sitemap_product_images(product_row.id),
                product_row.is_active AND product_row.is_indexable
                    AND seo_sitemap_category_visible(product_row.category_id)
                    AND product_row.slug <> ''
                    AND product_row.slug NOT IN ('.', '..')
                    AND POSITION('/' IN product_row.slug) = 0
                    AND POSITION('?' IN product_row.slug) = 0
                    AND POSITION('#' IN product_row.slug) = 0
                    AND POSITION(chr(92) IN product_row.slug) = 0
            )
            ON CONFLICT (entity_type, entity_id) DO UPDATE
            SET bucket = EXCLUDED.bucket,
                url_path = EXCLUDED.url_path,
                lastmod = GREATEST(seo_sitemap_entries.lastmod, EXCLUDED.lastmod),
                image_urls = EXCLUDED.image_urls,
                is_eligible = EXCLUDED.is_eligible
            WHERE ROW(
                seo_sitemap_entries.bucket, seo_sitemap_entries.url_path,
                seo_sitemap_entries.lastmod, seo_sitemap_entries.image_urls,
                seo_sitemap_entries.is_eligible
            ) IS DISTINCT FROM ROW(
                EXCLUDED.bucket, EXCLUDED.url_path, GREATEST(seo_sitemap_entries.lastmod, EXCLUDED.lastmod),
                EXCLUDED.image_urls, EXCLUDED.is_eligible
            );
        END;
        $$
        """
    )
    op.execute(
        """
        CREATE FUNCTION seo_sitemap_rebuild_categories() RETURNS void
        LANGUAGE plpgsql AS $$
        BEGIN
            WITH RECURSIVE visible_tree AS (
                SELECT
                    category.id, category.parent_id, category.slug,
                    category.is_active, category.is_indexable, category.content_updated_at,
                    ARRAY[category.id] AS id_path,
                    ARRAY[category.slug::text] AS slug_path,
                    category.is_active AS effective,
                    category.slug <> '' AND category.slug NOT IN ('.', '..')
                        AND POSITION('/' IN category.slug) = 0
                        AND POSITION('?' IN category.slug) = 0
                        AND POSITION('#' IN category.slug) = 0
                        AND POSITION(chr(92) IN category.slug) = 0 AS slug_safe,
                    category.content_updated_at AS path_lastmod
                FROM categories AS category
                WHERE category.parent_id IS NULL
                UNION ALL
                SELECT
                    child.id, child.parent_id, child.slug,
                    child.is_active, child.is_indexable, child.content_updated_at,
                    visible_tree.id_path || child.id,
                    visible_tree.slug_path || child.slug::text,
                    visible_tree.effective AND child.is_active,
                    visible_tree.slug_safe AND child.slug <> '' AND child.slug NOT IN ('.', '..')
                        AND POSITION('/' IN child.slug) = 0
                        AND POSITION('?' IN child.slug) = 0
                        AND POSITION('#' IN child.slug) = 0
                        AND POSITION(chr(92) IN child.slug) = 0,
                    GREATEST(visible_tree.path_lastmod, child.content_updated_at)
                FROM categories AS child
                JOIN visible_tree ON child.parent_id = visible_tree.id
                WHERE NOT child.id = ANY(visible_tree.id_path)
            ), descendants(root_id, category_id, id_path) AS (
                SELECT category.id, category.id, ARRAY[category.id]
                FROM categories AS category
                UNION ALL
                SELECT descendants.root_id, child.id, descendants.id_path || child.id
                FROM descendants
                JOIN categories AS child ON child.parent_id = descendants.category_id
                WHERE NOT child.id = ANY(descendants.id_path)
            ), product_lastmod AS (
                SELECT descendants.root_id, MAX(product.content_updated_at) AS product_lastmod
                FROM descendants
                JOIN products AS product ON product.category_id = descendants.category_id
                GROUP BY descendants.root_id
            ), child_state AS (
                SELECT parent.id,
                    EXISTS (
                        SELECT 1 FROM visible_tree AS child
                        WHERE child.parent_id = parent.id AND child.effective
                    ) AS has_visible_child
                FROM visible_tree AS parent
            )
            INSERT INTO seo_sitemap_entries(
                entity_type, entity_id, bucket, url_path, lastmod, image_urls, is_eligible
            )
            SELECT
                'category', tree.id, ((tree.id - 1) / 10000) + 1,
                '/' || array_to_string(tree.slug_path, '/')
                    || CASE WHEN child_state.has_visible_child THEN '' ELSE '/goods/' END,
                GREATEST(tree.path_lastmod, product_lastmod.product_lastmod),
                '[]'::jsonb,
                tree.effective AND tree.is_indexable AND tree.slug_safe
            FROM visible_tree AS tree
            JOIN child_state ON child_state.id = tree.id
            LEFT JOIN product_lastmod ON product_lastmod.root_id = tree.id
            ON CONFLICT (entity_type, entity_id) DO UPDATE
            SET bucket = EXCLUDED.bucket,
                url_path = EXCLUDED.url_path,
                lastmod = GREATEST(seo_sitemap_entries.lastmod, EXCLUDED.lastmod),
                image_urls = EXCLUDED.image_urls,
                is_eligible = EXCLUDED.is_eligible
            WHERE ROW(
                seo_sitemap_entries.bucket, seo_sitemap_entries.url_path,
                seo_sitemap_entries.lastmod, seo_sitemap_entries.image_urls,
                seo_sitemap_entries.is_eligible
            ) IS DISTINCT FROM ROW(
                EXCLUDED.bucket, EXCLUDED.url_path, EXCLUDED.lastmod,
                EXCLUDED.image_urls, EXCLUDED.is_eligible
            );

            WITH RECURSIVE reachable(id, path) AS (
                SELECT category.id, ARRAY[category.id]
                FROM categories AS category
                WHERE category.parent_id IS NULL
                UNION ALL
                SELECT child.id, reachable.path || child.id
                FROM categories AS child
                JOIN reachable ON child.parent_id = reachable.id
                WHERE NOT child.id = ANY(reachable.path)
            )
            DELETE FROM seo_sitemap_entries AS entry
            WHERE entry.entity_type = 'category'
                AND NOT EXISTS (
                    SELECT 1 FROM reachable WHERE reachable.id = entry.entity_id
                );
        END;
        $$
        """
    )

    op.execute(
        """
        CREATE FUNCTION seo_sitemap_sync_product() RETURNS trigger
        LANGUAGE plpgsql AS $$
        DECLARE
            affected_categories integer[];
            update_lastmod timestamptz;
        BEGIN
            PERFORM pg_advisory_xact_lock(178, 20261210);

            IF TG_OP = 'DELETE' THEN
                affected_categories := ARRAY[OLD.category_id];
                update_lastmod := clock_timestamp();
                DELETE FROM seo_sitemap_entries
                WHERE entity_type = 'product' AND entity_id = OLD.id;
            ELSE
                IF TG_OP = 'UPDATE' AND NEW.content_updated_at IS NOT DISTINCT FROM OLD.content_updated_at THEN
                    RETURN NEW;
                END IF;
                PERFORM seo_sitemap_refresh_product(NEW.id);
                update_lastmod := COALESCE(NEW.content_updated_at, clock_timestamp());
                IF TG_OP = 'INSERT' THEN
                    affected_categories := ARRAY[NEW.category_id];
                ELSE
                    affected_categories := ARRAY[OLD.category_id, NEW.category_id];
                END IF;
            END IF;

            WITH RECURSIVE ancestors(id, parent_id, path) AS (
                SELECT category.id, category.parent_id, ARRAY[category.id]
                FROM categories AS category
                WHERE category.id = ANY(affected_categories)
                UNION ALL
                SELECT parent.id, parent.parent_id, ancestors.path || parent.id
                FROM categories AS parent
                JOIN ancestors ON parent.id = ancestors.parent_id
                WHERE NOT parent.id = ANY(ancestors.path)
            ), touched_categories AS (
                UPDATE categories AS category
                SET content_updated_at = GREATEST(
                    COALESCE(category.content_updated_at, update_lastmod), update_lastmod
                )
                WHERE category.id IN (SELECT id FROM ancestors)
                RETURNING category.id
            )
            UPDATE seo_sitemap_entries AS entry
            SET lastmod = GREATEST(COALESCE(entry.lastmod, update_lastmod), update_lastmod)
            WHERE entry.entity_type = 'category'
                AND entry.entity_id IN (SELECT id FROM touched_categories);

            IF TG_OP = 'DELETE' THEN
                RETURN OLD;
            END IF;
            RETURN NEW;
        END;
        $$
        """
    )
    op.execute(
        """
        CREATE FUNCTION seo_sitemap_sync_category() RETURNS trigger
        LANGUAGE plpgsql AS $$
        DECLARE
            category_stamp timestamptz;
            affected_categories integer[];
        BEGIN
            PERFORM pg_advisory_xact_lock(178, 20261210);

            IF TG_OP = 'DELETE' THEN
                DELETE FROM seo_sitemap_entries
                WHERE entity_type = 'category' AND entity_id = OLD.id;
                PERFORM seo_sitemap_rebuild_categories();
                category_stamp := clock_timestamp();
                affected_categories := ARRAY[OLD.parent_id];
            ELSE
                PERFORM seo_sitemap_rebuild_categories();
                category_stamp := COALESCE(NEW.content_updated_at, clock_timestamp());
                IF TG_OP = 'INSERT' THEN
                    affected_categories := ARRAY[NEW.parent_id];
                ELSE
                    affected_categories := ARRAY[OLD.parent_id, NEW.parent_id];
                END IF;
            END IF;

            WITH RECURSIVE ancestors(id, parent_id, path) AS (
                SELECT category.id, category.parent_id, ARRAY[category.id]
                FROM categories AS category
                WHERE category.id = ANY(affected_categories)
                UNION ALL
                SELECT parent.id, parent.parent_id, ancestors.path || parent.id
                FROM categories AS parent
                JOIN ancestors ON parent.id = ancestors.parent_id
                WHERE NOT parent.id = ANY(ancestors.path)
            ), touched_categories AS (
                UPDATE categories AS category
                SET content_updated_at = GREATEST(
                    COALESCE(category.content_updated_at, category_stamp), category_stamp
                )
                WHERE category.id IN (SELECT id FROM ancestors)
                RETURNING category.id
            )
            UPDATE seo_sitemap_entries AS entry
            SET lastmod = GREATEST(COALESCE(entry.lastmod, category_stamp), category_stamp)
            WHERE entry.entity_type = 'category'
                AND entry.entity_id IN (SELECT id FROM touched_categories);

            IF TG_OP = 'DELETE' THEN
                RETURN OLD;
            END IF;

            IF TG_OP = 'INSERT' OR ROW(OLD.name, OLD.slug, OLD.parent_id, OLD.is_active)
                IS DISTINCT FROM ROW(NEW.name, NEW.slug, NEW.parent_id, NEW.is_active) THEN
                WITH RECURSIVE descendants(id, path) AS (
                    SELECT category.id, ARRAY[category.id]
                    FROM categories AS category
                    WHERE category.id = NEW.id
                    UNION ALL
                    SELECT child.id, descendants.path || child.id
                    FROM categories AS child
                    JOIN descendants ON child.parent_id = descendants.id
                    WHERE NOT child.id = ANY(descendants.path)
                )
                UPDATE categories AS descendant
                SET content_updated_at = GREATEST(
                    COALESCE(descendant.content_updated_at, category_stamp), category_stamp
                )
                WHERE descendant.id IN (SELECT id FROM descendants)
                    AND descendant.id <> NEW.id
                    AND (descendant.content_updated_at IS NULL OR descendant.content_updated_at < category_stamp);

                -- Category edits advance the projection without locking inventory rows.
                PERFORM seo_sitemap_refresh_product(product.id, category_stamp)
                FROM products AS product
                WHERE product.category_id IN (
                    WITH RECURSIVE descendants(id, path) AS (
                        SELECT category.id, ARRAY[category.id]
                        FROM categories AS category
                        WHERE category.id = NEW.id
                        UNION ALL
                        SELECT child.id, descendants.path || child.id
                        FROM categories AS child
                        JOIN descendants ON child.parent_id = descendants.id
                        WHERE NOT child.id = ANY(descendants.path)
                    )
                    SELECT id FROM descendants
                )
                ORDER BY product.id;
            END IF;

            RETURN NEW;
        END;
        $$
        """
    )
    op.execute(
        """
        CREATE FUNCTION seo_sitemap_touch_product(p_product_id integer) RETURNS void
        LANGUAGE plpgsql AS $$
        BEGIN
            PERFORM pg_advisory_xact_lock(178, 20261210);
            UPDATE products
            SET content_updated_at = clock_timestamp()
            WHERE id = p_product_id;
        END;
        $$
        """
    )
    op.execute(
        """
        CREATE FUNCTION seo_sitemap_image_changed() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP = 'UPDATE' AND ROW(
                OLD.product_id, OLD.image_url, OLD.alt, OLD.sort_order, OLD.is_active
            ) IS NOT DISTINCT FROM ROW(
                NEW.product_id, NEW.image_url, NEW.alt, NEW.sort_order, NEW.is_active
            ) THEN
                RETURN NEW;
            END IF;
            IF TG_OP = 'DELETE' THEN
                PERFORM seo_sitemap_touch_product(OLD.product_id);
                RETURN OLD;
            END IF;
            PERFORM seo_sitemap_touch_product(NEW.product_id);
            IF TG_OP = 'UPDATE' AND OLD.product_id IS DISTINCT FROM NEW.product_id THEN
                PERFORM seo_sitemap_touch_product(OLD.product_id);
            END IF;
            RETURN NEW;
        END;
        $$
        """
    )
    op.execute(
        """
        CREATE FUNCTION seo_sitemap_variant_changed() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP = 'UPDATE' AND ROW(
                OLD.product_id, OLD.source_url, OLD.status, OLD.output_url, OLD.is_preferred
            ) IS NOT DISTINCT FROM ROW(
                NEW.product_id, NEW.source_url, NEW.status, NEW.output_url, NEW.is_preferred
            ) THEN
                RETURN NEW;
            END IF;
            IF TG_OP = 'DELETE' THEN
                PERFORM seo_sitemap_touch_product(OLD.product_id);
                RETURN OLD;
            END IF;
            PERFORM seo_sitemap_touch_product(NEW.product_id);
            IF TG_OP = 'UPDATE' AND OLD.product_id IS DISTINCT FROM NEW.product_id THEN
                PERFORM seo_sitemap_touch_product(OLD.product_id);
            END IF;
            RETURN NEW;
        END;
        $$
        """
    )
    op.execute(
        """
        CREATE FUNCTION seo_sitemap_review_changed() RETURNS trigger
        LANGUAGE plpgsql AS $$
        DECLARE
            product_id integer;
        BEGIN
            IF TG_OP = 'UPDATE' AND ROW(OLD.product_id, OLD.rating, OLD.comment)
                IS NOT DISTINCT FROM ROW(NEW.product_id, NEW.rating, NEW.comment) THEN
                RETURN NEW;
            END IF;
            IF TG_OP = 'DELETE' THEN
                product_id := OLD.product_id;
            ELSE
                product_id := NEW.product_id;
            END IF;
            PERFORM seo_sitemap_touch_product(product_id);
            IF TG_OP = 'UPDATE' AND OLD.product_id IS DISTINCT FROM NEW.product_id THEN
                PERFORM seo_sitemap_touch_product(OLD.product_id);
            END IF;
            IF TG_OP = 'DELETE' THEN
                RETURN OLD;
            END IF;
            RETURN NEW;
        END;
        $$
        """
    )
    op.execute(
        """
        CREATE FUNCTION seo_sitemap_brand_changed() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP = 'UPDATE' AND ROW(OLD.name, OLD.slug, OLD.logo_url, OLD.is_active)
                IS NOT DISTINCT FROM ROW(NEW.name, NEW.slug, NEW.logo_url, NEW.is_active) THEN
                RETURN NEW;
            END IF;
            IF TG_OP = 'DELETE' THEN
                UPDATE products SET content_updated_at = clock_timestamp()
                WHERE brand_id = OLD.id;
                RETURN OLD;
            END IF;
            UPDATE products SET content_updated_at = clock_timestamp()
            WHERE brand_id = NEW.id;
            RETURN NEW;
        END;
        $$
        """
    )

    # Serialize only writes that can alter rendered SEO-visible catalog data.
    # Quantity/reservation updates deliberately do not acquire this lock.
    for table_name, columns in (
        ("products", "name, name_en, old_name, model_name, product_type, product_type_en, package_size, slug, description, description_en, ingredients, ingredients_en, usage, usage_en, short_description, short_description_en, seo_title, seo_description, is_indexable, price, shop_price, recommended_retail_price, sku, is_active, image_url, external_url, availability_status, attributes_json, variant_group_key, volume_ml, brand_id, category_id, allow_backorder, is_top, top_score, content_updated_at"),
        ("categories", "name, name_en, slug, description, description_en, seo_title, seo_description, is_indexable, is_active, parent_id, content_updated_at"),
        ("product_images", "product_id, image_url, alt, sort_order, is_active"),
        ("product_image_variants", "product_id, source_url, status, output_url, is_preferred"),
        ("product_reviews", "product_id, rating, comment"),
        ("brands", "name, slug, logo_url, is_active"),
    ):
        op.execute(
            f"CREATE TRIGGER seo_sitemap_lock_before_write "
            f"BEFORE INSERT OR DELETE OR UPDATE OF {columns} ON {table_name} "
            "FOR EACH STATEMENT EXECUTE FUNCTION seo_sitemap_lock_before_write()"
        )

    op.execute(
        """
        CREATE TRIGGER seo_sitemap_sync_product
        AFTER INSERT OR DELETE OR UPDATE OF
            name, name_en, old_name, model_name, product_type, product_type_en,
            package_size, slug, description, description_en, ingredients, ingredients_en,
            usage, usage_en, short_description, short_description_en, seo_title,
            seo_description, is_indexable, price, shop_price, recommended_retail_price,
            sku, is_active, image_url, external_url, availability_status, attributes_json,
            variant_group_key, volume_ml, brand_id, category_id, allow_backorder,
            is_top, top_score, content_updated_at
        ON products
        FOR EACH ROW EXECUTE FUNCTION seo_sitemap_sync_product()
        """
    )
    op.execute(
        """
        CREATE TRIGGER seo_sitemap_sync_category
        AFTER INSERT OR DELETE OR UPDATE OF
            name, name_en, slug, description, description_en, seo_title,
            seo_description, is_indexable, is_active, parent_id
        ON categories
        FOR EACH ROW EXECUTE FUNCTION seo_sitemap_sync_category()
        """
    )
    op.execute(
        """
        CREATE TRIGGER seo_sitemap_image_changed
        AFTER INSERT OR DELETE OR UPDATE OF product_id, image_url, alt, sort_order, is_active
        ON product_images
        FOR EACH ROW EXECUTE FUNCTION seo_sitemap_image_changed()
        """
    )
    op.execute(
        """
        CREATE TRIGGER seo_sitemap_variant_changed
        AFTER INSERT OR DELETE OR UPDATE OF product_id, source_url, status, output_url, is_preferred
        ON product_image_variants
        FOR EACH ROW EXECUTE FUNCTION seo_sitemap_variant_changed()
        """
    )
    op.execute(
        """
        CREATE TRIGGER seo_sitemap_review_changed
        AFTER INSERT OR DELETE OR UPDATE OF product_id, rating, comment
        ON product_reviews
        FOR EACH ROW EXECUTE FUNCTION seo_sitemap_review_changed()
        """
    )
    op.execute(
        """
        CREATE TRIGGER seo_sitemap_brand_changed
        AFTER INSERT OR DELETE OR UPDATE OF name, slug, logo_url, is_active
        ON brands
        FOR EACH ROW EXECUTE FUNCTION seo_sitemap_brand_changed()
        """
    )

    # The source triggers are installed before backfill while their DDL locks
    # source writes, so the initial materialization cannot miss concurrent edits.
    op.execute("SELECT seo_sitemap_rebuild_categories()")
    op.execute("SELECT seo_sitemap_refresh_product(id) FROM products ORDER BY id")
    op.execute(
        """
        INSERT INTO seo_sitemap_shards(entity_type, bucket, entry_count, generation)
        SELECT entity_type, bucket, count(*)::integer, 1
        FROM seo_sitemap_entries
        WHERE is_eligible
        GROUP BY entity_type, bucket
        ON CONFLICT (entity_type, bucket) DO NOTHING
        """
    )


def downgrade() -> None:
    # Keep the downgrade atomic with the live-ledger guard in older revisions.
    op.execute("SET LOCAL lock_timeout = '3s'")
    op.execute("DROP INDEX IF EXISTS ix_products_category_id")
    op.execute("DROP INDEX IF EXISTS ix_products_brand_id")
    op.execute("DROP INDEX IF EXISTS ix_categories_parent_id")
    for table_name, trigger_name in (
        ("brands", "seo_sitemap_brand_changed"),
        ("product_reviews", "seo_sitemap_review_changed"),
        ("product_image_variants", "seo_sitemap_variant_changed"),
        ("product_images", "seo_sitemap_image_changed"),
        ("categories", "seo_sitemap_sync_category"),
        ("products", "seo_sitemap_sync_product"),
        ("seo_sitemap_entries", "seo_sitemap_entry_changed"),
    ):
        op.execute(f"DROP TRIGGER {trigger_name} ON {table_name}")
    for table_name in (
        "brands", "product_reviews", "product_image_variants",
        "product_images", "categories", "products",
    ):
        op.execute(f"DROP TRIGGER seo_sitemap_lock_before_write ON {table_name}")
    for signature in (
        "seo_sitemap_brand_changed()",
        "seo_sitemap_review_changed()",
        "seo_sitemap_variant_changed()",
        "seo_sitemap_image_changed()",
        "seo_sitemap_touch_product(integer)",
        "seo_sitemap_lock_before_write()",
        "seo_sitemap_sync_category()",
        "seo_sitemap_sync_product()",
        "seo_sitemap_rebuild_categories()",
        "seo_sitemap_refresh_product(integer, timestamp with time zone)",
        "seo_sitemap_product_images(integer)",
        "seo_sitemap_category_visible(integer)",
        "seo_sitemap_entry_changed()",
        "seo_sitemap_bump_bucket(character varying, integer, integer)",
    ):
        op.execute(f"DROP FUNCTION {signature}")
    op.drop_table("seo_sitemap_shards")
    op.drop_index("ix_seo_sitemap_entries_bucket", table_name="seo_sitemap_entries")
    op.drop_table("seo_sitemap_entries")
