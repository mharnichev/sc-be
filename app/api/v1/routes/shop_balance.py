from datetime import UTC, date, datetime, timedelta
from typing import Annotated, Literal
from uuid import UUID
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_serializer, field_validator
from sqlalchemy import Date, case, cast, delete, func, select, text, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db_session
from app.dependencies.auth import get_current_admin_user
from app.models.admin_user import AdminUser
from app.models.booking import Master
from app.models.shop_balance import ShopBalanceEntry
from app.services.balance_events import journal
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

    capital: bool = Field(default=False, strict=True)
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
    automatic: bool = False
    scheduled: bool = False
    order_id: int | None = None
    review_reason: str | None = None
    decision: bool | None = None
    fee_pending: bool = False
    refund_conflict: bool = False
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


@backoffice_router.get("/entries", response_model=list[EntryResponse])
async def list_entries(
    user: BalanceEditor,
    session: Session,
    response: Response,
    month: Annotated[str, Query(pattern=r"^20[0-9]{2}-(0[1-9]|1[0-2])$")],
    include_review: bool = False,
) -> list[EntryResponse]:
    rows = []
    for entry in await journal(session):
        if not include_review and getattr(entry, 'review_reason', None):
            continue
        day = entry.entry_date or entry.created_at.astimezone(KYIV).date()
        if day.strftime('%Y-%m') == month:
            rows.append(EntryResponse.model_validate(entry))
    response.headers["Cache-Control"] = "no-store"
    return sorted(rows, key=lambda r: (r.entry_date or r.created_at.astimezone(KYIV).date(),
                                       r.created_at, r.id), reverse=True)


