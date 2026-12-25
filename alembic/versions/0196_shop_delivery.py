"""Forward-only transactional SMS and email admission. No backfill."""
from alembic import op
import sqlalchemy as sa

revision = "0196_shop_delivery"
down_revision = "0195_attention"
branch_labels = depends_on = None


def timestamps():
    return [sa.Column(k, sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now())
            for k in ("created_at", "updated_at")]


def upgrade():
    op.create_table("shop_sms_templates",
        sa.Column("kind", sa.String(32), primary_key=True),
        sa.Column("locale", sa.String(2), primary_key=True),
        sa.Column("version", sa.Integer, nullable=False),
        sa.Column("body", sa.Text, nullable=False), *timestamps())
    op.create_table("shop_deliveries",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("order_id", sa.Integer),
        sa.Column("kind", sa.String(32), nullable=False),
        sa.Column("channel", sa.String(8), nullable=False),
        sa.Column("locale", sa.String(2), nullable=False),
        sa.Column("version", sa.Integer, nullable=False),
        sa.Column("encrypted", sa.Text),
        sa.Column("due", sa.DateTime(timezone=True), nullable=False),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("attempts", sa.Integer, nullable=False),
        sa.Column("job_id", sa.String(36)), *timestamps())
    op.create_index("ix_shop_delivery_ready", "shop_deliveries", ["state", "due", "created_at"])
    op.create_index("ix_shop_deliveries_order_id", "shop_deliveries", ["order_id"])


def downgrade():
    from pathlib import Path
    from alembic.script import ScriptDirectory

    context = op.get_context()
    scripts = context.script or ScriptDirectory(str(Path(__file__).resolve().parents[1]))
    scripts.get_revision("0194_shop_notice").module.guard_notice_downgrade(context, revision)
    op.drop_table("shop_deliveries")
    op.drop_table("shop_sms_templates")
