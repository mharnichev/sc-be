from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db_session
from app.dependencies.auth import get_superuser
from app.models.shop_delivery import ShopTemplate
from app.services.shop_delivery import DEFAULTS, LOCALES, default_body, required, preview

router = APIRouter(dependencies=[Depends(get_superuser)])


class Draft(BaseModel):
    model_config = ConfigDict(extra="forbid")
    body: str = Field(min_length=1, max_length=480)
    unit_cost_uah: float | None = Field(default=None, ge=0, le=1000)


class Edit(Draft):
    version: int = Field(ge=0, le=2147483646)


class Preview(BaseModel):
    sample: str
    encoding: str
    segments: int
    units: int
    cost_uah: float | None


class Template(BaseModel):
    kind: str
    locale: str
    version: int
    body: str
    required: list[str]
    preview: Preview


def view(kind, locale, row, cost=None):
    body = row.body if row else default_body(kind, locale)
    return Template(kind=kind, locale=locale, version=row.version if row else 0, body=body,
                    required=required(kind), preview=preview(kind, locale, body, cost))


@router.get("/templates")
async def templates(response: Response, session: AsyncSession = Depends(get_db_session)) -> list[Template]:
    response.headers["Cache-Control"] = "no-store"
    rows = {(r.kind, r.locale): r for r in await session.scalars(select(ShopTemplate))}
    return [view(k, locale, rows.get((k, locale))) for k in DEFAULTS for locale in LOCALES]


@router.post("/templates/{kind}/{locale}/preview")
async def simulate(kind: str, locale: str, draft: Draft) -> Preview:
    return Preview(**preview(kind, locale, draft.body, draft.unit_cost_uah))


@router.put("/templates/{kind}/{locale}")
async def save(kind: str, locale: str, draft: Edit, session: AsyncSession = Depends(get_db_session)) -> Template:
    result = preview(kind, locale, draft.body, draft.unit_cost_uah)
    if draft.version:
        statement = update(ShopTemplate).where(ShopTemplate.kind == kind, ShopTemplate.locale == locale,
            ShopTemplate.version == draft.version).values(body=draft.body, version=draft.version + 1)
    else:
        statement = insert(ShopTemplate).values(kind=kind, locale=locale, body=draft.body, version=1).on_conflict_do_nothing()
    if await session.scalar(statement.returning(ShopTemplate.version)) is None:
        raise HTTPException(409, "Template version changed")
    await session.commit()
    return Template(kind=kind, locale=locale, version=draft.version + 1, body=draft.body,
                    required=required(kind), preview=result)
