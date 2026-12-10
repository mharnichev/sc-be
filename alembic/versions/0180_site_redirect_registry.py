"""Extend the existing shop redirect registry to all public applications."""

import sqlalchemy as sa
from alembic import op


revision = "0180_site_redirect_registry"
down_revision = "0179_shop_redirect_registry"
branch_labels = None
depends_on = None


def _create_path_safety_function(part: str) -> None:
    shop_only = "AND left(p_path, 6) = '/shop/'" if part == "shop" else ""
    minimum_length = 7 if part == "shop" else 1
    op.execute(
        f"""
        CREATE FUNCTION {part}_redirect_path_is_safe(p_path text) RETURNS boolean
        LANGUAGE sql IMMUTABLE STRICT AS $$
            SELECT char_length(p_path) BETWEEN {minimum_length} AND 500
                AND left(p_path, 1) = '/' {shop_only}
                AND position('?' in p_path) = 0
                AND position('#' in p_path) = 0
                AND position(chr(92) in p_path) = 0
                AND position('%' in p_path) = 0
                AND p_path !~ '/{{2,}}'
                AND p_path !~ '(^|/)[.][.]?(/|$)'
                AND p_path !~ '[[:cntrl:][:space:]]'
        $$
        """
    )


def _create_catalog_sync_trigger(part: str) -> None:
    table = f"{part}_redirects"
    trigger = f"{part}_redirect_sync_catalog_path"
    section_column = "section, " if part == "site" else ""
    section_value = "'shop', " if part == "site" else ""
    op.execute(
        f"""
        CREATE FUNCTION {trigger}() RETURNS trigger
        LANGUAGE plpgsql AS $$
        DECLARE
            previous_path text;
            current_path text;
        BEGIN
            IF TG_OP = 'DELETE' THEN
                UPDATE {table} SET last_target_path = NULL
                WHERE target_kind = OLD.entity_type AND target_id = OLD.entity_id
                    AND last_target_path IS NOT NULL;
                RETURN OLD;
            END IF;

            IF TG_OP = 'UPDATE' AND NEW.url_path IS NOT DISTINCT FROM OLD.url_path THEN
                RETURN NEW;
            END IF;

            current_path := '/shop' || NEW.url_path;
            IF NOT {part}_redirect_path_is_safe(current_path) THEN
                current_path := NULL;
            END IF;

            IF TG_OP = 'UPDATE' THEN
                previous_path := '/shop' || OLD.url_path;
                -- Gaining or losing children can change only the listing shape.
                IF current_path IS NOT NULL AND {part}_redirect_path_is_safe(previous_path)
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
                    INSERT INTO {table}(
                        {section_column}source_path, origin, target_kind, target_id, last_target_path
                    ) VALUES (
                        {section_value}previous_path, 'automatic', NEW.entity_type, NEW.entity_id, current_path
                    )
                    ON CONFLICT (source_path) DO UPDATE
                    SET target_kind = EXCLUDED.target_kind, target_id = EXCLUDED.target_id,
                        last_target_path = EXCLUDED.last_target_path
                    WHERE {table}.origin = 'automatic' AND {table}.is_active
                        AND ({table}.target_kind, {table}.target_id)
                            IS DISTINCT FROM (EXCLUDED.target_kind, EXCLUDED.target_id);
                END IF;
            END IF;

            UPDATE {table} SET last_target_path = current_path
            WHERE target_kind = NEW.entity_type AND target_id = NEW.entity_id
                AND last_target_path IS DISTINCT FROM current_path;
            RETURN NEW;
        END;
        $$
        """
    )
    op.execute(
        f"""
        CREATE TRIGGER {trigger}
        AFTER INSERT OR DELETE OR UPDATE OF url_path ON seo_sitemap_entries
        FOR EACH ROW EXECUTE FUNCTION {trigger}()
        """
    )


def _drop_catalog_sync_trigger(part: str) -> None:
    name = f"{part}_redirect_sync_catalog_path"
    op.execute(f"DROP TRIGGER {name} ON seo_sitemap_entries")
    op.execute(f"DROP FUNCTION {name}()")


