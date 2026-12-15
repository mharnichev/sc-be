from collections.abc import Iterable
from datetime import datetime
from itertools import islice

from sqlalchemy import Table, bindparam, func
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.ext.asyncio import AsyncSession

_CACHE_BATCH_SIZE = 2_000


async def write_popularity_cache(
    session: AsyncSession,
    table: Table,
    rows: Iterable[dict[str, object]],
    *,
    calculated_at: str,
    now: datetime,
) -> None:
    """Write one row per id, leaving the transaction to the refresh job."""
    iterator = iter(rows)
    batch = list(islice(iterator, _CACHE_BATCH_SIZE))
    if not batch:
        return

    fields = tuple(batch[0])
    values = {calculated_at: now, "updated_at": table.c.updated_at}
    postgres = session.get_bind().dialect.name == "postgresql"
    if postgres:
        # Explicit array types also handle batches where every rank is NULL.
        source = func.unnest(*(
            bindparam(f"cache_{name}", type_=ARRAY(table.c[name].type))
            for name in fields
        )).table_valued(*fields).render_derived()
        condition = table.c.id == source.c.id
        values.update({name: source.c[name] for name in fields if name != "id"})
    else:
        condition = table.c.id == bindparam("cache_id")
        values.update({name: bindparam(f"cache_{name}") for name in fields if name != "id"})

    statement = table.update().where(condition).values(values)
    while batch:
        if postgres:
            await session.execute(statement, {
                f"cache_{name}": [row[name] for row in batch] for name in fields
            })
        else:
            await session.execute(statement, [
                {f"cache_{name}": row[name] for name in fields} for row in batch
            ])
        batch = list(islice(iterator, _CACHE_BATCH_SIZE))
