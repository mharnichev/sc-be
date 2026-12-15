from datetime import datetime
from hashlib import sha256
from typing import Literal

from fastapi import APIRouter, Depends, Path, Response
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db_session
from app.schemas.seo_sitemap import (
    RecentProductPage,
    SitemapBucket,
    SitemapEntityType,
    SitemapEntry,
    SitemapManifest,
    SitemapSnapshot,
)


public_router = APIRouter(prefix="/seo/sitemap/shop")

SitemapLocale = Literal["uk", "en"]

# Walk from translated roots once. Detached nodes and cycles cannot enter this tree.
# The same predicate drives counts and URLs. Stop at the first visible character
# instead of stripping every HTML tag from long product descriptions.
_EMPTY_HTML = "^(?:[[:space:]]|<[^>]*>|&nbsp;|&#160;|&#x0*a0;)*$"
_ENGLISH_ENTRIES = f"""
    WITH RECURSIVE translated(id) AS (
        SELECT id FROM categories WHERE parent_id IS NULL AND NULLIF(BTRIM(name_en), '') IS NOT NULL
        UNION ALL
        SELECT child.id FROM categories AS child JOIN translated ON child.parent_id = translated.id
        WHERE NULLIF(BTRIM(child.name_en), '') IS NOT NULL
    )
    SELECT entry.entity_type, entry.bucket, entry.entity_id
    FROM seo_sitemap_entries AS entry
    JOIN products AS product ON product.id = entry.entity_id
    WHERE entry.is_eligible AND entry.entity_type = 'product'
        AND product.is_active AND product.is_indexable AND NULLIF(BTRIM(product.name_en), '') IS NOT NULL
        AND (COALESCE(product.description_en, '') !~* '{_EMPTY_HTML}'
             OR COALESCE(product.description, '') ~* '{_EMPTY_HTML}')
        AND (COALESCE(product.short_description_en, '') !~* '{_EMPTY_HTML}'
             OR COALESCE(product.short_description, '') ~* '{_EMPTY_HTML}')
    UNION ALL
    SELECT entry.entity_type, entry.bucket, entry.entity_id
    FROM seo_sitemap_entries AS entry
    JOIN translated ON translated.id = entry.entity_id
    JOIN categories AS category ON category.id = entry.entity_id
    WHERE entry.is_eligible AND entry.entity_type = 'category'
        AND (NULLIF(BTRIM(category.description), '') IS NULL OR NULLIF(BTRIM(category.description_en), '') IS NOT NULL)
"""


# Grouped product pages show the availability of their other public variants.
_VARIANT_PUBLIC_STATE = """
    SELECT sibling_entry.entity_id, sibling_entry.bucket, changes.changed_at
    FROM (
        SELECT changed.variant_group_key, max(changed.public_state_updated_at) AS changed_at
        FROM products AS changed
        JOIN seo_sitemap_entries AS source_entry
            ON source_entry.entity_type = 'product' AND source_entry.entity_id = changed.id AND source_entry.is_eligible
        WHERE changed.variant_group_key IS NOT NULL AND changed.public_state_updated_at IS NOT NULL
            AND changed.is_active AND changed.is_indexable
        GROUP BY changed.variant_group_key
    ) AS changes
    JOIN products AS sibling ON sibling.variant_group_key = changes.variant_group_key
    JOIN seo_sitemap_entries AS sibling_entry
        ON sibling_entry.entity_type = 'product' AND sibling_entry.entity_id = sibling.id AND sibling_entry.is_eligible
"""


# Include changes to sibling URLs even when the most recent stock change belongs to another group.
_PRODUCT_STATES = f"""
    SELECT bucket, entity_id, max(changed_at) AS changed_at FROM (
        SELECT entry.bucket, entry.entity_id, product.public_state_updated_at AS changed_at
        FROM products AS product
        JOIN seo_sitemap_entries AS entry
            ON entry.entity_type = 'product' AND entry.entity_id = product.id AND entry.is_eligible
        WHERE product.public_state_updated_at IS NOT NULL AND product.is_active AND product.is_indexable
        UNION ALL
        {_VARIANT_PUBLIC_STATE}
    ) AS combined GROUP BY bucket, entity_id
"""
_STATE_SUMMARY = """
    SELECT bucket, max(changed_at) AS changed_at,
           encode(sha256(convert_to(string_agg(
               entity_id::text || '/' || extract(epoch from changed_at)::text, ',' ORDER BY entity_id
           ), 'UTF8')), 'hex') AS digest
    FROM product_states GROUP BY bucket
"""


def _version(generation: int, digest: str | None) -> str:
    return f"v2:{generation}:{digest or '-'}"


