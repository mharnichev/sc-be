"""Bound browser session renewal by an absolute expiry."""

import sqlalchemy as sa
from alembic import op

revision = "0174_session_absolute_expiry"
down_revision = "0173_account_sessions"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "account_sessions",
        sa.Column("absolute_expires_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.execute("UPDATE account_sessions SET absolute_expires_at = expires_at")
    op.alter_column("account_sessions", "absolute_expires_at", nullable=False)
    op.create_check_constraint(
        op.f("ck_account_sessions_absolute_after_idle"),
        "account_sessions",
        "absolute_expires_at >= expires_at",
    )


def downgrade() -> None:
    op.drop_constraint(
        op.f("ck_account_sessions_absolute_after_idle"),
        "account_sessions",
        type_="check",
    )
    op.drop_column("account_sessions", "absolute_expires_at")
