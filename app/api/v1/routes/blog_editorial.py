from __future__ import annotations

import re
from datetime import UTC, datetime

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import Row, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db_session
from app.dependencies.auth import get_superuser
from app.models.blog_editorial import BlogEditorialPost
from app.models.site_redirect import SiteRedirect
from app.schemas.blog_editorial import (
    BlogEditorialBackofficePostPage,
    BlogEditorialPostBackofficeResponse,
    BlogEditorialPostCreate,
    BlogEditorialPostPage,
    BlogEditorialPostUpdate,
    BlogEditorialPublicPostListItem,
    BlogEditorialPublicPostResponse,
    BlogEditorialSitemapEntry,
    BlogEditorialSitemapLastmodResponse,
    BlogEditorialTranslations,
    EditorialLocale,
)
from app.services import site_redirects


public_router = APIRouter()
backoffice_router = APIRouter()

_MAX_PUBLIC_SITEMAP_ENTRIES = 50_000

_UKRAINIAN_TRANSLITERATION = str.maketrans({
    "а": "a", "б": "b", "в": "v", "г": "h", "ґ": "g", "д": "d", "е": "e", "є": "ye",
    "ж": "zh", "з": "z", "и": "y", "і": "i", "ї": "yi", "й": "y", "к": "k", "л": "l",
    "м": "m", "н": "n", "о": "o", "п": "p", "р": "r", "с": "s", "т": "t", "у": "u",
    "ф": "f", "х": "kh", "ц": "ts", "ч": "ch", "ш": "sh", "щ": "shch", "ь": "", "ю": "yu",
    "я": "ya", "ё": "yo", "э": "e", "ы": "y", "ъ": "", "ʼ": "", "’": "", "'": "",
})
_SLUG_PATTERN = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*\Z")
_STATIC_ARTICLE_SLUGS = frozenset({"history-of-idem-na-bukvy", "barbering-in-the-museum"})


def _slug_from_title(value: str) -> str:
    value = value.lower().translate(_UKRAINIAN_TRANSLITERATION)
    slug = re.sub(r"[^a-z0-9]+", "-", value).strip("-")
    if not slug or len(slug) > 160:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Title cannot produce a valid URL")
    return slug


def _normalize_explicit_slug(value: str) -> str:
    slug = value.strip().lower()
    if not _SLUG_PATTERN.fullmatch(slug):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Use lowercase Latin letters, numbers, and hyphens in the URL")
    return slug


async def _slug_is_taken(session: AsyncSession, slug: str, *, post_id: int | None = None) -> bool:
    post_query = select(BlogEditorialPost.id).where(BlogEditorialPost.slug == slug)
    if post_id is not None:
        post_query = post_query.where(BlogEditorialPost.id != post_id)
    if await session.scalar(post_query.limit(1)) is not None:
        return True
    source_path = f"/blog/posts/{slug}"
    return await session.scalar(
        select(SiteRedirect.id).where(SiteRedirect.source_path == source_path).limit(1)
    ) is not None


async def _unique_auto_slug(session: AsyncSession, title: str) -> str:
    base = _slug_from_title(title)
    suffix = 1
    while True:
        candidate = base if suffix == 1 else f"{base[:150]}-{suffix}"
        if candidate not in _STATIC_ARTICLE_SLUGS and not await _slug_is_taken(session, candidate):
            return candidate
        suffix += 1


async def _validate_requested_slug(
    session: AsyncSession,
    slug: str,
    *,
    post_id: int | None = None,
) -> str:
    normalized = _normalize_explicit_slug(slug)
    if normalized in _STATIC_ARTICLE_SLUGS:
        raise HTTPException(status.HTTP_409_CONFLICT, "This URL belongs to an existing blog article")
    if await _slug_is_taken(session, normalized, post_id=post_id):
        raise HTTPException(status.HTTP_409_CONFLICT, "This URL is already in use")
    return normalized


