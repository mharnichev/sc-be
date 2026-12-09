"""Add administrator MFA, emergency lock and delegated account management."""

import sqlalchemy as sa
from alembic import op

revision = "0176_admin_mfa_security"
down_revision = "0175_browser_access_refresh"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "account_sessions",
        sa.Column("mfa_verified", sa.Boolean(), server_default=sa.false(), nullable=False),
    )
    op.add_column("admin_users", sa.Column("security_locked_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column(
        "admin_users",
        sa.Column("can_manage_admin_users", sa.Boolean(), server_default=sa.false(), nullable=False),
    )
    op.add_column("admin_users", sa.Column("totp_required", sa.Boolean(), server_default=sa.false(), nullable=False))
    op.add_column("admin_users", sa.Column("totp_reenrollment_required", sa.Boolean(), server_default=sa.false(), nullable=False))
    op.add_column("admin_users", sa.Column("totp_secret_encrypted", sa.Text(), nullable=True))
    op.add_column("admin_users", sa.Column("totp_pending_secret_encrypted", sa.Text(), nullable=True))
    op.add_column("admin_users", sa.Column("totp_enabled_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("admin_users", sa.Column("totp_last_used_step", sa.BigInteger(), nullable=True))
    op.create_table(
        "admin_mfa_reset_codes",
        sa.Column("admin_id", sa.Integer(), sa.ForeignKey("admin_users.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("code_digest", sa.String(64), nullable=False),
        sa.Column("attempts", sa.Integer(), server_default="0", nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )
    op.create_table(
        "admin_mfa_recovery_codes",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("admin_id", sa.Integer(), sa.ForeignKey("admin_users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("code_digest", sa.String(64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("admin_id", "code_digest", name="uq_admin_mfa_recovery_code"),
    )
    op.create_index("ix_admin_mfa_recovery_codes_admin_id", "admin_mfa_recovery_codes", ["admin_id"])

    op.execute("DROP TRIGGER bump_admin_browser_auth_version ON admin_users")
    op.execute("DROP FUNCTION bump_admin_browser_auth_version()")
    _create_auth_version_trigger()


def downgrade() -> None:
    op.execute("DROP TRIGGER bump_admin_browser_auth_version ON admin_users")
    op.execute("DROP FUNCTION bump_admin_browser_auth_version()")
    op.drop_index("ix_admin_mfa_recovery_codes_admin_id", table_name="admin_mfa_recovery_codes")
    op.drop_table("admin_mfa_recovery_codes")
    op.drop_table("admin_mfa_reset_codes")
    op.drop_column("admin_users", "totp_enabled_at")
    op.drop_column("admin_users", "totp_last_used_step")
    op.drop_column("admin_users", "totp_pending_secret_encrypted")
    op.drop_column("admin_users", "totp_secret_encrypted")
    op.drop_column("admin_users", "totp_required")
    op.drop_column("admin_users", "totp_reenrollment_required")
    op.drop_column("admin_users", "can_manage_admin_users")
    op.drop_column("admin_users", "security_locked_at")
    op.drop_column("account_sessions", "mfa_verified")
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


def _create_auth_version_trigger() -> None:
    op.execute("""
        CREATE FUNCTION bump_admin_browser_auth_version() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF NEW.hashed_password IS DISTINCT FROM OLD.hashed_password
                OR NEW.is_active IS DISTINCT FROM OLD.is_active
                OR NEW.security_locked_at IS DISTINCT FROM OLD.security_locked_at
                OR NEW.is_superuser IS DISTINCT FROM OLD.is_superuser
                OR NEW.can_manage_admin_users IS DISTINCT FROM OLD.can_manage_admin_users
                OR NEW.totp_required IS DISTINCT FROM OLD.totp_required
                OR NEW.totp_reenrollment_required IS DISTINCT FROM OLD.totp_reenrollment_required
                OR NEW.can_post_inventory IS DISTINCT FROM OLD.can_post_inventory
                OR NEW.can_accept_qr_payments IS DISTINCT FROM OLD.can_accept_qr_payments
                OR NEW.can_record_sales IS DISTINCT FROM OLD.can_record_sales
                OR NEW.can_manage_shipments IS DISTINCT FROM OLD.can_manage_shipments
                OR NEW.can_fiscalize_returns IS DISTINCT FROM OLD.can_fiscalize_returns
                OR NEW.can_fiscalize_sales IS DISTINCT FROM OLD.can_fiscalize_sales
                OR NEW.can_manage_fiscal_settings IS DISTINCT FROM OLD.can_manage_fiscal_settings
                OR NEW.totp_secret_encrypted IS DISTINCT FROM OLD.totp_secret_encrypted
                OR NEW.totp_enabled_at IS DISTINCT FROM OLD.totp_enabled_at THEN
                NEW.session_version := GREATEST(NEW.session_version, OLD.session_version + 1);
            END IF;
            RETURN NEW;
        END;
        $$
    """)
    op.execute("""
        CREATE TRIGGER bump_admin_browser_auth_version
        BEFORE UPDATE OF hashed_password, is_active, security_locked_at,
            is_superuser, can_manage_admin_users, totp_required, totp_reenrollment_required, can_post_inventory,
            can_accept_qr_payments, can_record_sales, can_manage_shipments,
            can_fiscalize_returns, can_fiscalize_sales, can_manage_fiscal_settings,
            totp_secret_encrypted, totp_enabled_at
        ON admin_users
        FOR EACH ROW EXECUTE FUNCTION bump_admin_browser_auth_version()
    """)
