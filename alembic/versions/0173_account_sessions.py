"""Store revocable browser sessions and single-use backoffice API refresh sessions."""

import sqlalchemy as sa
from alembic import op

revision = "0173_account_sessions"
down_revision = "0172_master_email_verification"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "account_sessions",
        sa.Column("token_hash", sa.String(64), primary_key=True),
        sa.Column("kind", sa.String(24), nullable=False),
        sa.Column("admin_id", sa.Integer, sa.ForeignKey("admin_users.id", ondelete="CASCADE")),
        sa.Column("customer_id", sa.Integer, sa.ForeignKey("customers.id", ondelete="CASCADE")),
        sa.Column("principal_version", sa.Integer, nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "(kind IN ('admin_browser', 'admin_refresh') AND admin_id IS NOT NULL "
            "AND customer_id IS NULL AND principal_version IS NOT NULL) OR "
            "(kind = 'customer_browser' AND admin_id IS NULL AND customer_id IS NOT NULL "
            "AND principal_version IS NOT NULL)",
            name=op.f("ck_account_sessions_principal"),
        ),
    )
    op.create_index("ix_account_sessions_admin_id", "account_sessions", ["admin_id"])
    op.create_index("ix_account_sessions_customer_id", "account_sessions", ["customer_id"])
    op.create_index("ix_account_sessions_expires_at", "account_sessions", ["expires_at"])


def downgrade() -> None:
    op.drop_table("account_sessions")