def _backoffice_response(post: BlogEditorialPost) -> BlogEditorialPostBackofficeResponse:
    return BlogEditorialPostBackofficeResponse(
        id=post.id,
        slug=post.slug,
        status=post.status,
        is_noindex=post.is_noindex,
        title=BlogEditorialTranslations(uk=post.title_uk, en=post.title_en),
        summary=BlogEditorialTranslations(uk=post.summary_uk, en=post.summary_en),
        body=BlogEditorialTranslations(uk=post.body_uk, en=post.body_en),
        seo_title=BlogEditorialTranslations(uk=post.seo_title_uk, en=post.seo_title_en),
        seo_description=BlogEditorialTranslations(uk=post.seo_description_uk, en=post.seo_description_en),
        cover_url=post.cover_url,
        cover_alt=BlogEditorialTranslations(uk=post.cover_alt_uk, en=post.cover_alt_en),
        published_at=post.published_at,
        modified_at=post.modified_at,
        created_at=post.created_at,
        updated_at=post.updated_at,
    )


def _localized(ukrainian: str | None, english: str | None, locale: EditorialLocale) -> str | None:
    return (ukrainian or english) if locale == "uk" else (english or ukrainian)


def _public_list_item(
    post: BlogEditorialPost | Row, locale: EditorialLocale, *, has_body_en: bool
) -> BlogEditorialPublicPostListItem:
    return BlogEditorialPublicPostListItem(
        has_english_translation=bool(post.title_en and post.summary_en and has_body_en),
        id=post.id,
        slug=post.slug,
        title=_localized(post.title_uk, post.title_en, locale) or post.title_uk,
        summary=_localized(post.summary_uk, post.summary_en, locale),
        cover_url=post.cover_url,
        cover_alt=_localized(post.cover_alt_uk, post.cover_alt_en, locale),
        published_at=post.published_at,
        modified_at=post.modified_at,
        is_noindex=post.is_noindex,
    )


def _public_detail(post: BlogEditorialPost, locale: EditorialLocale) -> BlogEditorialPublicPostResponse:
    summary = _localized(post.summary_uk, post.summary_en, locale)
    title = _localized(post.title_uk, post.title_en, locale) or post.title_uk
    return BlogEditorialPublicPostResponse(
        **_public_list_item(post, locale, has_body_en=bool(post.body_en)).model_dump(),
        body=_localized(post.body_uk, post.body_en, locale),
        seo_title=_localized(post.seo_title_uk, post.seo_title_en, locale) or title,
        seo_description=_localized(post.seo_description_uk, post.seo_description_en, locale) or summary,
    )


@public_router.get("/sitemap-lastmod", response_model=BlogEditorialSitemapLastmodResponse)
async def get_public_sitemap_lastmod(
    session: AsyncSession = Depends(get_db_session),
) -> BlogEditorialSitemapLastmodResponse:
    modified_at = await session.scalar(
        select(func.max(BlogEditorialPost.sitemap_updated_at)).where(BlogEditorialPost.sitemap_updated_at.is_not(None))
    )
    return BlogEditorialSitemapLastmodResponse(modified_at=modified_at)


@public_router.get("/sitemap-entries", response_model=list[BlogEditorialSitemapEntry])
async def list_public_sitemap_entries(
    locale: EditorialLocale = Query("uk"),
    session: AsyncSession = Depends(get_db_session),
) -> list[BlogEditorialSitemapEntry]:
    conditions = [
        BlogEditorialPost.status == "published",
        BlogEditorialPost.is_noindex.is_(False),
    ]
    if locale == "en":
        conditions.extend([
            func.trim(BlogEditorialPost.title_en) != "",
            func.trim(BlogEditorialPost.summary_en) != "",
            func.trim(BlogEditorialPost.body_en) != "",
        ])
    rows = (await session.execute(
        select(BlogEditorialPost.slug, BlogEditorialPost.modified_at)
        .where(*conditions)
        .order_by(BlogEditorialPost.published_at.desc(), BlogEditorialPost.id.desc())
        .limit(_MAX_PUBLIC_SITEMAP_ENTRIES + 1)
    )).mappings().all()
    if len(rows) > _MAX_PUBLIC_SITEMAP_ENTRIES:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "Sitemap contains too many blog posts",
        )
    return [
        BlogEditorialSitemapEntry(slug=row["slug"], modified_at=row["modified_at"])
        for row in rows
    ]


