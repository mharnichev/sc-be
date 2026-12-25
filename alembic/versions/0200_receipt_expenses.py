"""Link a paid receipt to a single journal expense and retain opening cost."""
import sqlalchemy as sa
from alembic import op

revision = "0200_receipt_expenses"
down_revision = "0199_product_sales"


def upgrade():
    op.add_column("inventory_receipts", sa.Column("record_payment", sa.Boolean(), nullable=False, server_default=sa.false()))
    op.add_column("products", sa.Column("opening_purchase_unit_cost", sa.Numeric(10, 2)))
    op.add_column("shop_balance_entries", sa.Column("receipt_id", sa.Integer(),
                  sa.ForeignKey("inventory_receipts.id", ondelete="RESTRICT")))
    op.create_unique_constraint("uq_shop_balance_receipt", "shop_balance_entries", ["receipt_id"])


def downgrade():
    op.execute("LOCK TABLE inventory_receipts, products, shop_balance_entries IN ACCESS EXCLUSIVE MODE")
    if op.get_bind().scalar(sa.text("""
        SELECT EXISTS (SELECT 1 FROM inventory_receipts WHERE record_payment)
            OR EXISTS (SELECT 1 FROM products WHERE opening_purchase_unit_cost IS NOT NULL)
            OR EXISTS (SELECT 1 FROM shop_balance_entries WHERE receipt_id IS NOT NULL)
    """)):
        raise RuntimeError("Cannot discard linked payments or opening costs")
    op.drop_column("shop_balance_entries", "receipt_id")
    op.drop_column("products", "opening_purchase_unit_cost")
    op.drop_column("inventory_receipts", "record_payment")
