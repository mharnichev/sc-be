"""Store rotating, recoverable refresh credentials for browser access JWTs."""

import sqlalchemy as sa
from alembic import op

revision = "0175_browser_access_refresh"
down_revision = "0174_session_absolute_expiry"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Existing opaque sessions stay untouched. They cannot refresh into the new
    # JWT cookie pair, so users sign in again after rollout; carts are separate.
    op.add_column("account_sessions", sa.Column("family_id", sa.String(length=32), nullable=True))
    op.add_column("account_sessions", sa.Column("previous_token_hash", sa.String(length=64), nullable=True))
    op.add_column("account_sessions", sa.Column("refresh_request_id", sa.String(length=64), nullable=True))
    op.add_column("account_sessions", sa.Column("rotated_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("account_sessions", sa.Column("refresh_ciphertext", sa.Text(), nullable=True))
    op.create_index("ix_account_sessions_family_id", "account_sessions", ["family_id"], unique=True)
    op.create_index(
        "ix_account_sessions_previous_token_hash",
        "account_sessions",
        ["previous_token_hash"],
        unique=True,
    )
    op.create_check_constraint(
        op.f("ck_account_sessions_refresh_family"),
        "account_sessions",
        "(kind IN ('admin_browser', 'customer_browser') AND "
        "((family_id IS NULL AND refresh_ciphertext IS NULL) OR "
        "(family_id IS NOT NULL AND refresh_ciphertext IS NOT NULL))) OR "
        "(kind = 'admin_refresh' AND family_id IS NULL AND refresh_ciphertext IS NULL)",
    )
    op.execute("""
        CREATE FUNCTION bump_admin_browser_auth_version() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF NEW.hashed_password IS DISTINCT FROM OLD.hashed_password
                OR NEW.is_active IS DISTINCT FROM OLD.is_active
                OR NEW.is_superuser IS DISTINCT FROM OLD.is_superuser
                OR NEW.can_post_inventory IS DISTINCT FROM OLD.can_post_inventory
                OR NEW.can_accept_qr_payments IS DISTINCT FROM OLD.can_accept_qr_payments
                OR NEW.can_record_sales IS DISTINCT FROM OLD.can_record_sales
                OR NEW.can_manage_shipments IS DISTINCT FROM OLD.can_manage_shipments
                OR NEW.can_fiscalize_returns IS DISTINCT FROM OLD.can_fiscalize_returns
                OR NEW.can_fiscalize_sales IS DISTINCT FROM OLD.can_fiscalize_sales
                OR NEW.can_manage_fiscal_settings IS DISTINCT FROM OLD.can_manage_fiscal_settings THEN
                NEW.session_version := GREATEST(NEW.session_version, OLD.session_version + 1);
            END IF;
            RETURN NEW;
        END;
        $$
    """)
    op.execute("""
        CREATE TRIGGER bump_admin_browser_auth_version
        BEFORE UPDATE OF hashed_password, is_active, is_superuser,
            can_post_inventory, can_accept_qr_payments, can_record_sales,
            can_manage_shipments, can_fiscalize_returns, can_fiscalize_sales,
            can_manage_fiscal_settings
        ON admin_users
        FOR EACH ROW EXECUTE FUNCTION bump_admin_browser_auth_version()
    """)


def downgrade() -> None:
    op.execute("DROP TRIGGER bump_admin_browser_auth_version ON admin_users")
    op.execute("DROP FUNCTION bump_admin_browser_auth_version()")
    op.drop_constraint(op.f("ck_account_sessions_refresh_family"), "account_sessions", type_="check")
    op.drop_index("ix_account_sessions_previous_token_hash", table_name="account_sessions")
    op.drop_index("ix_account_sessions_family_id", table_name="account_sessions")
    op.drop_column("account_sessions", "refresh_ciphertext")
    op.drop_column("account_sessions", "rotated_at")
    op.drop_column("account_sessions", "refresh_request_id")
    op.drop_column("account_sessions", "previous_token_hash")
    op.drop_column("account_sessions", "family_id")
