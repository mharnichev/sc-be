"""Store master invitations and profiles awaiting review."""

from alembic import op
import sqlalchemy as sa

revision = "0170_master_registration"
down_revision = "0169_barbershop_price_override"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "master_registrations",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("token_digest", sa.String(64), nullable=False, unique=True),
        sa.Column("email", sa.String(255), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("submitted_at", sa.DateTime(timezone=True)),
        sa.Column("approved_at", sa.DateTime(timezone=True)),
        sa.Column("profile", sa.JSON()),
        sa.Column("password_hash", sa.String(255)),
        sa.Column("photo", sa.LargeBinary()),
        sa.Column("photo_type", sa.String(32)),
        sa.Column("avatar", sa.LargeBinary()),
        sa.Column("avatar_type", sa.String(32)),
        sa.Column("master_id", sa.Integer(), sa.ForeignKey("masters.id", ondelete="SET NULL")),
    )


def downgrade() -> None:
    op.drop_table("master_registrations")
