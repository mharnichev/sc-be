"""Track each catalogue sitemap's modification time with its generation."""

import sqlalchemy as sa
from alembic import op


revision = "0181_sitemap_shard_lastmod"
down_revision = "0180_site_redirect_registry"
branch_labels = None
depends_on = None


def _replace_bucket_writer(*, track_lastmod: bool) -> None:
    lastmod_column = ", lastmod" if track_lastmod else ""
    lastmod_value = ", clock_timestamp()" if track_lastmod else ""
    lastmod_update = ", lastmod = GREATEST(seo_sitemap_shards.lastmod, EXCLUDED.lastmod)" if track_lastmod else ""
    op.execute(
        f"""
        CREATE OR REPLACE FUNCTION seo_sitemap_bump_bucket(
            p_entity_type varchar, p_bucket integer, p_delta integer
        ) RETURNS void
        LANGUAGE plpgsql AS $$
        BEGIN
            INSERT INTO seo_sitemap_shards(entity_type, bucket, entry_count, generation{lastmod_column})
            VALUES (p_entity_type, p_bucket, GREATEST(p_delta, 0), 1{lastmod_value})
            ON CONFLICT (entity_type, bucket) DO UPDATE
            SET entry_count = seo_sitemap_shards.entry_count + p_delta,
                generation = seo_sitemap_shards.generation + 1{lastmod_update};
        END;
        $$
        """
    )


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '3s'")
    # Migration time is not the last modification time of an existing sitemap.
    op.add_column(
        "seo_sitemap_shards",
        sa.Column("lastmod", sa.DateTime(timezone=True), nullable=True),
    )
    _replace_bucket_writer(track_lastmod=True)


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '3s'")
    _replace_bucket_writer(track_lastmod=False)
    op.drop_column("seo_sitemap_shards", "lastmod")
