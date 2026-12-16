from __future__ import annotations

import asyncio

from asyncpg import PostgresError
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from fastapi import APIRouter, Depends, HTTPException, Response

from app.core.database import get_db_session

public_router = APIRouter()


@public_router.get("/health", status_code=200)
async def healthcheck(response: Response, session: AsyncSession = Depends(get_db_session)) -> dict[str, str]:
    response.headers["Cache-Control"] = "no-store"
    try:
        # Bound pool acquisition and SELECT together, before Docker's 5s deadline.
        async with asyncio.timeout(4):
            await session.execute(text("SELECT 1"))
    except (OSError, PostgresError, SQLAlchemyError) as exc:
        raise HTTPException(503, "Not ready", headers={"Cache-Control": "no-store"}) from exc
    return {"status": "ok"}
