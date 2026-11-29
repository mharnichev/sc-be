"""Store current supplier prices separately from receipt costs."""

from alembic import op
import sqlalchemy as sa

revision = "0168_supplier_purchase_price"
down_revision = "0167_product_usage"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("products", sa.Column("supplier_purchase_unit_cost", sa.Numeric(10, 2)))


def downgrade() -> None:
    op.drop_column("products", "supplier_purchase_unit_cost")
