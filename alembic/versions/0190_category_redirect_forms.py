"""Preserve both public category route forms after URL changes."""

from alembic import op


revision = "0190_category_redirect_forms"
down_revision = "0189_pos_bound_expiry"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '3s'")
    op.execute(
        """
        CREATE FUNCTION site_redirect_sync_category_route_variant() RETURNS trigger
        LANGUAGE plpgsql AS $$
        DECLARE
            previous_path text;
            current_path text;
            previous_variant text;
        BEGIN
            IF TG_OP = 'UPDATE'
                AND NEW.entity_type = 'category'
                AND NEW.url_path IS DISTINCT FROM OLD.url_path
            THEN
                previous_path := '/shop' || OLD.url_path;
                current_path := '/shop' || NEW.url_path;

                -- A category can gain or lose visible children without changing
                -- its route set. Both forms remain valid, so no alias is needed.
                IF site_redirect_path_is_safe(previous_path)
                    AND site_redirect_path_is_safe(current_path)
                    AND regexp_replace(previous_path, '/goods/$', '')
                        <> regexp_replace(current_path, '/goods/$', '')
                    AND (
                        OLD.is_eligible
                        OR seo_sitemap_category_visible(NEW.entity_id)
                    )
                THEN
                    IF right(previous_path, 7) = '/goods/' THEN
                        previous_variant := left(previous_path, char_length(previous_path) - 7);
                    ELSE
                        previous_variant := previous_path || '/goods/';
                    END IF;

                    IF previous_variant IS DISTINCT FROM current_path
                        AND site_redirect_path_is_safe(previous_variant)
                    THEN
                        INSERT INTO site_redirects(
                            section, source_path, origin, target_kind, target_id,
                            last_target_path
                        ) VALUES (
                            'shop', previous_variant, 'automatic', 'category',
                            NEW.entity_id, current_path
                        )
                        ON CONFLICT (source_path) DO UPDATE
                        SET target_kind = EXCLUDED.target_kind,
                            target_id = EXCLUDED.target_id,
                            last_target_path = EXCLUDED.last_target_path
                        WHERE site_redirects.origin = 'automatic'
                            AND site_redirects.is_active
                            AND (site_redirects.target_kind, site_redirects.target_id)
                                IS DISTINCT FROM (EXCLUDED.target_kind, EXCLUDED.target_id);
                    END IF;
                END IF;
            END IF;

            RETURN NEW;
        END;
        $$
        """
    )
    # PostgreSQL orders same-event triggers by name. This runs after
    # site_redirect_sync_catalog_path has recorded the canonical old path.
    op.execute(
        """
        CREATE TRIGGER site_redirect_sync_category_route_variant
        AFTER UPDATE OF url_path ON seo_sitemap_entries
        FOR EACH ROW EXECUTE FUNCTION site_redirect_sync_category_route_variant()
        """
    )

    # Existing deployments may already have canonical automatic category
    # redirects. Add the paired route form only when it is safe, still public,
    # and not currently a live route. Preserve any manual/existing source row.
    op.execute(
        """
        WITH existing AS (
            SELECT redirect.source_path,
                redirect.target_id,
                redirect.created_at,
                redirect.updated_at,
                '/shop' || entry.url_path AS current_path,
                CASE
                    WHEN right(redirect.source_path, 7) = '/goods/'
                    THEN left(redirect.source_path,
                        char_length(redirect.source_path) - 7)
                    ELSE redirect.source_path || '/goods/'
                END AS alternate_source
            FROM site_redirects AS redirect
            JOIN seo_sitemap_entries AS entry
                ON entry.entity_type = 'category'
                AND entry.entity_id = redirect.target_id
            WHERE redirect.section = 'shop'
                AND redirect.origin = 'automatic'
                AND redirect.is_active
                AND redirect.target_kind = 'category'
                AND redirect.static_target_path IS NULL
                AND seo_sitemap_category_visible(redirect.target_id)
        )
        INSERT INTO site_redirects(
            section, source_path, origin, target_kind, target_id,
            last_target_path, is_active, created_at, updated_at
        )
        SELECT 'shop', existing.alternate_source, 'automatic', 'category',
            existing.target_id, existing.current_path, TRUE,
            existing.created_at, existing.updated_at
        FROM existing
        WHERE existing.alternate_source <> existing.source_path
            AND existing.alternate_source <> existing.current_path
            AND site_redirect_path_is_safe(existing.alternate_source)
            AND NOT EXISTS (
                SELECT 1
                FROM seo_sitemap_entries AS live
                WHERE live.entity_type = 'category'
                    AND seo_sitemap_category_visible(live.entity_id)
                    AND existing.alternate_source IN (
                        '/shop' || live.url_path,
                        CASE
                            WHEN right('/shop' || live.url_path, 7) = '/goods/'
                            THEN left('/shop' || live.url_path,
                                char_length('/shop' || live.url_path) - 7)
                            ELSE '/shop' || live.url_path || '/goods/'
                        END
                    )
            )
        ON CONFLICT (source_path) DO NOTHING
        """
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '3s'")
    op.execute("DROP TRIGGER site_redirect_sync_category_route_variant ON seo_sitemap_entries")
    op.execute("DROP FUNCTION site_redirect_sync_category_route_variant()")
