"""Capture actual booking transitions, including set-based and customer edits."""
from alembic import op

revision = "0197_master_notice"
down_revision = "0196_shop_delivery"
branch_labels = depends_on = None


def upgrade():
    op.execute("""CREATE TABLE master_notices(
        id serial PRIMARY KEY, recipient_id integer NOT NULL REFERENCES admin_users(id) ON DELETE CASCADE,
        booking_id integer NOT NULL REFERENCES bookings(id) ON DELETE CASCADE,
        kind varchar(32) NOT NULL, read_at timestamptz,
        created_at timestamptz NOT NULL DEFAULT now())""")
    op.create_index("ix_master_notices_inbox", "master_notices", ["recipient_id", "id"])
    op.create_index("ix_master_notices_booking_id", "master_notices", ["booking_id"])
    op.execute("""CREATE FUNCTION sc_booking_notice() RETURNS trigger LANGUAGE plpgsql AS $$
    DECLARE action_kind text;
    BEGIN
      IF NEW.status = 'confirmed' THEN
        IF TG_OP = 'INSERT' OR OLD.status IS DISTINCT FROM NEW.status
            OR OLD.master_id IS DISTINCT FROM NEW.master_id
            OR OLD.redirected_from_master_id IS DISTINCT FROM NEW.redirected_from_master_id THEN
          action_kind := 'booking_confirmed';
        ELSIF OLD.start_at IS DISTINCT FROM NEW.start_at OR OLD.end_at IS DISTINCT FROM NEW.end_at THEN
          action_kind := 'booking_rescheduled';
        END IF;
      ELSIF TG_OP = 'UPDATE' AND NEW.status = 'cancelled' AND OLD.status = 'confirmed' THEN
        action_kind := 'booking_cancelled';
      END IF;
      IF action_kind IS NOT NULL AND NEW.end_at > now() THEN
        INSERT INTO master_notices(recipient_id,booking_id,kind)
        SELECT DISTINCT m.admin_user_id, NEW.id, action_kind FROM masters m
        WHERE m.id IN (NEW.master_id, NEW.redirected_from_master_id)
          AND m.is_active AND m.admin_user_id IS NOT NULL
          AND m.id::text IS DISTINCT FROM current_setting('sc.notice_actor', true)
          AND ((m.id = NEW.master_id AND (m.booking_redirect_master_id IS NULL
                 OR NEW.redirected_from_master_id IS NULL))
            OR (m.booking_redirect_master_id IS NOT NULL AND NEW.redirected_from_master_id = m.id));
      END IF;
      RETURN NEW;
    END $$""")
    op.execute("""CREATE TRIGGER booking_notice AFTER INSERT OR UPDATE OF status, start_at, end_at,
        master_id, redirected_from_master_id ON bookings FOR EACH ROW EXECUTE FUNCTION sc_booking_notice()""")


def downgrade():
    from pathlib import Path
    from alembic.script import ScriptDirectory

    context = op.get_context()
    scripts = context.script or ScriptDirectory(str(Path(__file__).resolve().parents[1]))
    scripts.get_revision("0194_shop_notice").module.guard_notice_downgrade(context, revision)
    op.execute("DROP TRIGGER booking_notice ON bookings")
    op.execute("DROP FUNCTION sc_booking_notice()")
    op.drop_table("master_notices")
