"""PostgreSQL check for upgrading existing AccountSession rows from 0173."""
from __future__ import annotations

import importlib.util
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import create_async_engine

from tests.test_segments_integration import anyio_backend  # noqa: F401


def test_admin_mfa_stays_in_the_single_alembic_chain():
    root = Path(__file__).resolve().parents[1]
    config = Config(str(root / "alembic.ini"))
    config.set_main_option("script_location", str(root / "alembic"))
    script = ScriptDirectory.from_config(config)
    heads = script.get_heads()
    assert len(heads) == 1
    assert len(heads[0]) <= 32
    revision = script.get_revision("0176_admin_mfa_security")
    assert revision.down_revision == "0175_browser_access_refresh"
    assert len(revision.revision) <= 32
    assert revision.revision in {
        candidate.revision
        for candidate in script.iterate_revisions(heads[0], "0175_browser_access_refresh")
    }


@pytest.mark.anyio
async def test_0174_backfills_existing_browser_and_bearer_sessions():
    raw = os.environ.get("SEGMENTS_TEST_DATABASE_URL")
    if not raw:
        pytest.skip("Set SEGMENTS_TEST_DATABASE_URL to an isolated local PostgreSQL database")
    parsed = make_url(raw)
    if parsed.host not in {"localhost", "127.0.0.1", "::1"} or "test" not in (parsed.database or ""):
        pytest.fail("Migration test database must be local and have 'test' in its name")

    root = Path(__file__).resolve().parents[1]
    spec = importlib.util.spec_from_file_location(
        "account_session_absolute_expiry_migration",
        root / "alembic/versions/0174_account_session_absolute_expiry.py",
    )
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)

    schema = "account_session_migration_test_" + uuid4().hex
    admin = create_async_engine(raw)
    engine = create_async_engine(raw, connect_args={"server_settings": {"search_path": schema}})
    now = datetime.now(UTC)
    expires_at = now + timedelta(days=3)
    try:
        async with admin.begin() as connection:
            await connection.execute(text(f'CREATE SCHEMA "{schema}"'))
        async with engine.begin() as connection:
            await connection.execute(text("CREATE TABLE admin_users (id integer PRIMARY KEY)"))
            await connection.execute(text("CREATE TABLE customers (id integer PRIMARY KEY)"))
            await connection.execute(text("INSERT INTO admin_users (id) VALUES (1)"))
            await connection.execute(text("INSERT INTO customers (id) VALUES (1)"))
            await connection.execute(text(
                "CREATE TABLE account_sessions ("
                "token_hash varchar(64) PRIMARY KEY, kind varchar(24) NOT NULL, "
                "admin_id integer REFERENCES admin_users(id) ON DELETE CASCADE, "
                "customer_id integer REFERENCES customers(id) ON DELETE CASCADE, "
                "principal_version integer NOT NULL, expires_at timestamptz NOT NULL, "
                "CONSTRAINT ck_account_sessions_principal CHECK ("
                "(kind IN ('admin_browser', 'admin_refresh') AND admin_id IS NOT NULL AND customer_id IS NULL) OR "
                "(kind = 'customer_browser' AND admin_id IS NULL AND customer_id IS NOT NULL)))"
            ))
            await connection.execute(text(
                "INSERT INTO account_sessions "
                "(token_hash, kind, admin_id, principal_version, expires_at) "
                "VALUES (:hash, 'admin_refresh', 1, 0, :expires_at)"
            ), {"hash": "a" * 64, "expires_at": expires_at})
            await connection.execute(text(
                "INSERT INTO account_sessions "
                "(token_hash, kind, customer_id, principal_version, expires_at) "
                "VALUES (:hash, 'customer_browser', 1, 0, :expires_at)"
            ), {"hash": "b" * 64, "expires_at": expires_at})
            await connection.run_sync(lambda sync_connection: _run_migration(migration, sync_connection))
            with pytest.raises(IntegrityError):
                async with connection.begin_nested():
                    await connection.execute(text(
                        "UPDATE account_sessions SET expires_at = absolute_expires_at + interval '1 second' "
                        "WHERE kind = 'admin_refresh'"
                    ))
            rows = (await connection.execute(text(
                "SELECT kind, expires_at, absolute_expires_at FROM account_sessions ORDER BY kind"
            ))).all()
            assert [(kind, expiry, absolute_expiry) for kind, expiry, absolute_expiry in rows] == [
                ("admin_refresh", expires_at, expires_at),
                ("customer_browser", expires_at, expires_at),
            ]
    finally:
        await engine.dispose()
        async with admin.begin() as connection:
            await connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        await admin.dispose()


