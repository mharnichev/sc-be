from datetime import datetime
from hashlib import sha256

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


def _version(generation: int, stock_changed_at: datetime | None) -> str:
    return f"{generation}:{stock_changed_at.isoformat()}" if stock_changed_at else str(generation)


@public_router.get("/manifest", response_model=SitemapManifest, response_model_exclude_none=True)
async def shop_manifest(session: AsyncSession = Depends(get_db_session)) -> SitemapManifest:
    rows = (await session.execute(text(f"""
        WITH variant_states AS (
            SELECT bucket, max(changed_at) AS changed_at FROM ({_VARIANT_PUBLIC_STATE}) AS affected GROUP BY bucket
        )
        SELECT shard.entity_type, shard.bucket, shard.entry_count, shard.generation,
               GREATEST(shard.lastmod, stock.changed_at, variant_states.changed_at) AS lastmod,
               GREATEST(stock.changed_at, variant_states.changed_at) AS changed_at
        FROM seo_sitemap_shards AS shard
        LEFT JOIN variant_states ON shard.entity_type = 'product' AND shard.bucket = variant_states.bucket
        LEFT JOIN LATERAL (
            SELECT product.public_state_updated_at AS changed_at
            FROM products AS product
            WHERE shard.entity_type = 'product'
                AND ((product.id - 1) / 10000 + 1) = shard.bucket
                AND product.public_state_updated_at IS NOT NULL AND product.is_active AND product.is_indexable
                AND EXISTS (
                    SELECT 1 FROM seo_sitemap_entries AS entry
                    WHERE entry.entity_type = 'product' AND entry.entity_id = product.id AND entry.is_eligible
                )
            ORDER BY product.public_state_updated_at DESC
            LIMIT 1
        ) AS stock ON true
        WHERE shard.entry_count > 0
        ORDER BY shard.entity_type, shard.bucket
    """))).mappings()
    buckets = [
        SitemapBucket(
            entity_type=row["entity_type"],
            bucket=row["bucket"],
            count=row["entry_count"],
            version=_version(row["generation"], row["changed_at"]),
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
) -> SitemapSnapshot:
    # Read the generation and canonical entries from one statement snapshot.
    rows = (await session.execute(text(f"""
        WITH variant_states AS (
            SELECT entity_id, changed_at FROM ({_VARIANT_PUBLIC_STATE}) AS affected
            WHERE :entity_type = 'product' AND bucket = :bucket
        )
        SELECT shard.generation, shard.lastmod AS shard_lastmod, entry.url_path,
               GREATEST(entry.lastmod, product.public_state_updated_at, variant_states.changed_at) AS lastmod,
               entry.image_urls, GREATEST(product.public_state_updated_at, variant_states.changed_at) AS public_state_updated_at
        FROM seo_sitemap_shards AS shard
        LEFT JOIN seo_sitemap_entries AS entry
            ON entry.entity_type = shard.entity_type
            AND entry.bucket = shard.bucket
            AND entry.is_eligible
        LEFT JOIN products AS product ON entry.entity_type = 'product' AND product.id = entry.entity_id
            AND ((product.id - 1) / 10000 + 1) = :bucket
            AND product.public_state_updated_at IS NOT NULL AND product.is_active AND product.is_indexable
        LEFT JOIN variant_states ON entry.entity_type = 'product' AND variant_states.entity_id = entry.entity_id
        WHERE shard.entity_type = :entity_type AND shard.bucket = :bucket
        ORDER BY entry.entity_id
    """), {"entity_type": entity_type, "bucket": bucket})).mappings().all()
    stock_dates = [row["public_state_updated_at"] for row in rows if row["public_state_updated_at"] is not None]
    dates = stock_dates + ([rows[0]["shard_lastmod"]] if rows and rows[0]["shard_lastmod"] is not None else [])
    return SitemapSnapshot(
        version=_version(rows[0]["generation"], max(stock_dates, default=None)) if rows else "0",
        lastmod=max(dates, default=None),
        items=[
            SitemapEntry(url_path=row["url_path"], lastmod=row["lastmod"], image_urls=row["image_urls"] or None)
            for row in rows if row["url_path"] is not None
        ],
    )
