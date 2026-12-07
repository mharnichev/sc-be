"""Store the optional manual barbershop sale price."""

from alembic import op
import sqlalchemy as sa

revision = "0169_barbershop_price_override"
down_revision = "0168_supplier_purchase_price"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("products", sa.Column(
        "barbershop_price_override", sa.Numeric(10, 2),
        sa.CheckConstraint("barbershop_price_override > 0", name="products_barbershop_override_positive"),
    ))


def downgrade() -> None:
    op.drop_column("products", "barbershop_price_override")
