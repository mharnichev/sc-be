"""Allow a seller to close their verified expired POS invoice."""
from alembic import op
import sqlalchemy as sa

revision = "0189_pos_bound_expiry"
down_revision = "0188_catalog_attributes"
branch_labels = None
depends_on = None

BOUND = "EXISTS (SELECT 1 FROM master_mono_bindings WHERE order_id=sale.id)"
OWNER = ("EXISTS (SELECT 1 FROM master_mono_bindings b JOIN pos_checkout_intents i "
         "ON i.order_id=b.order_id WHERE b.order_id=sale.id AND b.create_request_id=q.id "
         "AND i.actor_id=NEW.actor_id AND b.operator_id=NEW.actor_id "
         "AND sale.created_by_user_id=NEW.actor_id)")
UNIT = """OR (SELECT count(*) FROM order_items WHERE order_id=sale.id)<>1
        OR NOT EXISTS (SELECT 1 FROM order_items WHERE order_id=sale.id AND quantity=1
          AND quantity_from_stock=1 AND quantity_to_order=0 AND quantity_received_for_order=0)"""
EDITS = {
    "validate_master_mono_expired_closure()": (
        ("a.is_active AND a.is_superuser)", f"a.is_active AND (a.is_superuser OR (a.can_record_sales AND a.can_accept_qr_payments AND {OWNER})))"),
        (f"OR {BOUND}", f"OR ({BOUND} AND NOT {OWNER})"),
        (UNIT, "OR (NOT " + BOUND + " AND (" + UNIT.removeprefix("OR ") + "))"
         " OR EXISTS (SELECT 1 FROM order_items WHERE order_id=sale.id AND (quantity<>quantity_from_stock OR quantity_to_order<>0 OR quantity_received_for_order<>0))"),
        ("IS DISTINCT FROM 1", "IS DISTINCT FROM (SELECT sum(quantity) FROM order_items WHERE order_id=sale.id)"),
        ("AND (CASE WHEN EXISTS", "AND (CASE WHEN EXISTS (SELECT 1 FROM master_mono_bindings WHERE order_id=sale.id)"
         " THEN ARRAY[(SELECT invoice_id::text FROM master_mono_bindings WHERE order_id=sale.id)] WHEN EXISTS"),
    ),
    "require_master_mono_expired_closure_complete()": (
        ("OR EXISTS (SELECT 1 FROM master_mono_bindings WHERE order_id=NEW.order_id)\n        OR (SELECT count(*) FROM inventory_movements",
         "OR (SELECT count(*) FROM inventory_movements"),
        ("AND movement_type::text='reservation_release')<>1",
         "AND movement_type::text='reservation_release')<>(SELECT count(*) FROM order_items WHERE order_id=NEW.order_id)"),
    ),
}


def upgrade():
    for signature, replacements in EDITS.items():
        definition = op.get_bind().scalar(sa.text("SELECT pg_get_functiondef(CAST(:signature AS regprocedure))"),
                                          {"signature": signature})
        for before, after in replacements:
            if definition.count(before) != 1:
                raise RuntimeError(f"Unexpected POS expiry guard: {signature}: {before}")
            definition = definition.replace(before, after)
        op.execute(definition)


def downgrade():
    # Durable audit can outlive the app version. Verify there are no new closure records.
    if op.get_bind().scalar(sa.text("""SELECT EXISTS (
        SELECT 1 FROM master_mono_expired_closures c
        JOIN master_mono_bindings b ON b.order_id=c.order_id
    )""")):
        raise RuntimeError("Cannot remove the guard supporting existing POS closure evidence")
    for signature, replacements in EDITS.items():
        definition = op.get_bind().scalar(sa.text("SELECT pg_get_functiondef(CAST(:signature AS regprocedure))"),
                                          {"signature": signature})
        for before, after in reversed(replacements):
            if definition.count(after) != 1:
                raise RuntimeError(f"Unexpected POS expiry guard: {signature}: {after}")
            definition = definition.replace(after, before, 1)
        op.execute(definition)