def _run_migration(migration, connection) -> None:
    with Operations.context(MigrationContext.configure(connection)):
        migration.upgrade()


@pytest.mark.anyio
async def test_0175_preserves_existing_sessions_and_bumps_admin_version_on_credential_changes():
    raw = os.environ.get("SEGMENTS_TEST_DATABASE_URL")
    if not raw:
        pytest.skip("Set SEGMENTS_TEST_DATABASE_URL to an isolated local PostgreSQL database")
    parsed = make_url(raw)
    if parsed.host not in {"localhost", "127.0.0.1", "::1"} or "test" not in (parsed.database or ""):
        pytest.fail("Migration test database must be local and have 'test' in its name")

    root = Path(__file__).resolve().parents[1]
    spec = importlib.util.spec_from_file_location(
        "browser_access_refresh_migration",
        root / "alembic/versions/0175_browser_access_refresh.py",
    )
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)

    schema = "browser_access_migration_test_" + uuid4().hex
    admin = create_async_engine(raw)
    engine = create_async_engine(raw, connect_args={"server_settings": {"search_path": schema}})
    expires_at = datetime.now(UTC) + timedelta(days=3)
    try:
        async with admin.begin() as connection:
            await connection.execute(text(f'CREATE SCHEMA "{schema}"'))
        async with engine.begin() as connection:
            await connection.execute(text(
                "CREATE TABLE admin_users ("
                "id integer PRIMARY KEY, hashed_password varchar(255) NOT NULL, "
                "is_active boolean NOT NULL DEFAULT true, session_version integer NOT NULL DEFAULT 0, "
                "is_superuser boolean NOT NULL DEFAULT false, can_post_inventory boolean NOT NULL DEFAULT false, "
                "can_accept_qr_payments boolean NOT NULL DEFAULT false, can_record_sales boolean NOT NULL DEFAULT false, "
                "can_manage_shipments boolean NOT NULL DEFAULT false, can_fiscalize_returns boolean NOT NULL DEFAULT false, "
                "can_fiscalize_sales boolean NOT NULL DEFAULT false, can_manage_fiscal_settings boolean NOT NULL DEFAULT false)"
            ))
            await connection.execute(text("CREATE TABLE customers (id integer PRIMARY KEY)"))
            await connection.execute(text(
                "CREATE TABLE account_sessions ("
                "token_hash varchar(64) PRIMARY KEY, kind varchar(24) NOT NULL, "
                "admin_id integer REFERENCES admin_users(id) ON DELETE CASCADE, "
                "customer_id integer REFERENCES customers(id) ON DELETE CASCADE, "
                "principal_version integer NOT NULL, expires_at timestamptz NOT NULL, "
                "absolute_expires_at timestamptz NOT NULL, "
                "CONSTRAINT ck_account_sessions_absolute_after_idle CHECK (absolute_expires_at >= expires_at), "
                "CONSTRAINT ck_account_sessions_principal CHECK ("
                "(kind IN ('admin_browser', 'admin_refresh') AND admin_id IS NOT NULL AND customer_id IS NULL) OR "
                "(kind = 'customer_browser' AND admin_id IS NULL AND customer_id IS NOT NULL)))"
            ))
            await connection.execute(text(
                "INSERT INTO admin_users (id, hashed_password) VALUES (1, 'old-hash')"
            ))
            await connection.execute(text("INSERT INTO customers (id) VALUES (1)"))
            await connection.execute(text(
                "INSERT INTO account_sessions (token_hash, kind, admin_id, customer_id, principal_version, expires_at, absolute_expires_at) "
                "VALUES ('a', 'admin_browser', 1, NULL, 0, :expires, :expires), "
                "('b', 'admin_refresh', 1, NULL, 0, :expires, :expires), "
                "('c', 'customer_browser', NULL, 1, 0, :expires, :expires)"
            ), {"expires": expires_at})
            await connection.run_sync(lambda sync_connection: _run_migration(migration, sync_connection))
            rows = (await connection.execute(text(
                "SELECT token_hash, family_id, refresh_ciphertext FROM account_sessions ORDER BY token_hash"
            ))).all()
            assert rows == [("a", None, None), ("b", None, None), ("c", None, None)]

            await connection.execute(text("UPDATE admin_users SET hashed_password = 'new-hash' WHERE id = 1"))
            version = await connection.scalar(text("SELECT session_version FROM admin_users WHERE id = 1"))
            assert version == 1
            await connection.execute(text("UPDATE admin_users SET can_record_sales = true WHERE id = 1"))
            version = await connection.scalar(text("SELECT session_version FROM admin_users WHERE id = 1"))
            assert version == 2
    finally:
        await engine.dispose()
        async with admin.begin() as connection:
            await connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        await admin.dispose()


