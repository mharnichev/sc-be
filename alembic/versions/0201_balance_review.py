"""Keep pre-launch sales out of cash until reviewed."""
import sqlalchemy as sa
from alembic import op

revision = "0201_balance_review"
down_revision = "0200_receipt_expenses"


def upgrade():
    op.execute("""
        CREATE TABLE balance_launch (
            singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
            started_at timestamptz NOT NULL DEFAULT now()
        )
    """)
    op.execute("INSERT INTO balance_launch DEFAULT VALUES")
    op.execute("""
        CREATE TABLE balance_bank_attempts (
            payment_id integer PRIMARY KEY REFERENCES order_payments(id),
            attempted_at timestamptz NOT NULL DEFAULT now()
        )
    """)
    op.execute("""
        CREATE TABLE balance_reviews (
            event_id uuid PRIMARY KEY,
            amount_minor bigint NOT NULL CHECK (amount_minor > 0),
            include boolean NOT NULL,
            actor_id integer NOT NULL,
            reviewed_at timestamptz NOT NULL DEFAULT now()
        )
    """)


def downgrade():
    if op.get_bind().scalar(sa.text("SELECT EXISTS (SELECT FROM balance_reviews)")):
        raise RuntimeError("Preserve balance review decisions before downgrade")
    op.execute("DROP TABLE IF EXISTS balance_bank_attempts")
    op.drop_table("balance_reviews")
    op.drop_table("balance_launch")
