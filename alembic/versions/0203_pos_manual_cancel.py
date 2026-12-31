"""Separate administrator attestation from bank-proven invoice expiry."""
from alembic import op
import sqlalchemy as sa

revision = "0203_pos_manual_cancel"
down_revision = "0202_operating_costs"


# Reuse the exact existing owner, movement and history checks for both ledgers.
def guards(reverse=False):
    for name in ("guard_master_mono_owner", "protect_master_dispatch_stock",
                 "require_master_live_handover", "protect_master_mono_closed_movements"):
        source = op.get_bind().scalar(sa.text("SELECT pg_get_functiondef(CAST(:name AS regprocedure))"),
                                      {"name": name + "()"})
        old, new = "FROM master_mono_expired_closures", "FROM pos_stock_closures"
        if reverse:
            old, new = new, old
        if source.count(old) != 1:
            raise RuntimeError(f"Unexpected POS guard: {name}")
        op.execute(source.replace(old, new))


def upgrade():
    op.execute("""
    CREATE TABLE pos_manual_cancellations (
      order_id integer PRIMARY KEY REFERENCES orders(id),
      request_id integer UNIQUE NOT NULL REFERENCES master_mono_create_requests(id),
      actor_id integer NOT NULL REFERENCES admin_users(id),
      expected_revision integer NOT NULL,
      reason varchar(500) NOT NULL CHECK (length(btrim(reason)) BETWEEN 3 AND 500),
      reconciled boolean NOT NULL CHECK (reconciled),
      created_at timestamptz NOT NULL DEFAULT clock_timestamp()
    );
    CREATE VIEW pos_stock_closures AS
      SELECT order_id, actor_id, expected_revision FROM master_mono_expired_closures
      UNION ALL SELECT order_id, actor_id, expected_revision FROM pos_manual_cancellations;

    CREATE FUNCTION pos_manual_cancel_allowed(oid integer) RETURNS boolean LANGUAGE sql STABLE AS $$
      SELECT EXISTS (
        SELECT 1 FROM orders o JOIN pos_checkout_intents p ON p.order_id=o.id
          JOIN master_mono_create_requests q ON q.order_id=o.id
        WHERE o.id=oid AND p.kind='quick' AND o.channel='backoffice_pos' AND NOT o.simulation
          AND o.status::text IN ('pending','confirmed') AND q.operator_id=o.created_by_user_id
          AND q.amount_minor=o.total_amount*100 AND q.created_at <= now()-interval '24 hours'
          AND NOT EXISTS (SELECT FROM master_mono_bindings WHERE order_id=oid)
          AND NOT EXISTS (SELECT FROM master_mono_create_candidates WHERE request_id=q.id)
          AND NOT EXISTS (SELECT FROM master_mono_candidate_conflicts WHERE request_id=q.id)
          AND NOT EXISTS (SELECT FROM master_mono_candidate_expiries WHERE request_id=q.id)
          AND NOT EXISTS (SELECT FROM order_intents WHERE order_id=oid
            AND response_json->'dispatch_failure'->>'invoice_candidate' IS NOT NULL)
          AND NOT EXISTS (SELECT FROM master_mono_observations WHERE order_id=oid)
          AND NOT EXISTS (SELECT FROM master_mono_payments WHERE order_id=oid)
          AND NOT EXISTS (SELECT FROM master_mono_receipts WHERE order_id=oid)
          AND NOT EXISTS (SELECT FROM master_mono_refunds WHERE order_id=oid)
          AND NOT EXISTS (SELECT FROM order_payments WHERE order_id=oid)
          AND NOT EXISTS (SELECT FROM order_handovers WHERE order_id=oid)
          AND NOT EXISTS (SELECT FROM order_shipments WHERE order_id=oid)
          AND NOT EXISTS (SELECT FROM qr_payment_attempts WHERE order_id=oid)
          AND NOT EXISTS (SELECT FROM fiscal_documents WHERE order_id=oid)
          AND NOT EXISTS (SELECT FROM pos_stock_closures WHERE order_id=oid)
          AND NOT EXISTS (SELECT FROM inventory_movements WHERE order_id=oid AND movement_type::text='reservation_release')
          AND (SELECT count(*) FROM order_items WHERE order_id=oid)=1
          AND EXISTS (SELECT FROM order_items i WHERE i.order_id=oid AND i.quantity=1
            AND i.quantity_from_stock=1 AND i.quantity_received_for_order=0 AND i.quantity_to_order=0
            AND (SELECT sum(m.reserved_delta) FROM inventory_movements m
              WHERE m.order_id=oid AND m.product_id=i.product_id AND m.order_item_id=i.id)=1)
      )
    $$;
    CREATE FUNCTION validate_pos_manual_cancel() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
      PERFORM 1 FROM orders WHERE id=NEW.order_id AND revision=NEW.expected_revision FOR UPDATE;
      IF NOT FOUND OR NOT pos_manual_cancel_allowed(NEW.order_id)
        OR NOT EXISTS (SELECT FROM admin_users WHERE id=NEW.actor_id AND is_active AND is_superuser)
        OR NOT EXISTS (SELECT FROM master_mono_create_requests WHERE order_id=NEW.order_id AND id=NEW.request_id)
      THEN RAISE EXCEPTION 'Manual cancellation is not available'; END IF;
      RETURN NEW;
    END $$;
    CREATE TRIGGER validate_pos_manual_cancel BEFORE INSERT ON pos_manual_cancellations
      FOR EACH ROW EXECUTE FUNCTION validate_pos_manual_cancel();
    CREATE TRIGGER immutable_pos_manual_cancel BEFORE UPDATE OR DELETE ON pos_manual_cancellations
      FOR EACH ROW EXECUTE FUNCTION prevent_sales_fact_mutation();
    CREATE FUNCTION require_pos_manual_cancel() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
      IF NOT EXISTS (SELECT FROM orders WHERE id=NEW.order_id AND status::text='cancelled' AND revision=NEW.expected_revision+1)
        OR EXISTS (SELECT FROM master_mono_bindings WHERE order_id=NEW.order_id)
        OR (SELECT count(*) FROM inventory_movements WHERE order_id=NEW.order_id AND movement_type::text='reservation_release')<>1
        OR (SELECT sum(reserved_delta) FROM inventory_movements WHERE order_id=NEW.order_id) IS DISTINCT FROM 0
      THEN RAISE EXCEPTION 'Cancellation requires atomic release'; END IF;
      RETURN NEW;
    END $$;
    CREATE CONSTRAINT TRIGGER require_pos_manual_cancel AFTER INSERT ON pos_manual_cancellations
      DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION require_pos_manual_cancel();
    """)
    guards()


def downgrade():
    op.execute("LOCK TABLE pos_manual_cancellations IN ACCESS EXCLUSIVE MODE")
    if op.get_bind().scalar(sa.text("SELECT EXISTS (SELECT FROM pos_manual_cancellations)")):
        raise RuntimeError("Cannot remove manual cancellation history")
    guards(reverse=True)
    op.execute("""
    DROP FUNCTION pos_manual_cancel_allowed(integer);
    DROP VIEW pos_stock_closures;
    DROP TABLE pos_manual_cancellations;
    DROP FUNCTION validate_pos_manual_cancel();
    DROP FUNCTION require_pos_manual_cancel();
    """)