class Review(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    include: bool
    amount_minor: int
    previous: bool | None


@backoffice_router.post("/entries/{event_id}/review", status_code=204)
async def review_entry(event_id: UUID, payload: Review, user: BalanceEditor, session: Session):
    await session.execute(text("SELECT pg_advisory_xact_lock(1396919372, 158)"))
    item = next((row for row in await journal(session) if row.id == event_id), None)
    if (item is None or item.amount_minor != payload.amount_minor
            or not (getattr(item, "review_reason", None) or getattr(item, "decision", None) is not None)
            or getattr(item, "decision", None) != payload.previous):
        raise HTTPException(409, "Reload the journal before reviewing this operation")
    await session.execute(text("""
        INSERT INTO balance_reviews (event_id, amount_minor, include, actor_id)
        VALUES (:id, :amount, :include, :actor)
        ON CONFLICT (event_id) DO UPDATE SET amount_minor=excluded.amount_minor,
          include=excluded.include, actor_id=excluded.actor_id, reviewed_at=now()
    """), dict(id=event_id, amount=item.amount_minor, include=payload.include, actor=user.id))
    await session.commit()
    return Response(status_code=204, headers={"Cache-Control": "no-store"})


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
            or entry.capital != payload.capital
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
    today = report.as_of.astimezone(KYIV).date()
    report.journal_balance_minor = 0
    pending = set()
    for row in await journal(session):
        day = row.entry_date or row.created_at.astimezone(KYIV).date()
        if day > today:
            continue
        if getattr(row, 'review_reason', None):
            if getattr(row, 'decision', None) is None:
                pending.add(day.strftime('%Y-%m'))
            continue
        signed = row.amount_minor if row.kind == 'income' else -row.amount_minor
        report.journal_balance_minor += signed
        if getattr(row, 'capital', False):
            report.owner_capital_minor += signed
    if pending:
        report.issues.append("Залишок грошей не включає операції на звірці за " + ", ".join(sorted(pending)))
    await attach_product_images(session, report)
    return report


class ExpensePlan(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    label: str = Field(min_length=2, max_length=120)
    currency: Literal['UAH'] = 'UAH'
    expected_minor: int = Field(strict=True, ge=1, le=999_999_999_999)
    annual: bool = Field(strict=True)
    first_due: date = Field(ge=date(2000, 1, 1), le=date(2099, 12, 31))


class PaidCost(BaseModel):
    repeat: bool = Field(default=False, strict=True)
    model_config = ConfigDict(extra='forbid')
    key: str = Field(min_length=1, max_length=150)
    day: date
    paid: date
    amount: int = Field(strict=True, ge=1, le=999_999_999_999)


def month_range(day):
    return day.replace(day=1), date(day.year + day.month // 12, day.month % 12 + 1, 1)


@backoffice_router.get('/expenses')
async def get_expenses(user: BalanceEditor, session: Session, response: Response,
                       month: Annotated[str, Query(pattern=r'^20[0-9]{2}-(0[1-9]|1[0-2])$')]):
    from app.services.operating_costs import schedule
    response.headers['Cache-Control'] = 'private, no-store'
    return await schedule(session, *month_range(date.fromisoformat(month + '-01')))


@backoffice_router.post('/expenses/plans', status_code=204)
async def add_plan(payload: ExpensePlan, user: BalanceEditor, session: Session):
    stmt = text("""INSERT INTO balance_plans(label,first_due,annual,currency,expected_minor,actor_id)
        SELECT CAST(:label AS text),:first_due,:annual,:currency,:expected_minor,:actor
        WHERE NOT EXISTS (SELECT 1 FROM balance_plans WHERE lower(label)=lower(:label)
            AND stopped_from > :first_due AND first_due < stopped_from
            AND currency='UAH' AND expected_minor IS NOT NULL)
        ON CONFLICT DO NOTHING RETURNING id""")
    if not await session.scalar(stmt, dict(**payload.model_dump(), actor=user.id)):
        raise HTTPException(409, 'Plan already exists')
    await session.commit()


@backoffice_router.delete('/expenses/plans/{plan_id}', status_code=204)
async def stop_plan(plan_id: int, user: BalanceEditor, session: Session):
    if not await session.scalar(text("""UPDATE balance_plans SET stopped_from=:day
            WHERE id=:id AND stopped_from IS NULL RETURNING id"""),
            dict(day=datetime.now(KYIV).date() + timedelta(days=1), id=plan_id)):
        raise HTTPException(409, 'Plan changed')
    await session.commit()


@backoffice_router.post('/expenses/paid', status_code=204)
async def record_cost(payload: PaidCost, user: BalanceEditor, session: Session):
    from app.services.operating_costs import INSERT_COST, schedule
    today = datetime.now(KYIV).date()
    if not date(2000, 1, 1) <= payload.day <= date(2099, 12, 31) or not date(2000, 1, 1) <= payload.paid <= today:
        raise HTTPException(422, 'Invalid payment date')
    await session.execute(text("SELECT pg_advisory_xact_lock(1396919372, 158)"))
    pending = await schedule(session, *month_range(payload.day))
    item = next((i for i in pending['items'] if i['key'] == payload.key and i['day'] == payload.day), None)
    if not item or (item['key'].startswith('reward/') and (
            payload.paid < item['day'] or payload.amount != item['amount'])):
        raise HTTPException(409, 'Reload the expense list')
    if payload.repeat:
        if (not item['key'].startswith('plan/') or (item['currency'] == 'UAH' and item['amount'])
                or payload.day.replace(day=1) != payload.paid.replace(day=1)):
            raise HTTPException(422, 'Cannot repeat this payment')
        updated = await session.scalar(text("""UPDATE balance_plans
            SET currency='UAH', expected_minor=:amount, first_due=:paid, actor_id=:actor
            WHERE id=:id AND stopped_from IS NULL AND NOT annual
                AND (currency<>'UAH' OR expected_minor IS NULL) RETURNING id"""),
            dict(id=int(item['key'].split('/')[1]), amount=payload.amount, paid=payload.paid, actor=user.id))
        if not updated:
            raise HTTPException(409, 'Plan changed')
    inserted = await session.scalar(INSERT_COST, dict(key=item['key'], amount=payload.amount, paid=payload.paid,
        order_id=item['order_id'], label=item['label'], actor=user.id))
    if not inserted:
        raise HTTPException(409, 'Already recorded')
    await session.commit()
