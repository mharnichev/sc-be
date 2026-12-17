from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations


def test_catalog_copy_preserves_edits_and_prices():
    path = Path(__file__).parents[1] / "alembic/versions/0192_catalog_copy.py"
    spec = spec_from_file_location("catalog_copy", path)
    migration = module_from_spec(spec)
    spec.loader.exec_module(migration)
    with sa.create_engine("sqlite://").begin() as db:
        migration.op = Operations(MigrationContext.configure(db))
        db.exec_driver_sql("""CREATE TABLE products (
            slug TEXT PRIMARY KEY, description TEXT, description_en TEXT,
            short_description TEXT, short_description_en TEXT,
            updated_at TEXT, content_updated_at TEXT, price INTEGER DEFAULT 0
        )""")
        for slug, field, before, _ in migration.COPY:
            db.exec_driver_sql("INSERT OR IGNORE INTO products(slug) VALUES (?)", (slug,))
            db.exec_driver_sql(f"UPDATE products SET {field}=? WHERE slug=?", (before, slug))
        for slug in (*migration.CLAY_SLUGS, "depot-407"):
            db.exec_driver_sql("INSERT INTO products(slug,description,description_en) VALUES (?,?,?)",
                               (slug, migration.OLD, migration.OLD))

        def snapshot():
            return db.exec_driver_sql(
                "SELECT slug, description, description_en, short_description, short_description_en, price "
                "FROM products ORDER BY slug"
            ).all()

        original = snapshot()
        migration.upgrade()
        changed = snapshot()
        assert len(changed) == 10
        for row in changed:
            assert row.price == 0
            if row.slug in migration.CLAY_SLUGS:
                assert row.description == row.description_en == migration.NEW
            elif row.slug == "depot-407":
                assert row.description == row.description_en == migration.OLD
            else:
                assert row.short_description_en and "Test" not in row.short_description_en
        migration.upgrade()
        assert snapshot() == changed
        migration.downgrade()
        assert snapshot() == original
        db.exec_driver_sql("UPDATE products SET short_description_en='Edited'")
        migration.upgrade()
        assert all(row.short_description_en == "Edited" for row in snapshot())