@pytest.mark.anyio
async def test_0176_adds_mfa_storage_and_revokes_sessions_when_required_flag_changes():
    raw = os.environ.get("SEGMENTS_TEST_DATABASE_URL")
    if not raw:
        pytest.skip("Set SEGMENTS_TEST_DATABASE_URL to an isolated local PostgreSQL database")
    parsed = make_url(raw)
    if parsed.host not in {"localhost", "127.0.0.1", "::1"} or "test" not in (parsed.database or ""):
        pytest.fail("Migration test database must be local and have 'test' in its name")

    root = Path(__file__).resolve().parents[1]
    spec = importlib.util.spec_from_file_location(
        "admin_mfa_security_migration",
        root / "alembic/versions/0176_admin_mfa_and_security.py",
    )
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)

    schema = "admin_mfa_migration_test_" + uuid4().hex
    admin = create_async_engine(raw)
    engine = create_async_engine(raw, connect_args={"server_settings": {"search_path": schema}})
    try:
        async with admin.begin() as connection:
            await connection.execute(text(f'CREATE SCHEMA "{schema}"'))
        async with engine.begin() as connection:
            await connection.execute(text(
                "CREATE TABLE admin_users ("
                "id integer PRIMARY KEY, hashed_password varchar(255) NOT NULL, "
                "is_active boolean NOT NULL DEFAULT true, "
                "session_version integer NOT NULL DEFAULT 0, is_superuser boolean NOT NULL DEFAULT false, "
                "can_post_inventory boolean NOT NULL DEFAULT false, can_accept_qr_payments boolean NOT NULL DEFAULT false, "
                "can_record_sales boolean NOT NULL DEFAULT false, can_manage_shipments boolean NOT NULL DEFAULT false, "
                "can_fiscalize_returns boolean NOT NULL DEFAULT false, can_fiscalize_sales boolean NOT NULL DEFAULT false, "
                "can_manage_fiscal_settings boolean NOT NULL DEFAULT false)"
            ))
            await connection.execute(text(
                "CREATE TABLE account_sessions (token_hash varchar(64) PRIMARY KEY)"
            ))
            await connection.execute(text("INSERT INTO admin_users (id, hashed_password) VALUES (1, 'hash')"))
            await connection.execute(text("INSERT INTO account_sessions (token_hash) VALUES ('old-session')"))
            await connection.execute(text(
                "CREATE FUNCTION bump_admin_browser_auth_version() RETURNS trigger "
                "LANGUAGE plpgsql AS $$ BEGIN RETURN NEW; END $$"
            ))
            await connection.execute(text(
                "CREATE TRIGGER bump_admin_browser_auth_version BEFORE UPDATE ON admin_users "
                "FOR EACH ROW EXECUTE FUNCTION bump_admin_browser_auth_version()"
            ))
            await connection.run_sync(lambda sync_connection: _run_migration(migration, sync_connection))
            assert await connection.scalar(text("SELECT mfa_verified FROM account_sessions WHERE token_hash = 'old-session'")) is False
            await connection.execute(text("UPDATE admin_users SET totp_required = true WHERE id = 1"))
            assert await connection.scalar(text("SELECT session_version FROM admin_users WHERE id = 1")) == 1
    finally:
        await engine.dispose()
        async with admin.begin() as connection:
            await connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        await admin.dispose()
