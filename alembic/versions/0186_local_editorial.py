"""Add managed local editorial pages.

Revision ID: 0186_local_editorial
Revises: 0185_blog_editorial
Create Date: 2026-12-11
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision = "0186_local_editorial"
down_revision = "0185_blog_editorial"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "local_editorial_locations",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("slug", sa.String(length=120), nullable=False),
        sa.Column("public_path", sa.String(length=255), nullable=False),
        sa.Column("name_uk", sa.String(length=255), nullable=False),
        sa.Column("name_en", sa.String(length=255), nullable=False),
        sa.Column("city_uk", sa.String(length=120), nullable=False),
        sa.Column("city_en", sa.String(length=120), nullable=False),
        sa.Column("address_uk", sa.String(length=500), nullable=False),
        sa.Column("address_en", sa.String(length=500), nullable=False),
        sa.Column("phone", sa.String(length=40), nullable=False),
        sa.Column("opening_hours", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("map_url", sa.Text(), nullable=False),
        sa.Column("photo_url", sa.Text(), nullable=True),
        sa.Column("photo_alt_uk", sa.String(length=255), nullable=True),
        sa.Column("photo_alt_en", sa.String(length=255), nullable=True),
        sa.Column("seo_title_uk", sa.String(length=255), nullable=True),
        sa.Column("seo_title_en", sa.String(length=255), nullable=True),
        sa.Column("seo_description_uk", sa.String(length=500), nullable=True),
        sa.Column("seo_description_en", sa.String(length=500), nullable=True),
        sa.Column("social_title_uk", sa.String(length=255), nullable=True),
        sa.Column("social_title_en", sa.String(length=255), nullable=True),
        sa.Column("social_description_uk", sa.String(length=500), nullable=True),
        sa.Column("social_description_en", sa.String(length=500), nullable=True),
        sa.Column("social_image_url", sa.Text(), nullable=True),
        sa.Column("is_published", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("is_indexable", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column("content_updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("slug", name="uq_local_editorial_locations_slug"),
        sa.UniqueConstraint("public_path", name="uq_local_editorial_locations_public_path"),
    )

    location_table = sa.table(
        "local_editorial_locations",
        sa.column("slug", sa.String()),
        sa.column("public_path", sa.String()),
        sa.column("name_uk", sa.String()),
        sa.column("name_en", sa.String()),
        sa.column("city_uk", sa.String()),
        sa.column("city_en", sa.String()),
        sa.column("address_uk", sa.String()),
        sa.column("address_en", sa.String()),
        sa.column("phone", sa.String()),
        sa.column("opening_hours", postgresql.JSONB()),
        sa.column("map_url", sa.Text()),
        sa.column("photo_url", sa.Text()),
        sa.column("photo_alt_uk", sa.String()),
        sa.column("photo_alt_en", sa.String()),
        sa.column("is_published", sa.Boolean()),
        sa.column("is_indexable", sa.Boolean()),
    )
    op.bulk_insert(
        location_table,
        [
            {
                "slug": "odesa",
                "public_path": "/barbershop-odesa",
                "name_uk": "Soul Cuts — барбершоп в Одесі",
                "name_en": "Soul Cuts Barbershop in Odesa",
                "city_uk": "Одеса",
                "city_en": "Odesa",
                "address_uk": "вулиця Канатна, 6, Одеса",
                "address_en": "Kanatna St, 6, Odesa",
                "phone": "+380636995730",
                "opening_hours": [
                    {"day_of_week": [1, 2, 3, 4, 5, 6, 7], "opens": "09:30", "closes": "20:00"}
                ],
                "map_url": "https://maps.app.goo.gl/h9AqbjAoWUksTRw96",
                "photo_url": "/videos/hero/soulcuts-poster.webp",
                "photo_alt_uk": "Барбер за роботою в Soul Cuts",
                "photo_alt_en": "Barber at work at Soul Cuts",
                "is_published": True,
                "is_indexable": True,
            }
        ],
    )

    op.create_table(
        "local_editorial_seo_overrides",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("target_type", sa.String(length=24), nullable=False),
        sa.Column("target_id", sa.Integer(), nullable=False),
        sa.Column("seo_title_uk", sa.String(length=255), nullable=True),
        sa.Column("seo_title_en", sa.String(length=255), nullable=True),
        sa.Column("seo_description_uk", sa.String(length=500), nullable=True),
        sa.Column("seo_description_en", sa.String(length=500), nullable=True),
        sa.Column("social_title_uk", sa.String(length=255), nullable=True),
        sa.Column("social_title_en", sa.String(length=255), nullable=True),
        sa.Column("social_description_uk", sa.String(length=500), nullable=True),
        sa.Column("social_description_en", sa.String(length=500), nullable=True),
        sa.Column("social_image_url", sa.Text(), nullable=True),
        sa.Column("is_indexable", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column("content_updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("target_type", "target_id", name="uq_local_editorial_seo_target"),
        sa.CheckConstraint("target_type IN ('master', 'base_service')", name="ck_local_editorial_seo_target_type"),
    )


def downgrade() -> None:
    op.drop_table("local_editorial_seo_overrides")
    op.drop_table("local_editorial_locations")
