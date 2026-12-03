"""Extend shared admission and revoke disabled backoffice sessions."""

from alembic import op
import sqlalchemy as sa

revision = "0171_master_reg_hardening"
down_revision = "0170_master_registration"
branch_labels = None
depends_on = None

TABLE = "shop_ingress_admissions"
CONSTRAINT = "ck_shop_ingress_admissions_action"
ACTIONS = "'otp_send', 'otp_verify', 'checkout', 'feedback', 'review', 'profile', 'search', 'cart', 'reminder', 'reminder_email', 'balance_login'"
NEW_ACTIONS = "'backoffice_auth', 'master_register'"


def set_actions(actions: str) -> None:
    op.drop_constraint(op.f(CONSTRAINT), TABLE, type_="check")
    op.create_check_constraint(op.f(CONSTRAINT), TABLE, f"action IN ({actions})")


def upgrade() -> None:
    set_actions(f"{ACTIONS}, {NEW_ACTIONS}")
    op.create_index("ix_shop_ingress_action_time", TABLE, ["action", "admitted_at"])
    op.create_index("ix_admin_users_email_lower", "admin_users", [sa.text("lower(email)")])
    op.add_column("admin_users", sa.Column("session_version", sa.Integer(), server_default="0", nullable=False))
    op.execute("""
        CREATE FUNCTION revoke_disabled_admin_sessions() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            NEW.session_version := GREATEST(NEW.session_version, OLD.session_version + 1);
            RETURN NEW;
        END;
        $$
    """)
    op.execute("""
        CREATE TRIGGER revoke_disabled_admin_sessions BEFORE UPDATE OF is_active ON admin_users
        FOR EACH ROW WHEN (OLD.is_active AND NOT NEW.is_active)
        EXECUTE FUNCTION revoke_disabled_admin_sessions()
    """)


def downgrade() -> None:
    op.execute("DROP TRIGGER revoke_disabled_admin_sessions ON admin_users")
    op.execute("DROP FUNCTION revoke_disabled_admin_sessions()")
    op.drop_column("admin_users", "session_version")
    op.drop_index("ix_admin_users_email_lower", table_name="admin_users")
    op.drop_index("ix_shop_ingress_action_time", table_name=TABLE)
    op.execute(f"DELETE FROM {TABLE} WHERE action IN ({NEW_ACTIONS})")
    set_actions(ACTIONS)
