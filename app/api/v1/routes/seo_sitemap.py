from hashlib import sha256

from fastapi import APIRouter, Depends, Path
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db_session
from app.schemas.seo_sitemap import (
    SitemapBucket,
    SitemapEntityType,
    SitemapEntry,
    SitemapManifest,
    SitemapSnapshot,
)


public_router = APIRouter(prefix="/seo/sitemap/shop")


@public_router.get("/manifest", response_model=SitemapManifest, response_model_exclude_none=True)
async def shop_manifest(session: AsyncSession = Depends(get_db_session)) -> SitemapManifest:
    rows = (await session.execute(text("""
        SELECT entity_type, bucket, entry_count, generation, lastmod
        FROM seo_sitemap_shards
        WHERE entry_count > 0
        ORDER BY entity_type, bucket
    """))).mappings()
    buckets = [
        SitemapBucket(
            entity_type=row["entity_type"],
            bucket=row["bucket"],
            count=row["entry_count"],
            version=str(row["generation"]),
            lastmod=row["lastmod"],
        )
        for row in rows
    ]
    manifest_state = "\n".join(
        f"{item.entity_type}:{item.bucket}:{item.count}:{item.version}" for item in buckets
    )
    return SitemapManifest(version=sha256(manifest_state.encode()).hexdigest(), items=buckets)


@public_router.get("/{entity_type}/{bucket}", response_model=SitemapSnapshot, response_model_exclude_none=True)
async def shop_shard(
    entity_type: SitemapEntityType,
    bucket: int = Path(ge=1, le=2_147_483_647),
    session: AsyncSession = Depends(get_db_session),
) -> SitemapSnapshot:
    # Read the generation and canonical entries from one statement snapshot.
    rows = (await session.execute(text("""
        SELECT shard.generation, shard.lastmod AS shard_lastmod, entry.url_path, entry.lastmod, entry.image_urls
        FROM seo_sitemap_shards AS shard
        LEFT JOIN seo_sitemap_entries AS entry
            ON entry.entity_type = shard.entity_type
            AND entry.bucket = shard.bucket
            AND entry.is_eligible
        WHERE shard.entity_type = :entity_type AND shard.bucket = :bucket
        ORDER BY entry.entity_id
    """), {"entity_type": entity_type, "bucket": bucket})).mappings().all()
    return SitemapSnapshot(
        version=str(rows[0]["generation"]) if rows else "0",
        lastmod=rows[0]["shard_lastmod"] if rows else None,
        items=[
            SitemapEntry(url_path=row["url_path"], lastmod=row["lastmod"], image_urls=row["image_urls"] or None)
            for row in rows if row["url_path"] is not None
        ],
    )
