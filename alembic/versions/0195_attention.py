"""Only new feedback and incidents enter the attention center."""
from alembic import op

revision = '0195_attention'
down_revision = '0194_shop_notice'
branch_labels = depends_on = None


def upgrade():
    op.execute("""CREATE TABLE admin_attention(
        id serial PRIMARY KEY, kind varchar(40) NOT NULL, entity_id integer NOT NULL,
        priority varchar(10) NOT NULL, created_at timestamptz NOT NULL DEFAULT now(),
        state varchar(10) NOT NULL, assigned_to integer, escalated boolean NOT NULL,
        UNIQUE(kind,entity_id))""")
    op.create_index('ix_attention_state', 'admin_attention', ['state', 'id'])
    op.execute("""CREATE TABLE admin_attention_read(
        read_at timestamptz NOT NULL DEFAULT now(), admin_id integer NOT NULL, event_id integer NOT NULL REFERENCES admin_attention ON DELETE CASCADE,
        PRIMARY KEY(admin_id,event_id))""")
    op.execute("""CREATE TABLE shop_feedback(
        id serial PRIMARY KEY, replay varchar(64) NOT NULL UNIQUE, digest varchar(64) NOT NULL,
        name varchar(80) NOT NULL, email varchar(254), phone varchar(32), topic varchar(16) NOT NULL,
        order_id integer, text text NOT NULL, reply text)""")
    op.execute("""CREATE TABLE shop_feedback_mail(
        id serial PRIMARY KEY, feedback_id integer NOT NULL REFERENCES shop_feedback,
        purpose varchar(10) NOT NULL, status varchar(10) NOT NULL,
        due timestamptz NOT NULL DEFAULT now(), attempts integer NOT NULL,
        UNIQUE(feedback_id,purpose))""")
    op.create_index('ix_feedback_due', 'shop_feedback_mail', ['status', 'due'])


def downgrade():
    from pathlib import Path
    from alembic.script import ScriptDirectory

    context = op.get_context()
    scripts = context.script or ScriptDirectory(str(Path(__file__).resolve().parents[1]))
    scripts.get_revision("0194_shop_notice").module.guard_notice_downgrade(context, revision)
    for table in ('shop_feedback_mail', 'shop_feedback', 'admin_attention_read', 'admin_attention'):
        op.drop_table(table)