@public_router.get("/posts", response_model=BlogEditorialPostPage)
async def list_public_editorial_posts(
    locale: EditorialLocale = Query(default="uk"),
    indexable_only: bool = Query(default=False),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=100, ge=1, le=100),
    session: AsyncSession = Depends(get_db_session),
) -> BlogEditorialPostPage:
    conditions = [BlogEditorialPost.status == "published"]
    if indexable_only:
        conditions.append(BlogEditorialPost.is_noindex.is_(False))
    total = int(await session.scalar(select(func.count(BlogEditorialPost.id)).where(*conditions)) or 0)
    rows = (await session.execute(
        select(
            BlogEditorialPost.id,
            BlogEditorialPost.slug,
            BlogEditorialPost.title_uk,
            BlogEditorialPost.title_en,
            BlogEditorialPost.summary_uk,
            BlogEditorialPost.summary_en,
            # Empty translations are normalized to NULL on write. Keep article bodies out of the list.
            BlogEditorialPost.body_en.is_not(None).label("has_body_en"),
            BlogEditorialPost.cover_url,
            BlogEditorialPost.cover_alt_uk,
            BlogEditorialPost.cover_alt_en,
            BlogEditorialPost.published_at,
            BlogEditorialPost.modified_at,
            BlogEditorialPost.is_noindex,
        )
        .where(*conditions)
        .order_by(BlogEditorialPost.published_at.desc(), BlogEditorialPost.id.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
    )).all()
    return BlogEditorialPostPage(
        total=total,
        page=page,
        page_size=page_size,
        items=[_public_list_item(row, locale, has_body_en=row.has_body_en) for row in rows],
    )


@public_router.get("/posts/{slug}", response_model=BlogEditorialPublicPostResponse)
async def get_public_editorial_post(
    slug: str,
    locale: EditorialLocale = Query(default="uk"),
    session: AsyncSession = Depends(get_db_session),
) -> BlogEditorialPublicPostResponse:
    post = await session.scalar(select(BlogEditorialPost).where(
        BlogEditorialPost.slug == slug,
        BlogEditorialPost.status == "published",
    ))
    if post is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Blog article not found")
    return _public_detail(post, locale)


@backoffice_router.get("/posts", response_model=BlogEditorialBackofficePostPage)
async def list_editorial_posts(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=30, ge=1, le=100),
    post_status: str | None = Query(default=None, alias="status", pattern="^(draft|published)$"),
    search: str | None = Query(default=None, max_length=160),
    _: object = Depends(get_superuser),
    session: AsyncSession = Depends(get_db_session),
) -> BlogEditorialBackofficePostPage:
    conditions = []
    if post_status:
        conditions.append(BlogEditorialPost.status == post_status)
    if search and search.strip():
        pattern = f"%{search.strip()}%"
        conditions.append(or_(
            BlogEditorialPost.slug.ilike(pattern),
            BlogEditorialPost.title_uk.ilike(pattern),
            BlogEditorialPost.title_en.ilike(pattern),
        ))
    total = int(await session.scalar(select(func.count(BlogEditorialPost.id)).where(*conditions)) or 0)
    rows = (await session.scalars(
        select(BlogEditorialPost)
        .where(*conditions)
        .order_by(BlogEditorialPost.updated_at.desc(), BlogEditorialPost.id.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
    )).all()
    return BlogEditorialBackofficePostPage(
        total=total,
        page=page,
        page_size=page_size,
        items=[_backoffice_response(post) for post in rows],
    )


@backoffice_router.post("/posts", response_model=BlogEditorialPostBackofficeResponse, status_code=status.HTTP_201_CREATED)
async def create_editorial_post(
    payload: BlogEditorialPostCreate,
    _: object = Depends(get_superuser),
    session: AsyncSession = Depends(get_db_session),
) -> BlogEditorialPostBackofficeResponse:
    slug = await _unique_auto_slug(session, payload.title_uk) if payload.slug is None else await _validate_requested_slug(session, payload.slug)
    post = BlogEditorialPost(
        slug=slug,
        status="draft",
        **payload.model_dump(exclude={"slug"}),
    )
    session.add(post)
    try:
        await session.commit()
    except IntegrityError:
        await session.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, "This URL is already in use") from None
    await session.refresh(post)
    return _backoffice_response(post)


