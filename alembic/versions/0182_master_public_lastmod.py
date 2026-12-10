"""Track changes to public master profiles independently of operational edits."""

import sqlalchemy as sa
from alembic import op


revision = "0182_master_public_lastmod"
down_revision = "0181_sitemap_shard_lastmod"
branch_labels = None
depends_on = None

PUBLIC_PROFILE_COLUMNS = (
    "full_name", "last_name", "first_name_en", "last_name_en", "description", "position",
    "photo_url", "photo_upload_id", "avatar_url", "avatar_upload_id", "show_on_master_block", "is_active",
)


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '3s'")
    op.add_column(
        "masters",
        sa.Column("public_content_updated_at", sa.DateTime(timezone=True), nullable=True),
    )
    old_profile = ", ".join(f"OLD.{column}" for column in PUBLIC_PROFILE_COLUMNS)
    new_profile = ", ".join(f"NEW.{column}" for column in PUBLIC_PROFILE_COLUMNS)
    profile_columns = ", ".join(PUBLIC_PROFILE_COLUMNS)
    op.execute(
        f"""
        CREATE FUNCTION touch_master_public_content() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP = 'INSERT' THEN
                NEW.public_content_updated_at := COALESCE(NEW.created_at, clock_timestamp());
            ELSIF ROW({old_profile}) IS DISTINCT FROM ROW({new_profile}) THEN
                NEW.public_content_updated_at := GREATEST(OLD.public_content_updated_at, clock_timestamp());
            END IF;
            RETURN NEW;
        END;
        $$
        """
    )
    op.execute(
        f"""
        CREATE TRIGGER touch_master_public_content
        BEFORE INSERT OR UPDATE OF {profile_columns} ON masters
        FOR EACH ROW EXECUTE FUNCTION touch_master_public_content()
        """
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '3s'")
    op.execute("DROP TRIGGER touch_master_public_content ON masters")
    op.execute("DROP FUNCTION touch_master_public_content()")
    op.drop_column("masters", "public_content_updated_at")