def _rename_registry(previous: str, current: str) -> None:
    previous_table = f"{previous}_redirects"
    current_table = f"{current}_redirects"
    op.rename_table(previous_table, current_table)
    op.execute(f"ALTER TABLE {current_table} RENAME CONSTRAINT pk_{previous_table} TO pk_{current_table}")

    for suffix in ("origin", "target_kind", "target_reference"):
        previous_constraint = f"ck_{previous_table}_{previous}_redirect_{suffix}"
        current_constraint = f"ck_{current_table}_{current}_redirect_{suffix}"
        op.execute(
            f"ALTER TABLE {current_table} RENAME CONSTRAINT {previous_constraint} TO {current_constraint}"
        )

    for prefix, suffix in (("uq", "source_path"), ("ix", "target"), ("ix", "created")):
        op.execute(
            f"ALTER INDEX {prefix}_{previous_table}_{suffix} RENAME TO {prefix}_{current_table}_{suffix}"
        )

    previous_update = f"{previous}_redirect_set_updated_at"
    current_update = f"{current}_redirect_set_updated_at"
    op.execute(f"ALTER FUNCTION {previous_update}() RENAME TO {current_update}")
    op.execute(f"ALTER TRIGGER {previous_update} ON {current_table} RENAME TO {current_update}")


def _shop_path_check(column: str) -> str:
    return (
        f"left({column}, 6) = '/shop/' AND position('?' in {column}) = 0 "
        f"AND position('#' in {column}) = 0 AND position(chr(92) in {column}) = 0 "
        f"AND position('%' in {column}) = 0 AND position(' ' in {column}) = 0 "
        f"AND {column} !~ '/{{2,}}' AND {column} !~ '(^|/)[.][.]?(/|$)' "
        f"AND {column} !~ '[[:cntrl:]]'"
    )


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '3s'")
    _drop_catalog_sync_trigger("shop")
    op.execute("DROP FUNCTION shop_redirect_path_is_safe(text)")
    op.drop_constraint("shop_redirect_target_path_safe", "shop_redirects", type_="check")
    op.drop_constraint("shop_redirect_source_path_safe", "shop_redirects", type_="check")
    _rename_registry("shop", "site")

    op.add_column(
        "site_redirects",
        sa.Column("section", sa.String(length=16), server_default="shop", nullable=False),
    )
    op.alter_column("site_redirects", "section", server_default=None)
    op.create_check_constraint(
        "site_redirect_section",
        "site_redirects",
        "section = CASE split_part(source_path, '/', 2) "
        "WHEN 'shop' THEN 'shop' WHEN 'blog' THEN 'blog' ELSE 'barbershop' END",
    )
    op.execute("CREATE INDEX ix_site_redirects_section_created ON site_redirects (section, created_at DESC, id DESC)")

    _create_path_safety_function("site")
    op.create_check_constraint(
        "site_redirect_source_path_safe", "site_redirects", "site_redirect_path_is_safe(source_path)"
    )
    op.create_check_constraint(
        "site_redirect_target_path_safe",
        "site_redirects",
        "site_redirect_path_is_safe(last_target_path) IS DISTINCT FROM FALSE "
        "AND site_redirect_path_is_safe(static_target_path) IS DISTINCT FROM FALSE",
    )
    _create_catalog_sync_trigger("site")


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '3s'")
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (
                SELECT 1 FROM site_redirects
                WHERE section <> 'shop'
                    OR left(source_path, 6) <> '/shop/'
                    OR left(static_target_path, 6) <> '/shop/'
                    OR left(last_target_path, 6) <> '/shop/'
            ) THEN
                RAISE EXCEPTION 'Cannot downgrade while redirects use paths outside the shop';
            END IF;
        END;
        $$
        """
    )

    _drop_catalog_sync_trigger("site")
    op.drop_constraint("site_redirect_target_path_safe", "site_redirects", type_="check")
    op.drop_constraint("site_redirect_source_path_safe", "site_redirects", type_="check")
    op.drop_constraint("site_redirect_section", "site_redirects", type_="check")
    op.drop_index("ix_site_redirects_section_created", table_name="site_redirects")
    op.drop_column("site_redirects", "section")
    op.execute("DROP FUNCTION site_redirect_path_is_safe(text)")
    _rename_registry("site", "shop")

    op.create_check_constraint(
        "shop_redirect_target_path_safe",
        "shop_redirects",
        "last_target_path IS NULL OR (" + _shop_path_check("last_target_path") + ")",
    )
    op.create_check_constraint(
        "shop_redirect_source_path_safe", "shop_redirects", _shop_path_check("source_path")
    )
    _create_path_safety_function("shop")
    _create_catalog_sync_trigger("shop")
