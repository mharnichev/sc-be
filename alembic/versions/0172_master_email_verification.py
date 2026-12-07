"""Replace master invitations with verification of the applicant's email."""

from alembic import op
import sqlalchemy as sa

revision = "0172_master_email_verification"
down_revision = "0171_master_reg_hardening"
branch_labels = None
depends_on = None

TABLE = "master_registrations"


def upgrade() -> None:
    op.add_column(TABLE, sa.Column("verified_at", sa.DateTime(timezone=True)))
    op.add_column(TABLE, sa.Column("code_digest", sa.String(64)))
    op.add_column(TABLE, sa.Column("code_expires_at", sa.DateTime(timezone=True)))
    op.execute("UPDATE master_registrations SET verified_at = submitted_at WHERE submitted_at IS NOT NULL")
    op.create_index(
        "ix_master_registration_verified_email", TABLE, [sa.text("lower(email)")],
        postgresql_where=sa.text("verified_at IS NOT NULL AND submitted_at IS NOT NULL"),
    )
    op.create_index(
        "ix_master_registration_unverified_expiry", TABLE, ["expires_at"],
        postgresql_where=sa.text("verified_at IS NULL"),
    )


def downgrade() -> None:
    op.drop_index("ix_master_registration_unverified_expiry", table_name=TABLE)
    op.drop_index("ix_master_registration_verified_email", table_name=TABLE)
    op.execute("""
        DELETE FROM master_registrations
        WHERE code_expires_at IS NOT NULL AND (verified_at IS NULL OR submitted_at IS NULL)
    """)
    op.drop_column(TABLE, "code_expires_at")
    op.drop_column(TABLE, "code_digest")
    op.drop_column(TABLE, "verified_at")
