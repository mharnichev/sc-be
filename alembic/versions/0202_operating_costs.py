"""Owner funding, scheduled bills and immutable seller/rate at POS handover."""
from alembic import op
import sqlalchemy as sa

revision = '0202_operating_costs'
down_revision = '0201_balance_review'


def upgrade():
    op.execute("ALTER TABLE shop_balance_entries ADD COLUMN capital boolean NOT NULL DEFAULT false")
    op.execute("ALTER TABLE order_shipments ADD COLUMN sender_delivery_minor bigint")
    op.execute("""CREATE TABLE balance_plans (
        id serial PRIMARY KEY, label varchar(120) NOT NULL, first_due date NOT NULL,
        annual boolean NOT NULL, currency varchar(3) NOT NULL, expected_minor bigint,
        stopped_from date, actor_id integer)""")
    op.execute("""CREATE UNIQUE INDEX balance_active_label ON balance_plans(lower(label))
                  WHERE stopped_from IS NULL""")
    op.execute("""INSERT INTO balance_plans (label,first_due,annual,currency,expected_minor) VALUES
        ('Hetzner · CPX42, IPv4, Object Storage', '2027-01-10', false,'EUR',3248),
        ('HOSTiQ · HQ10', '2027-01-18', false,'UAH',35282),
        ('Домен soulcuts.com.ua', '2027-05-18', true,'UAH',71300),
        ('Checkbox', '2027-01-01', false,'UAH',NULL)""")
    op.execute("""CREATE TABLE balance_costs (
        source_key varchar(150) PRIMARY KEY, label varchar(255) NOT NULL, paid_on date NOT NULL,
        amount_minor bigint NOT NULL CHECK (amount_minor BETWEEN 1 AND 999999999999),
        order_id integer REFERENCES orders(id), actor_id integer NOT NULL,
        recorded_at timestamptz NOT NULL DEFAULT now())""")
    op.execute("""CREATE TABLE balance_reward_rate (
        id boolean PRIMARY KEY DEFAULT true CHECK (id), rate_bps integer CHECK (rate_bps BETWEEN 0 AND 10000),
        actor_id integer NOT NULL)""")
    op.execute("INSERT INTO balance_reward_rate(rate_bps,actor_id) VALUES (1000,0)")
    op.execute("""CREATE TABLE balance_sellers (
        order_id integer PRIMARY KEY REFERENCES orders(id), master_id integer NOT NULL,
        master_name varchar(255) NOT NULL, rate_bps integer NOT NULL)""")
    op.execute("""CREATE FUNCTION capture_balance_seller() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
          IF NOT NEW.simulation THEN
            INSERT INTO balance_sellers
            SELECT o.id,m.id,m.full_name,coalesce((SELECT rate_bps FROM master_reward_policy WHERE id=1), r.rate_bps)
            FROM orders o JOIN admin_users a ON a.id=o.created_by_user_id
            JOIN masters m ON m.admin_user_id=a.id CROSS JOIN balance_reward_rate r
            WHERE o.id=NEW.order_id AND o.channel='backoffice_pos' AND NOT o.simulation
              AND a.is_active AND NOT a.is_superuser AND m.is_active AND r.rate_bps IS NOT NULL
            ON CONFLICT DO NOTHING;
          END IF;
          RETURN NEW;
        END $$""")
    op.execute("""CREATE TRIGGER capture_balance_seller AFTER INSERT ON order_handovers
        FOR EACH ROW EXECUTE FUNCTION capture_balance_seller()""")


def downgrade():
    if op.get_bind().scalar(sa.text("""SELECT EXISTS(SELECT FROM balance_costs)
        OR EXISTS(SELECT FROM balance_sellers) OR EXISTS(SELECT FROM balance_reward_rate WHERE actor_id<>0)
        OR EXISTS(SELECT FROM balance_plans WHERE actor_id IS NOT NULL OR stopped_from IS NOT NULL)
        OR EXISTS(SELECT FROM shop_balance_entries WHERE capital)
        OR EXISTS(SELECT FROM order_shipments WHERE sender_delivery_minor IS NOT NULL)""")):
        raise RuntimeError('Cannot discard recorded financial data')
    op.execute('DROP TRIGGER capture_balance_seller ON order_handovers')
    op.execute('DROP FUNCTION capture_balance_seller()')
    for name in ('balance_sellers', 'balance_reward_rate', 'balance_costs', 'balance_plans'):
        op.drop_table(name)
    op.drop_column('order_shipments', 'sender_delivery_minor')
    op.drop_column('shop_balance_entries', 'capital')
