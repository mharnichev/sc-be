"""Serialize provider polls across short transactions on one PostgreSQL session."""
from contextlib import asynccontextmanager

from sqlalchemy import func, select


@asynccontextmanager
async def poll_lease(session_factory, *key: int):
    # Use the existing one- or two-integer lock namespace so older workers
    # using transaction locks cannot run a second poll during deployment.
    async with session_factory.kw["bind"].connect() as connection:
        try:
            acquired = await connection.scalar(select(func.pg_try_advisory_lock(*key)))
            if not acquired:
                yield None
                return
            await connection.commit()
            async with session_factory(bind=connection) as session:
                yield session
            if not await connection.scalar(select(func.pg_advisory_unlock(*key))):
                raise RuntimeError("Provider poll lease lost")
            await connection.commit()
        except BaseException:
            # Even acquisition may have reached PostgreSQL before cancellation.
            # Do not pool a connection with uncertain session lock ownership.
            await connection.invalidate()
            raise
