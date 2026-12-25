import json
import re
from typing import Literal
from datetime import datetime, UTC

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.database import get_db_session
from app.core.rate_limit import SlidingWindowRateLimiter, privacy_safe_rate_key
from app.core.security import JWTError, decode_token
from app.dependencies.auth import get_optional_current_customer, load_live_customer_record
from app.models.order import Order, OrderIntent, PreliminaryDocument
from app.models.shop_delivery import ShopDelivery
from app.models.sms_queue import SmsQueueJob
from app.services.account_sessions import CUSTOMER_COOKIE, CUSTOMER_REFRESH_COOKIE
from app.services.order_documents import operation_key
from app.models.shipment import Shipment, TrackingEvent
from app.models.shop_notice import ShopLink
from app.services.np_tracking import STATUS_MAP
from app.services.shop_notice import lookup, status_url
from app.services.shop_delivery import NP

router = APIRouter()
limiter = SlidingWindowRateLimiter()
HEADERS = {"Cache-Control": "private, no-store", "Referrer-Policy": "no-referrer",
           "X-Robots-Tag": "noindex, nofollow"}


class StatusItem(BaseModel):
    name: str | None
    quantity: int
    line_total_minor: int


class StatusShipment(BaseModel):
    status: str
    ttn: str | None
    np_tracking_url: str | None


class ShopStatus(BaseModel):
    order_number: str
    items: list[StatusItem]
    total_minor: int
    currency: Literal["UAH"]
    shipments: list[StatusShipment]
    status: str
    payment_confirmed: bool
    receipt_available: bool
    refund_confirmed: bool
    parcels: list[str]
    expires_at: datetime | None


@router.post("/shop-status", response_model=ShopStatus)
async def read_status(request: Request, session: AsyncSession = Depends(get_db_session)):
    limiter.check(privacy_safe_rate_key(request, "status", "shop-status"), limit=30)
    missing = JSONResponse({"detail": "Not found"}, status_code=404, headers=HEADERS)
    if not settings.shop_notices_enabled:
        return missing
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > 256:
            return missing
        body.extend(chunk)
    try:
        data = json.loads(body)
    except (ValueError, UnicodeError):
        return missing
    token = data.get("token") if isinstance(data, dict) else None
    if not isinstance(token, str) or not re.fullmatch("[A-Za-z0-9_-]{32}", token):
        return missing
    row = (await session.execute(select(Order.id, Order.status, PreliminaryDocument.snapshot, ShopLink.expires_at,
        ShopLink.payment_confirmed, ShopLink.receipt_available, ShopLink.refund_confirmed)
        .join(ShopLink, ShopLink.order_id == Order.id)
        .join(PreliminaryDocument, PreliminaryDocument.order_id == Order.id).where(
        PreliminaryDocument.version == 1,
        ShopLink.digest == lookup(token), ~Order.simulation, Order.channel == "shop"))).first()
    if not row or (row.expires_at and row.expires_at <= datetime.now(UTC)):
        return missing
    # Version 1 records the actual checkout basket. Never serialize the document
    # or consult current catalog data, which may include internal pricing.
    snapshot = row.snapshot
    if (snapshot.get("order_id") != row.id or snapshot.get("simulation") is not False
            or snapshot.get("currency") != "UAH" or snapshot.get("document_kind") != "preliminary"):
        return missing
    items = [StatusItem(name=item["name"], quantity=item["quantity"], line_total_minor=item["total_minor"])
             for item in snapshot["items"]]
    # Attached NP waybills use the canonical tracking number as their provider
    # reference. Do not publish a changed number against an older observation.
    verified = select(TrackingEvent.id).where(
        Shipment.provider_reference == Shipment.tracking_number,
        TrackingEvent.shipment_id == Shipment.id,
        TrackingEvent.normalized_status == Shipment.tracking_status,
        TrackingEvent.raw_status == Shipment.raw_status,
    ).exists()
    rows = await session.execute(select(Shipment.tracking_status, Shipment.tracking_number,
        Shipment.return_of_shipment_id, verified).where(
        Shipment.order_id == row.id, ~Shipment.simulation, Shipment.carrier == "nova_poshta",
        Shipment.active).order_by(Shipment.id))
    allowed = {*STATUS_MAP.values(), "returned"}
    shipped = {"handed_over", "in_transit", "ready_for_pickup", "delivered", "refused", "returning"}
    shipments = []
    for state, number, parent_id, observed in rows:
        ttn = (number if observed and parent_id is None and state in shipped
               and re.fullmatch(r"[0-9]{14}", number or "") else None)
        shipments.append(StatusShipment(status=state if state in allowed else "requires_review",
                                        ttn=ttn, np_tracking_url=NP + ttn if ttn else None))
    result = ShopStatus(order_number=str(row.id), items=items, total_minor=snapshot["amount_minor"],
                        currency=snapshot["currency"], status=row.status.value, expires_at=row.expires_at,
                        payment_confirmed=row.payment_confirmed, receipt_available=row.receipt_available,
                        refund_confirmed=row.refund_confirmed, shipments=shipments,
                        parcels=[shipment.status for shipment in shipments])
    return JSONResponse(result.model_dump(mode="json"), headers=HEADERS)