@public_router.get("/manifest", response_model=SitemapManifest, response_model_exclude_none=True)
async def shop_manifest(
    session: AsyncSession = Depends(get_db_session),
    locale: SitemapLocale = "uk",
) -> SitemapManifest:
    counts = ""
    count_column = "shard.entry_count"
    if locale == "en":
        counts = f"""
            JOIN (
                SELECT entity_type, bucket, count(*) AS entry_count
                FROM ({_ENGLISH_ENTRIES}) AS translated_entries
                GROUP BY entity_type, bucket
            ) AS translated_counts USING (entity_type, bucket)
        """
        count_column = "translated_counts.entry_count"
    rows = (await session.execute(text(f"""
        WITH product_states AS ({_PRODUCT_STATES}), summary AS ({_STATE_SUMMARY})
        SELECT shard.entity_type, shard.bucket, {count_column}, shard.generation,
               GREATEST(shard.lastmod, summary.changed_at) AS lastmod, summary.digest
        FROM seo_sitemap_shards AS shard
        {counts}
        LEFT JOIN summary ON shard.entity_type = 'product' AND shard.bucket = summary.bucket
        WHERE shard.entry_count > 0
        ORDER BY shard.entity_type, shard.bucket
    """))).mappings()
    buckets = [
        SitemapBucket(
            entity_type=row["entity_type"],
            bucket=row["bucket"],
            count=row["entry_count"],
            version=_version(row["generation"], row["digest"]),
            lastmod=row["lastmod"],
        )
        for row in rows
    ]
    manifest_state = "\n".join(
        f"{item.entity_type}:{item.bucket}:{item.count}:{item.version}" for item in buckets
    )
    return SitemapManifest(version=sha256(manifest_state.encode()).hexdigest(), items=buckets)


@public_router.get("/recent-products", response_model=list[RecentProductPage])
async def recent_product_pages(
    response: Response,
    session: AsyncSession = Depends(get_db_session),
) -> list[RecentProductPage]:
    # Inspect entry revisions only in shards changed in the warmup window. Stock
    # revisions use the existing per-shard partial index and never lock sitemap rows.
    rows = (await session.execute(text("""
        WITH product_shards AS (
            SELECT bucket, lastmod
            FROM seo_sitemap_shards
            WHERE entity_type = 'product' AND entry_count > 0
        ), changes AS (
            SELECT entry.url_path, entry.lastmod
            FROM product_shards AS shard
            JOIN seo_sitemap_entries AS entry
                ON entry.entity_type = 'product' AND entry.bucket = shard.bucket AND entry.is_eligible
            WHERE shard.lastmod >= now() - INTERVAL '5 minutes'
                AND entry.lastmod >= now() - INTERVAL '5 minutes'
            UNION ALL
            SELECT stock.url_path, stock.lastmod
            FROM product_shards AS shard
            CROSS JOIN LATERAL (
                SELECT entry.url_path, product.public_state_updated_at AS lastmod
                FROM products AS product
                JOIN seo_sitemap_entries AS entry
                    ON entry.entity_type = 'product' AND entry.entity_id = product.id AND entry.is_eligible
                WHERE ((product.id - 1) / 10000 + 1) = shard.bucket
                    AND product.is_active AND product.is_indexable
                    AND product.public_state_updated_at >= now() - INTERVAL '5 minutes'
                ORDER BY product.public_state_updated_at DESC
                LIMIT 32
            ) AS stock
        )
        SELECT url_path, max(lastmod) AS lastmod
        FROM changes
        GROUP BY url_path
        ORDER BY lastmod DESC, url_path
        LIMIT 32
    """))).mappings()
    response.headers["Cache-Control"] = "no-store"
    response.headers["X-Robots-Tag"] = "noindex"
    return [RecentProductPage(url_path=row["url_path"], lastmod=row["lastmod"]) for row in rows]


@public_router.get("/{entity_type}/{bucket}", response_model=SitemapSnapshot, response_model_exclude_none=True)
async def shop_shard(
    entity_type: SitemapEntityType,
    bucket: int = Path(ge=1, le=2_147_483_647),
    session: AsyncSession = Depends(get_db_session),
    locale: SitemapLocale = "uk",
) -> SitemapSnapshot:
    language_filter = ""
    if locale == "en":
        language_filter = f"""
            AND entry.entity_id IN (
                SELECT entity_id FROM ({_ENGLISH_ENTRIES}) AS translated_entries
                WHERE entity_type = :entity_type AND bucket = :bucket
            )
        """
    # Read the generation and canonical entries from one statement snapshot.
    rows = (await session.execute(text(f"""
        WITH product_states AS (
            SELECT * FROM ({_PRODUCT_STATES}) AS states
            WHERE :entity_type = 'product' AND bucket = :bucket
        ), summary AS ({_STATE_SUMMARY})
        SELECT shard.generation, shard.lastmod AS shard_lastmod, entry.url_path, summary.digest,
               GREATEST(entry.lastmod, product_states.changed_at) AS lastmod,
               entry.image_urls, summary.changed_at AS public_state_updated_at
        FROM seo_sitemap_shards AS shard
        LEFT JOIN seo_sitemap_entries AS entry
            ON entry.entity_type = shard.entity_type
            AND entry.bucket = shard.bucket
            AND entry.is_eligible
            {language_filter}
        LEFT JOIN product_states ON product_states.entity_id = entry.entity_id
        LEFT JOIN summary ON summary.bucket = shard.bucket
        WHERE shard.entity_type = :entity_type AND shard.bucket = :bucket
        ORDER BY entry.entity_id
    """), {"entity_type": entity_type, "bucket": bucket})).mappings().all()
    if not rows:
        return SitemapSnapshot(version="0", items=[])
    header = rows[0]
    dates = [value for value in (header["shard_lastmod"], header["public_state_updated_at"]) if value]
    return SitemapSnapshot(
        version=_version(header["generation"], header["digest"]),
        lastmod=max(dates, default=None),
        items=[
            SitemapEntry(url_path=row["url_path"], lastmod=row["lastmod"], image_urls=row["image_urls"] or None)
            for row in rows if row["url_path"] is not None
        ],
    )
