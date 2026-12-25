"""No backfill. Only a newly committed Shop checkout can enrol an order."""
from itertools import islice

from alembic import op
import sqlalchemy as sa

revision = "0194_shop_notice"
down_revision = "0193_odesa_hours"
branch_labels = depends_on = None


def upgrade():
    op.create_table("shop_status_links",
        sa.Column("order_id", sa.Integer, sa.ForeignKey("orders.id"), primary_key=True),
        sa.Column("digest", sa.LargeBinary, unique=True, nullable=False),
        sa.Column("sealed", sa.LargeBinary, nullable=False),
        sa.Column("locale", sa.String(2), nullable=False),
        sa.Column("payment_confirmed", sa.Boolean, nullable=False),
        sa.Column("receipt_available", sa.Boolean, nullable=False),
        sa.Column("refund_confirmed", sa.Boolean, nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True))
    op.create_index("ix_shop_status_links_expires_at", "shop_status_links", ["expires_at"])



# The entire requested notice range must be empty before its first DROP.
# Lock out inserts until the surrounding Alembic transaction ends.
_TABLES = {
    "0194_shop_notice": ("shop_status_links",),
    "0195_attention": ("admin_attention_read", "admin_attention", "shop_feedback_mail", "shop_feedback"),
    "0196_shop_delivery": ("shop_sms_templates", "shop_deliveries"),
    "0197_master_notice": ("master_notices",),
    "0198_admin_telegram": ("admin_telegram_orders", "admin_telegram"),
}


def guard_notice_downgrade(context, current):
    if context.as_sql or context.dialect.name != "postgresql" or not context.impl.transactional_ddl:
        raise RuntimeError("Notice downgrade requires an online PostgreSQL transaction")
    bind = context.bind
    if (not bind.in_transaction() or bind.get_execution_options().get("isolation_level") == "AUTOCOMMIT"
            or getattr(bind.connection.driver_connection, "autocommit", False)
            or bind.exec_driver_sql("SHOW transaction_isolation").scalar_one() != "read committed"):
        raise RuntimeError("Notice downgrade requires a READ COMMITTED transaction")

    revisions = [current]
    target = context.opts.get("destination_rev")
    if target and context.script is not None:
        # Resolve relative destinations only once, before the first step.
        plan = context.opts.get("_notice_downgrade_plan")
        if plan is None:
            if target.startswith("-") and target[1:].isdigit():
                steps = islice(context.script.iterate_revisions(current, "base"), int(target[1:]))
            else:
                steps = context.script.iterate_revisions(current, target)
            plan = tuple(step.revision for step in steps)
            context.opts["_notice_downgrade_plan"] = plan
        if current not in plan:
            raise RuntimeError("Cannot determine notice downgrade range")
        revisions = plan[plan.index(current):]
    tables = [table for rev in revisions for table in _TABLES.get(rev, ())]
    if not tables:
        raise RuntimeError("Unknown notice migration")
    locks = (["bookings"] if "master_notices" in tables else []) + tables
    bind.exec_driver_sql("LOCK TABLE " + ", ".join(locks) + " IN ACCESS EXCLUSIVE MODE NOWAIT")
    for table in tables:
        if bind.exec_driver_sql(f"SELECT EXISTS (SELECT FROM {table})").scalar_one():
            raise RuntimeError(f"Notice downgrade refused: {table} contains data. Keep schema and roll back runtime only.")


def downgrade():
    guard_notice_downgrade(op.get_context(), revision)
    op.drop_table("shop_status_links")
