"""Add selected-facet and campaign landing pages for Shop.

Revision ID: 0184_shop_editorial
Revises: 0183_product_seo_state
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision = "0184_shop_editorial"
down_revision = "0183_product_seo_state"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("brands", sa.Column("seo_title_uk", sa.String(length=255), nullable=True))
    op.add_column("brands", sa.Column("seo_title_en", sa.String(length=255), nullable=True))
    op.add_column("brands", sa.Column("seo_description_uk", sa.String(length=500), nullable=True))
    op.add_column("brands", sa.Column("seo_description_en", sa.String(length=500), nullable=True))
    op.add_column("brands", sa.Column("is_indexable", sa.Boolean(), server_default=sa.true(), nullable=False))
    op.create_table(
        "shop_editorial_pages",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("page_kind", sa.String(length=16), nullable=False),
        sa.Column("slug", sa.String(length=120), nullable=False),
        sa.Column("title_uk", sa.String(length=255), nullable=False),
        sa.Column("title_en", sa.String(length=255), nullable=True),
        sa.Column("intro_uk", sa.Text(), nullable=False),
        sa.Column("intro_en", sa.Text(), nullable=True),
        sa.Column("content_uk", sa.Text(), nullable=False),
        sa.Column("content_en", sa.Text(), nullable=True),
        sa.Column("seo_title_uk", sa.String(length=255), nullable=True),
        sa.Column("seo_title_en", sa.String(length=255), nullable=True),
        sa.Column("seo_description_uk", sa.String(length=500), nullable=True),
        sa.Column("seo_description_en", sa.String(length=500), nullable=True),
        sa.Column(
            "filters_json",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column("publication_status", sa.String(length=16), server_default=sa.text("'draft'"), nullable=False),
        sa.Column("is_indexable", sa.Boolean(), server_default=sa.true(), nullable=False),
        sa.Column("publish_on", sa.Date(), nullable=True),
        sa.Column("starts_on", sa.Date(), nullable=True),
        sa.Column("ends_on", sa.Date(), nullable=True),
        sa.Column("keep_after_end", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("slug", name="uq_shop_editorial_pages_slug"),
        sa.CheckConstraint("page_kind IN ('facet', 'campaign')", name="shop_editorial_kind"),
        sa.CheckConstraint("publication_status IN ('draft', 'published')", name="shop_editorial_status"),
        sa.CheckConstraint("slug ~ '^[a-z0-9]+(-[a-z0-9]+)*$'", name="shop_editorial_slug_safe"),
        sa.CheckConstraint("ends_on IS NULL OR starts_on IS NULL OR ends_on >= starts_on", name="shop_editorial_date_order"),
        sa.CheckConstraint("jsonb_typeof(filters_json) = 'object'", name="shop_editorial_filters_object"),
    )
    op.create_index(
        "ix_shop_editorial_pages_status_updated",
        "shop_editorial_pages",
        ["publication_status", "updated_at"],
    )
    op.create_index(
        "ix_shop_editorial_pages_schedule",
        "shop_editorial_pages",
        ["publish_on", "starts_on", "ends_on"],
    )


def downgrade() -> None:
    op.drop_index("ix_shop_editorial_pages_schedule", table_name="shop_editorial_pages")
    op.drop_index("ix_shop_editorial_pages_status_updated", table_name="shop_editorial_pages")
    op.drop_table("shop_editorial_pages")
    op.drop_column("brands", "is_indexable")
    op.drop_column("brands", "seo_description_en")
    op.drop_column("brands", "seo_description_uk")
    op.drop_column("brands", "seo_title_en")
    op.drop_column("brands", "seo_title_uk")
