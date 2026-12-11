from __future__ import annotations

import re

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import bad_request, not_found
from app.models.category import Category
from app.models.product import Product


_CATEGORY_SLUG = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
_SHOP_ROOT_ROUTES = frozenset({
    "brands", "cabinet", "catalog", "checkout", "contacts", "delivery-payment",
    "editorial", "favorites", "general-balance", "mock-fiscal-documents", "payment",
    "products", "sale", "top", "tracking",
})


class CategoryService:
    async def create_category(self, session: AsyncSession, data: dict) -> Category:
        parent_id = data.get("parent_id")
        self._validate_slug(data["slug"], parent_id=parent_id)
        await self._lock_taxonomy(session)
        await self._validate_slug_uniqueness(session, slug=data["slug"])
        if parent_id is not None:
            await self._get_existing_category(session, parent_id)

        category = Category(**data)
        session.add(category)
        await session.commit()
        await session.refresh(category)
        return category

    async def update_category(self, session: AsyncSession, category: Category, data: dict) -> Category:
        await self._lock_taxonomy(session)
        current = await session.get(Category, category.id, populate_existing=True)
        if current is None:
            raise not_found("Category not found")
        category = current
        slug = data.get("slug", category.slug)
        parent_id = data.get("parent_id", category.parent_id)
        if slug != category.slug or parent_id != category.parent_id:
            self._validate_slug(slug, parent_id=parent_id)
        if slug != category.slug:
            await self._validate_slug_uniqueness(session, slug=slug, exclude_id=category.id)
        if parent_id != category.parent_id:
            if parent_id == category.id:
                raise bad_request("Category cannot be its own parent")
            if parent_id is not None:
                await self._get_existing_category(session, parent_id)
                await self._ensure_no_cycle(session, category_id=category.id, parent_id=parent_id)

        for key, value in data.items():
            setattr(category, key, value)

        await session.commit()
        await session.refresh(category)
        return category

    async def delete_category(self, session: AsyncSession, category: Category) -> None:
        await self._lock_taxonomy(session)
        children_count = (
            await session.execute(select(func.count()).select_from(Category).where(Category.parent_id == category.id))
        ).scalar_one()
        if children_count:
            raise bad_request("Category has child categories and cannot be deleted")

        products_count = (
            await session.execute(select(func.count()).select_from(Product).where(Product.category_id == category.id))
        ).scalar_one()
        if products_count:
            raise bad_request("Category has linked products and cannot be deleted")

        await session.delete(category)
        await session.commit()

    async def _lock_taxonomy(self, session: AsyncSession) -> None:
        # Competing writes validate slug and parent relationships on one committed tree.
        await session.execute(select(func.pg_advisory_xact_lock(func.hashtextextended("category-parent-write", 0))))

    def _validate_slug(self, slug: str | None, *, parent_id: int | None) -> None:
        if not slug or not _CATEGORY_SLUG.fullmatch(slug):
            raise bad_request("Category slug must use lowercase Latin letters, digits and hyphens")
        if slug == "goods" or (parent_id is None and slug in _SHOP_ROOT_ROUTES):
            raise bad_request("Category slug conflicts with a shop route")

    async def _validate_slug_uniqueness(
        self,
        session: AsyncSession,
        *,
        slug: str,
        exclude_id: int | None = None,
    ) -> None:
        stmt = select(Category).where(Category.slug == slug)
        if exclude_id is not None:
            stmt = stmt.where(Category.id != exclude_id)
        existing = (await session.execute(stmt)).scalar_one_or_none()
        if existing:
            raise bad_request("Category slug already exists")

    async def _get_existing_category(self, session: AsyncSession, category_id: int) -> Category:
        category = await session.get(Category, category_id)
        if not category:
            raise not_found("Parent category not found")
        return category

    async def _ensure_no_cycle(self, session: AsyncSession, *, category_id: int, parent_id: int) -> None:
        current_parent_id = parent_id
        visited: set[int] = set()
        while current_parent_id is not None:
            if current_parent_id == category_id or current_parent_id in visited:
                raise bad_request("Category parent relationship would create a cycle")
            visited.add(current_parent_id)
            parent = await session.get(Category, current_parent_id, populate_existing=True)
            if parent is None:
                break
            current_parent_id = parent.parent_id
