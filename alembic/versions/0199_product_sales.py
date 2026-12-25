"""Bank observations and explicitly reconciled product expenses, in kopecks."""
from alembic import op
import sqlalchemy as sa

revision = "0199_product_sales"
down_revision = "0198_admin_telegram"


def upgrade():
    op.execute("""
        CREATE TABLE product_sales_bank (
            payment_id integer PRIMARY KEY REFERENCES order_payments(id),
            binding text NOT NULL,
            fee_minor bigint NOT NULL CHECK (fee_minor >= 0),
            refunds jsonb NOT NULL,
            checked_at timestamptz NOT NULL
        )
    """)
    op.execute("""
        CREATE TABLE product_sales_item_costs (
            order_item_id integer PRIMARY KEY REFERENCES order_items(id),
            direct_minor bigint CHECK (direct_minor >= 0),
            reward_exempt boolean NOT NULL DEFAULT false,
            evidence text NOT NULL CHECK (btrim(evidence) <> '')
        )
    """)
    op.execute("""
        CREATE TABLE product_sales_month_costs (
            period date PRIMARY KEY CHECK (extract(day from period) = 1),
            overhead_minor bigint NOT NULL CHECK (overhead_minor >= 0),
            taxes_minor bigint NOT NULL CHECK (taxes_minor >= 0),
            evidence text NOT NULL CHECK (btrim(evidence) <> '')
        )
    """)


def downgrade():
    op.execute("LOCK TABLE product_sales_month_costs, product_sales_item_costs, product_sales_bank IN ACCESS EXCLUSIVE MODE")
    if op.get_bind().scalar(sa.text("""
        SELECT EXISTS (SELECT 1 FROM product_sales_month_costs)
            OR EXISTS (SELECT 1 FROM product_sales_item_costs)
            OR EXISTS (SELECT 1 FROM product_sales_bank)
    """)):
        raise RuntimeError("Cannot discard reconciled product costs or bank observations")
    op.execute("DROP TABLE product_sales_month_costs, product_sales_item_costs, product_sales_bank")
