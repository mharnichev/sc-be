"""Opt-in private administrator chat and per-order dispatch ownership."""
from alembic import op

revision = "0198_admin_telegram"
down_revision = "0197_master_notice"
branch_labels = depends_on = None


def upgrade():
    op.execute("""CREATE TABLE admin_telegram (
        admin_id integer PRIMARY KEY REFERENCES admin_users(id) ON DELETE CASCADE,
        chat bigint CHECK(chat > 0), generation uuid NOT NULL,
        new_orders boolean NOT NULL DEFAULT false CHECK(NOT new_orders OR chat IS NOT NULL),
        issued_version integer NOT NULL, nonce bytea UNIQUE, browser bytea, candidate bigint CHECK(candidate > 0),
        challenge bytea, failures integer NOT NULL DEFAULT 0, expires_at timestamptz,
        CHECK(chat IS NULL OR (nonce IS NULL AND candidate IS NULL)))""")
    op.execute("""CREATE TABLE admin_telegram_orders (
        id bigserial PRIMARY KEY, event_id integer NOT NULL REFERENCES admin_attention(id) ON DELETE CASCADE,
        chat bigint NOT NULL CHECK(chat > 0), recipients jsonb NOT NULL, body text NOT NULL,
        state text NOT NULL DEFAULT 'pending', attempts integer NOT NULL DEFAULT 0,
        created_at timestamptz NOT NULL DEFAULT now(), due timestamptz NOT NULL DEFAULT now(),
        UNIQUE(event_id, chat))""")
    op.execute("""CREATE INDEX ix_admin_telegram_due ON admin_telegram_orders(due)
        WHERE state IN ('pending','sending')""")


def downgrade():
    from pathlib import Path
    from alembic.script import ScriptDirectory

    context = op.get_context()
    scripts = context.script or ScriptDirectory(str(Path(__file__).resolve().parents[1]))
    scripts.get_revision("0194_shop_notice").module.guard_notice_downgrade(context, revision)
    op.drop_table("admin_telegram_orders")
    op.drop_table("admin_telegram")