class CheckoutProof(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    order_id: int = Field(gt=0, le=2147483647)
    guest_tracking_token: str | None = Field(default=None, max_length=1024)


class CheckoutStatus(BaseModel):
    status_url: str | None = None
    sms_eligible: bool = False
    sms_state: Literal["unavailable", "pending", "queued", "accepted", "delivered", "failed", "uncertain"] = "unavailable"


async def creation_sms_state(session, order_id):
    # The intent and provider job are separate commitments. Never infer
    # provider acceptance from a business intent or a missing queue row.
    row = (await session.execute(select(ShopDelivery.state, SmsQueueJob.status)
        .outerjoin(SmsQueueJob, (SmsQueueJob.id == ShopDelivery.job_id)
                   & (SmsQueueJob.operation == "send")
                   & (SmsQueueJob.context_json["shop_delivery_id"].as_string() == ShopDelivery.id))
        .where(ShopDelivery.order_id == order_id, ShopDelivery.channel == "sms",
               ShopDelivery.kind == "created"))).one_or_none()
    if not row:
        return "unavailable"
    if row.state == "pending":
        return "pending"
    if row.state in {"failed", "skipped", "expired", "cancelled"} or row.status in {"skipped", "cancelled"}:
        return "failed"
    if row.status in {"accepted", "delivered", "queued", "failed"}:
        return row.status
    return "uncertain"


@router.post("/shop-status/bootstrap", response_model=CheckoutStatus)
async def checkout_status(request: Request, customer=Depends(get_optional_current_customer),
                          session: AsyncSession = Depends(get_db_session)):
    limiter.check(privacy_safe_rate_key(request, "checkout", "shop-bootstrap"), limit=30)
    missing = JSONResponse({"detail": "Not found"}, status_code=404, headers=HEADERS)
    unavailable = JSONResponse(CheckoutStatus().model_dump(), headers=HEADERS)
    if not settings.shop_notices_enabled:
        return unavailable
    # Parse here to prevent standard validation responses echoing credentials.
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > 2048:
            return missing
        raw.extend(chunk)
    try:
        proof = CheckoutProof.model_validate_json(bytes(raw))
        scope = f"checkout:customer:{customer.id}" if customer else "checkout:guest"
        key = operation_key(request.headers.get("Idempotency-Key", ""), scope)
    except (ValidationError, HTTPException):
        return missing

    query = (select(Order.id).join(OrderIntent, OrderIntent.order_id == Order.id)
             .where(OrderIntent.scope_key == key, Order.id == proof.order_id,
                    Order.channel == "shop", ~Order.simulation))
    if customer is not None:
        if proof.guest_tracking_token is not None:
            return missing
        owner = await load_live_customer_record(session, customer)
        query = query.where(Order.customer_id == owner.id)
    else:
        if ("authorization" in request.headers or CUSTOMER_COOKIE in request.cookies
                or CUSTOMER_REFRESH_COOKIE in request.cookies or not proof.guest_tracking_token):
            return missing
        try:
            claims = decode_token(proof.guest_tracking_token)
        except (JWTError, ValueError, TypeError):
            return missing
        if (claims.get("scope") != "guest_order_tracking" or claims.get("sub") != str(proof.order_id)
                or type(claims.get("exp")) is not int):
            return missing
        query = query.where(Order.customer_id.is_(None), Order.guest_tracking_revoked_at.is_(None),
                            Order.guest_tracking_expires_at > datetime.now(UTC))
    oid = await session.scalar(query)
    if not oid:
        return missing
    url = await status_url(session, oid)
    if not url:
        return unavailable
    state = await creation_sms_state(session, oid)
    result = CheckoutStatus(status_url=url, sms_eligible=state != "unavailable", sms_state=state)
    return JSONResponse(result.model_dump(), headers=HEADERS)
