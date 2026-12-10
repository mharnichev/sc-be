"""Persist manual and automatic shop redirects.

Revision ID: 0179_shop_redirect_registry
Revises: 0178_catalog_sitemap_read_model
"""

from alembic import op
import sqlalchemy as sa


revision = "0179_shop_redirect_registry"
down_revision = "0178_catalog_sitemap_read_model"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Fail quickly if catalog writes are busy; retrying the migration is safe.
    op.execute("SET LOCAL lock_timeout = '3s'")
    op.create_table(
        "shop_redirects",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("source_path", sa.String(length=500), nullable=False),
        sa.Column("origin", sa.String(length=16), nullable=False),
        sa.Column("target_kind", sa.String(length=16), nullable=False),
        sa.Column("target_id", sa.Integer(), nullable=True),
        sa.Column("static_target_path", sa.String(length=500), nullable=True),
        sa.Column("last_target_path", sa.String(length=500), nullable=True),
        sa.Column("is_active", sa.Boolean(), server_default=sa.true(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint("origin IN ('manual', 'automatic')", name="shop_redirect_origin"),
        sa.CheckConstraint(
            "target_kind IN ('product', 'category', 'static')",
            name="shop_redirect_target_kind",
        ),
        sa.CheckConstraint(
            "(target_kind = 'static' AND target_id IS NULL AND static_target_path IS NOT NULL) "
            "OR (target_kind IN ('product', 'category') AND target_id IS NOT NULL AND target_id > 0 AND static_target_path IS NULL)",
            name="shop_redirect_target_reference",
        ),
        sa.CheckConstraint(
            "last_target_path IS NULL OR (left(last_target_path, 6) = '/shop/' "
            "AND position('?' in last_target_path) = 0 AND position('#' in last_target_path) = 0 "
            "AND position(chr(92) in last_target_path) = 0 AND position('%' in last_target_path) = 0 "
            "AND position(' ' in last_target_path) = 0 AND last_target_path !~ '/{2,}' "
            "AND last_target_path !~ '(^|/)[.][.]?(/|$)' AND last_target_path !~ '[[:cntrl:]]')",
            name="shop_redirect_target_path_safe",
        ),
        sa.CheckConstraint(
            "left(source_path, 6) = '/shop/' AND position('?' in source_path) = 0 "
            "AND position('#' in source_path) = 0 AND position(chr(92) in source_path) = 0 "
            "AND position('%' in source_path) = 0 AND position(' ' in source_path) = 0 "
            "AND source_path !~ '/{2,}' AND source_path !~ '(^|/)[.][.]?(/|$)' "
            "AND source_path !~ '[[:cntrl:]]'",
            name="shop_redirect_source_path_safe",
        ),
    )
    op.create_index(
        "uq_shop_redirects_source_path", "shop_redirects", ["source_path"], unique=True
    )
    op.create_index(
        "ix_shop_redirects_target", "shop_redirects", ["target_kind", "target_id"],
        postgresql_where=sa.text("target_id IS NOT NULL"),
    )
    op.execute(
        "CREATE INDEX ix_shop_redirects_created ON shop_redirects (created_at DESC, id DESC)"
    )

    op.execute(
        """
        CREATE FUNCTION shop_redirect_path_is_safe(p_path text) RETURNS boolean
        LANGUAGE sql IMMUTABLE STRICT AS $$
            SELECT char_length(p_path) BETWEEN 7 AND 500
                AND left(p_path, 6) = '/shop/'
                AND position('?' in p_path) = 0
                AND position('#' in p_path) = 0
                AND position(chr(92) in p_path) = 0
                AND position('%' in p_path) = 0
                AND p_path !~ '/{2,}'
                AND p_path !~ '(^|/)[.][.]?(/|$)'
                AND p_path !~ '[[:cntrl:][:space:]]'
        $$
        """
    )
    op.execute(
        """
        CREATE FUNCTION shop_redirect_set_updated_at() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            NEW.updated_at := clock_timestamp();
            RETURN NEW;
        END;
        $$
        """
    )
    op.execute(
        """
        CREATE TRIGGER shop_redirect_set_updated_at
        BEFORE UPDATE ON shop_redirects
        FOR EACH ROW EXECUTE FUNCTION shop_redirect_set_updated_at()
        """
    )

    op.execute(
        """
        CREATE FUNCTION shop_redirect_sync_catalog_path() RETURNS trigger
        LANGUAGE plpgsql AS $$
        DECLARE
            previous_path text;
            current_path text;
        BEGIN
            IF TG_OP = 'DELETE' THEN
                UPDATE shop_redirects SET last_target_path = NULL
                WHERE target_kind = OLD.entity_type AND target_id = OLD.entity_id
                    AND last_target_path IS NOT NULL;
                RETURN OLD;
            END IF;

            IF TG_OP = 'UPDATE' AND NEW.url_path IS NOT DISTINCT FROM OLD.url_path THEN
                RETURN NEW;
            END IF;

            current_path := '/shop' || NEW.url_path;
            IF NOT shop_redirect_path_is_safe(current_path) THEN
                current_path := NULL;
            END IF;

            IF TG_OP = 'UPDATE' THEN
                previous_path := '/shop' || OLD.url_path;
                -- A category can gain or lose visible children without changing
                -- its address. Both listing shapes are handled by the store.
                IF current_path IS NOT NULL AND shop_redirect_path_is_safe(previous_path)
                    AND NOT (
                        NEW.entity_type = 'category'
                        AND regexp_replace(previous_path, '/goods/$', '') =
                            regexp_replace(current_path, '/goods/$', '')
                    )
                    AND (
                        OLD.is_eligible
                        OR (NEW.entity_type = 'category' AND seo_sitemap_category_visible(NEW.entity_id))
                        OR (
                            NEW.entity_type = 'product'
                            AND EXISTS (
                                SELECT 1 FROM products
                                WHERE id = NEW.entity_id AND is_active
                                    AND seo_sitemap_category_visible(category_id)
                            )
                        )
                    )
                THEN
                    INSERT INTO shop_redirects(
                        source_path, origin, target_kind, target_id, last_target_path
                    ) VALUES (
                        previous_path, 'automatic', NEW.entity_type, NEW.entity_id, current_path
                    )
                    ON CONFLICT (source_path) DO UPDATE
                    SET target_kind = EXCLUDED.target_kind, target_id = EXCLUDED.target_id,
                        last_target_path = EXCLUDED.last_target_path
                    WHERE shop_redirects.origin = 'automatic' AND shop_redirects.is_active
                        AND (shop_redirects.target_kind, shop_redirects.target_id)
                            IS DISTINCT FROM (EXCLUDED.target_kind, EXCLUDED.target_id);
                END IF;
            END IF;

            UPDATE shop_redirects SET last_target_path = current_path
            WHERE target_kind = NEW.entity_type AND target_id = NEW.entity_id
                AND last_target_path IS DISTINCT FROM current_path;
            RETURN NEW;
        END;
        $$
        """
    )
    op.execute(
        """
        CREATE TRIGGER shop_redirect_sync_catalog_path
        AFTER INSERT OR DELETE OR UPDATE OF url_path ON seo_sitemap_entries
        FOR EACH ROW EXECUTE FUNCTION shop_redirect_sync_catalog_path()
        """
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '3s'")
    op.execute("DROP TRIGGER shop_redirect_sync_catalog_path ON seo_sitemap_entries")
    op.execute("DROP FUNCTION shop_redirect_sync_catalog_path()")
    op.drop_table("shop_redirects")
    op.execute("DROP FUNCTION shop_redirect_set_updated_at()")
    op.execute("DROP FUNCTION shop_redirect_path_is_safe(text)")
