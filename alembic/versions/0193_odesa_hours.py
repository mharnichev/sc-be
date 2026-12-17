"""Extend the original Odesa opening hours and remember which row changed."""

from alembic import op

revision = "0193_odesa_hours"
down_revision = "0192_catalog_copy"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Keep the snapshot until downgrade. An already extended schedule must
    # never be rolled back by this revision.
    op.execute("""
        CREATE TABLE odesa_hours_backup_0193 (
            location_id integer PRIMARY KEY,
            created_at timestamptz NOT NULL,
            opening_hours jsonb NOT NULL
        )
    """)
    op.execute("""
        INSERT INTO odesa_hours_backup_0193 (location_id, created_at, opening_hours)
        SELECT id, created_at, opening_hours
        FROM local_editorial_locations
        WHERE slug = 'odesa'
          AND opening_hours = '[{"day_of_week":[1,2,3,4,5,6,7],"opens":"09:30","closes":"20:00"}]'::jsonb
        FOR UPDATE
    """)
    op.execute("""
        UPDATE local_editorial_locations AS location
        SET opening_hours = jsonb_set(original.opening_hours, '{0,closes}', '"21:00"'),
            content_updated_at = now(), updated_at = now()
        FROM odesa_hours_backup_0193 AS original
        WHERE location.id = original.location_id
    """)


def downgrade() -> None:
    op.execute("""
        UPDATE local_editorial_locations AS location
        SET opening_hours = original.opening_hours,
            content_updated_at = now(), updated_at = now()
        FROM odesa_hours_backup_0193 AS original
        WHERE location.id = original.location_id
          AND location.created_at = original.created_at
          AND location.slug = 'odesa'
          AND location.opening_hours = jsonb_set(original.opening_hours, '{0,closes}', '"21:00"')
    """)
    op.execute("DROP TABLE odesa_hours_backup_0193")
