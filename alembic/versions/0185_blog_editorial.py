"""Add localized editorial articles for the public blog and backoffice editor."""

import sqlalchemy as sa
from alembic import op


revision = "0185_blog_editorial"
down_revision = "0184_shop_editorial"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '3s'")
    op.create_table(
        "blog_editorial_posts",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("slug", sa.String(length=160), nullable=False),
        sa.Column("status", sa.String(length=16), server_default="draft", nullable=False),
        sa.Column("is_noindex", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("title_uk", sa.String(length=255), nullable=False),
        sa.Column("title_en", sa.String(length=255), nullable=True),
        sa.Column("summary_uk", sa.Text(), nullable=True),
        sa.Column("summary_en", sa.Text(), nullable=True),
        sa.Column("body_uk", sa.Text(), nullable=True),
        sa.Column("body_en", sa.Text(), nullable=True),
        sa.Column("seo_title_uk", sa.String(length=255), nullable=True),
        sa.Column("seo_title_en", sa.String(length=255), nullable=True),
        sa.Column("seo_description_uk", sa.String(length=500), nullable=True),
        sa.Column("seo_description_en", sa.String(length=500), nullable=True),
        sa.Column("cover_url", sa.String(length=2048), nullable=True),
        sa.Column("cover_alt_uk", sa.String(length=500), nullable=True),
        sa.Column("cover_alt_en", sa.String(length=500), nullable=True),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("sitemap_updated_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("modified_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("slug", name="uq_blog_editorial_posts_slug"),
        sa.CheckConstraint("status IN ('draft', 'published')", name="ck_blog_editorial_posts_status"),
    )
    op.create_index(
        "ix_blog_editorial_posts_status_published",
        "blog_editorial_posts",
        ["status", "published_at"],
    )
    op.create_index(
        "ix_blog_editorial_posts_sitemap_updated",
        "blog_editorial_posts",
        ["sitemap_updated_at"],
        postgresql_where=sa.text("sitemap_updated_at IS NOT NULL"),
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '3s'")
    op.drop_index("ix_blog_editorial_posts_sitemap_updated", table_name="blog_editorial_posts")
    op.drop_index("ix_blog_editorial_posts_status_published", table_name="blog_editorial_posts")
    op.drop_table("blog_editorial_posts")
