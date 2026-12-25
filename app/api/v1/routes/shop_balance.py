from datetime import UTC, date, datetime
from typing import Annotated, Literal
from uuid import UUID
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_serializer, field_validator
from sqlalchemy import Date, case, cast, delete, func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db_session
from app.dependencies.auth import get_current_admin_user
from app.models.admin_user import AdminUser
from app.models.booking import Master
from app.models.shop_balance import ShopBalanceEntry
from app.services.product_sales.report import Report, build_report
from app.services.product_sales.source import attach_product_images, read_source

from app.services.browser_access_tokens import AdminPrincipal

ALLOWED_EMAILS = {
    "admin.generated@example.com",
    "admin.valery@gmail.com",
    "admin.gleb@gmail.com",
}
KYIV = ZoneInfo("Europe/Kyiv")
Kind = Literal["income", "expense"]

backoffice_router = APIRouter(prefix="/shop-balance")
Session = Annotated[AsyncSession, Depends(get_db_session)]


class EntryDetails(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Kind
    description: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1000)]
    amount_minor: Annotated[int, Field(strict=True, ge=1, le=999_999_999_999)]


class EntryEdit(EntryDetails):
    entry_date: date | None = None

    @field_validator("entry_date")
    @classmethod
    def validate_entry_date(cls, value: date | None) -> date | None:
        if value is not None and not 2000 <= value.year <= 2099:
            raise ValueError("Entry date must be between 2000 and 2099")
        return value


class EntryCreate(EntryEdit):
    id: UUID


class EntryResponse(EntryDetails):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    receipt_id: int | None = None
    author_email: str
    created_at: datetime
    entry_date: date | None = None
    updated_at: datetime | None = None
    updated_by_email: str | None = None

    @field_serializer("description")
    def serialize_description(self, description: str) -> str:
        prefix = "[Історія · день невідомий]"
        if description.startswith(prefix + " "):
            return description.removeprefix(prefix).lstrip()
        return description


def check_balance_email(email: str | None) -> str:
    if email is None:
        raise HTTPException(401, detail={"code": "access_token_expired"})
    if email.casefold() not in ALLOWED_EMAILS:
        raise HTTPException(403, "Shop balance access denied")
    return email


async def require_balance_editor(
    user: Annotated[AdminUser | AdminPrincipal, Depends(get_current_admin_user)],
    session: Session,
) -> AdminUser | AdminPrincipal:
    if isinstance(user, AdminPrincipal):
        is_master = user.master_id is not None
    else:
        is_master = await session.scalar(
            select(Master.id).where(Master.admin_user_id == user.id),
        ) is not None
    if is_master:
        raise HTTPException(403, "Shop balance access denied")
    check_balance_email(user.email)
    return user


BalanceEditor = Annotated[AdminUser | AdminPrincipal, Depends(require_balance_editor)]


def effective_entry_day():
    return func.coalesce(
        ShopBalanceEntry.entry_date, cast(func.timezone(KYIV.key, ShopBalanceEntry.created_at), Date),
    )


def journal_balance_query(through: date):
    signed = case(
        (ShopBalanceEntry.kind == "income", ShopBalanceEntry.amount_minor),
        else_=-ShopBalanceEntry.amount_minor,
    )
    return select(func.coalesce(func.sum(signed), 0)).where(effective_entry_day() <= through)


