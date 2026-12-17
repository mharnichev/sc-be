"""Private PostgreSQL templates, owned by one pytest worker."""
import asyncio
from contextlib import AsyncExitStack, asynccontextmanager
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool


async def _create(admin, name, source, locale=""):
    async with admin.connect() as conn:
        await conn.execute(text(f'CREATE DATABASE "{name}" TEMPLATE "{source}"{locale}'))


async def _drop(admin, name):
    async with admin.connect() as conn:
        await conn.execute(text(f'DROP DATABASE "{name}"'))


@pytest.fixture(scope="session")
def postgres_copy():
    # Keep names, never live connections, across AnyIO event loops.
    templates = {}
    cleanup = AsyncExitStack()

    @asynccontextmanager
    async def clone(url, prefix, prepare, locale=""):
        if url.host not in {"localhost", "127.0.0.1", "::1", "postgres"} or "test" not in (url.database or ""):
            pytest.fail("A local PostgreSQL test database is required")
        key = (url, prefix, locale)
        if key not in templates:
            admin = create_async_engine(url, isolation_level="AUTOCOMMIT", poolclass=NullPool)
            cleanup.push_async_callback(admin.dispose)
            source = prefix + uuid4().hex
            await _create(admin, source, "template0", locale)
            cleanup.push_async_callback(_drop, admin, source)
            await prepare(url.set(database=source))
            templates[key] = admin, source
        admin, source = templates[key]
        name = prefix + uuid4().hex
        await _create(admin, name, source)
        try:
            yield url.set(database=name)
        finally:
            await _drop(admin, name)

    try:
        yield clone
    finally:
        asyncio.run(cleanup.aclose())


@pytest.fixture
def metadata_engine(postgres_copy):
    from app.core.database import Base

    @asynccontextmanager
    async def isolated_engine(url, prefix, **pool_options):
        def engine_for(target):
            return create_async_engine(target, **pool_options, connect_args={"server_settings": {"search_path": prefix}})

        async def prepare(target):
            engine = engine_for(target)
            try:
                async with engine.begin() as conn:
                    await conn.execute(text(f'CREATE SCHEMA "{prefix}"'))
                    await conn.run_sync(Base.metadata.create_all)
            finally:
                await engine.dispose()

        async with postgres_copy(url, prefix, prepare) as target:
            engine = engine_for(target)
            try:
                yield engine
            finally:
                await engine.dispose()

    return isolated_engine


@pytest.fixture
def metadata_sessions(metadata_engine):
    @asynccontextmanager
    async def sessions(url, prefix, **pool_options):
        async with metadata_engine(url, prefix, **pool_options) as engine:
            yield async_sessionmaker(engine, expire_on_commit=False)

    return sessions