@backoffice_router.get("/posts/{post_id}", response_model=BlogEditorialPostBackofficeResponse)
async def get_editorial_post(
    post_id: int,
    _: object = Depends(get_superuser),
    session: AsyncSession = Depends(get_db_session),
) -> BlogEditorialPostBackofficeResponse:
    post = await session.get(BlogEditorialPost, post_id)
    if post is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Blog article not found")
    return _backoffice_response(post)


@backoffice_router.put("/posts/{post_id}", response_model=BlogEditorialPostBackofficeResponse)
async def update_editorial_post(
    post_id: int,
    payload: BlogEditorialPostUpdate,
    _: object = Depends(get_superuser),
    session: AsyncSession = Depends(get_db_session),
) -> BlogEditorialPostBackofficeResponse:
    post = await session.get(BlogEditorialPost, post_id)
    if post is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Blog article not found")

    old_slug = post.slug
    new_slug = old_slug
    if payload.slug:
        new_slug = _normalize_explicit_slug(payload.slug)
        if new_slug != old_slug:
            new_slug = await _validate_requested_slug(session, new_slug, post_id=post.id)

    values = payload.model_dump(exclude={"slug"})
    if post.status == "published" and not (payload.summary_uk and payload.body_uk):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Додайте короткий опис і текст статті українською")
    changed = new_slug != old_slug or any(getattr(post, key) != value for key, value in values.items())
    if changed:
        for key, value in values.items():
            setattr(post, key, value)
        post.slug = new_slug
        post.modified_at = datetime.now(UTC)
        if post.status == "published":
            post.sitemap_updated_at = post.modified_at
        if new_slug != old_slug and post.status == "published":
            await site_redirects.register_automatic_editorial_redirect(
                session,
                source_path=f"/blog/posts/{old_slug}",
                target_path=f"/blog/posts/{new_slug}",
            )
        try:
            await session.commit()
        except IntegrityError:
            await session.rollback()
            raise HTTPException(status.HTTP_409_CONFLICT, "This URL is already in use") from None
    await session.refresh(post)
    return _backoffice_response(post)


@backoffice_router.post("/posts/{post_id}/publish", response_model=BlogEditorialPostBackofficeResponse)
async def publish_editorial_post(
    post_id: int,
    _: object = Depends(get_superuser),
    session: AsyncSession = Depends(get_db_session),
) -> BlogEditorialPostBackofficeResponse:
    post = await session.get(BlogEditorialPost, post_id)
    if post is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Blog article not found")
    if post.status != "published":
        if not (post.summary_uk and post.body_uk):
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Додайте короткий опис і текст статті українською")
        now = datetime.now(UTC)
        post.status = "published"
        post.published_at = post.published_at or now
        post.modified_at = now
        post.sitemap_updated_at = now
        await session.commit()
    await session.refresh(post)
    return _backoffice_response(post)


@backoffice_router.post("/posts/{post_id}/unpublish", response_model=BlogEditorialPostBackofficeResponse)
async def unpublish_editorial_post(
    post_id: int,
    _: object = Depends(get_superuser),
    session: AsyncSession = Depends(get_db_session),
) -> BlogEditorialPostBackofficeResponse:
    post = await session.get(BlogEditorialPost, post_id)
    if post is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Blog article not found")
    if post.status != "draft":
        post.status = "draft"
        post.modified_at = datetime.now(UTC)
        post.sitemap_updated_at = post.modified_at
        await session.commit()
    await session.refresh(post)
    return _backoffice_response(post)