@backoffice_router.get("/entries", response_model=list[EntryResponse], dependencies=[Depends(require_balance_editor)])
async def list_entries(
    session: Session,
    response: Response,
    month: Annotated[str, Query(pattern=r"^20[0-9]{2}-(0[1-9]|1[0-2])$")],
) -> list[ShopBalanceEntry]:
    year, month_number = map(int, month.split("-"))
    start = date(year, month_number, 1)
    end = date(year + month_number // 12, month_number % 12 + 1, 1)
    entry_day = effective_entry_day()
    entries = await session.scalars(
        select(ShopBalanceEntry)
        .where(entry_day >= start, entry_day < end)
        .order_by(entry_day.desc(), ShopBalanceEntry.created_at.desc(), ShopBalanceEntry.id.desc())
    )
    response.headers["Cache-Control"] = "no-store"
    return list(entries)


@backoffice_router.post("/entries", response_model=EntryResponse)
async def create_backoffice_entry(
    payload: EntryCreate, user: BalanceEditor, session: Session, response: Response,
) -> ShopBalanceEntry:
    return await save_entry(payload, user, session, response, payload.entry_date)


async def save_entry(
    payload: EntryCreate, user: AdminUser | AdminPrincipal, session: AsyncSession, response: Response,
    requested_date: date | None = None,
) -> ShopBalanceEntry:
    entry_date = requested_date or datetime.now(KYIV).date()
    author_email = check_balance_email(user.email)
    statement = (
        insert(ShopBalanceEntry)
        .values(
            **payload.model_dump(exclude={"entry_date"}),
            entry_date=entry_date,
            author_id=user.id,
            author_email=author_email,
        )
        .on_conflict_do_nothing(index_elements=[ShopBalanceEntry.id])
        .returning(ShopBalanceEntry)
    )
    entry = (await session.scalars(statement)).one_or_none()
    if entry is None:
        entry = await session.get(ShopBalanceEntry, payload.id)
        if (
            entry is None
            or entry.author_id != user.id
            or (
                requested_date is not None
                and requested_date != (entry.entry_date or entry.created_at.astimezone(KYIV).date())
            )
            or (entry.kind, entry.description, entry.amount_minor)
            != (payload.kind, payload.description, payload.amount_minor)
        ):
            raise HTTPException(409, "Entry ID is already in use")
    await session.commit()
    response.headers["Cache-Control"] = "no-store"
    return entry



@backoffice_router.patch("/entries/{entry_id}", response_model=EntryResponse)
async def edit_entry(
    entry_id: UUID, payload: EntryEdit, user: BalanceEditor, session: Session, response: Response,
) -> ShopBalanceEntry:
    statement = (
        update(ShopBalanceEntry)
        .where(ShopBalanceEntry.id == entry_id, ShopBalanceEntry.receipt_id.is_(None))
        .values(
            **payload.model_dump(exclude_none=True),
            updated_at=datetime.now(UTC),
            updated_by_email=check_balance_email(user.email),
        )
        .returning(ShopBalanceEntry)
    )
    entry = (await session.scalars(statement)).one_or_none()
    if entry is None:
        raise HTTPException(404, "Shop balance entry not found")
    await session.commit()
    response.headers["Cache-Control"] = "no-store"
    return entry


@backoffice_router.delete("/entries/{entry_id}", status_code=204)
async def delete_entry(entry_id: UUID, user: BalanceEditor, session: Session) -> Response:
    statement = (
        delete(ShopBalanceEntry)
        .where(ShopBalanceEntry.id == entry_id, ShopBalanceEntry.receipt_id.is_(None))
        .returning(ShopBalanceEntry.id)
    )
    if (await session.scalars(statement)).one_or_none() is None:
        raise HTTPException(404, "Shop balance entry not found")
    await session.commit()
    return Response(status_code=204, headers={"Cache-Control": "no-store"})


@backoffice_router.get("/product-sales")
async def product_sales(
    user: BalanceEditor, session: Session, response: Response,
    month: Annotated[str | None, Query(pattern=r"^20[0-9]{2}-(0[1-9]|1[0-2])$")] = None,
    page: Annotated[int, Query(ge=1)] = 1,
    limit: Annotated[int, Query(ge=1, le=100)] = 25,
) -> Report:
    if not user.is_active:
        raise HTTPException(403, "Shop balance access denied")
    response.headers["Cache-Control"] = "private, no-store"
    report = build_report(await read_source(session), month, page, limit)
    # Stock and cash describe today's position, independently of the sales period.
    report.journal_balance_minor = int(await session.scalar(journal_balance_query(report.as_of.astimezone(KYIV).date())))
    await attach_product_images(session, report)
    return report
