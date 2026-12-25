from __future__ import annotations

import hmac
from uuid import uuid4
from pydantic import UUID4, EmailStr, Field, TypeAdapter
from sqlalchemy.dialects.postgresql import insert
from app.core.config import settings
from app.models.attention import Feedback, FeedbackMail
from app.services.attention import notify, queue_contact
from app.utils.shop_input import phone_input

from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db_session
from app.core.rate_limit import feedback_rate_limiter, privacy_safe_rate_key
from app.services.shop_ingress_limits import admit_shop_subject
from app.dependencies.auth import get_optional_current_customer, load_live_customer_record
from app.services.customer_auth import CustomerAuthService
from app.models.customer import Customer
from app.models.order import Order
from app.schemas.feedback import FeedbackEmailRequest, FeedbackEmailResponse


class Submission(FeedbackEmailRequest):
    email: EmailStr | None = Field(default=None, max_length=254)
    phone: str | None = Field(default=None, max_length=20)


def digest(value):
    return hmac.digest(settings.secret_key.encode(), value.encode(), 'sha256').hex()


public_router = APIRouter()


@public_router.post("/email", response_model=FeedbackEmailResponse, status_code=status.HTTP_202_ACCEPTED)
async def send_feedback_email(
    payload: Submission,
    request: Request,
    current_customer: Customer | None = Depends(get_optional_current_customer),
    session: AsyncSession = Depends(get_db_session),
) -> FeedbackEmailResponse:
    # A small local guard also protects development instances without shared admission.
    feedback_rate_limiter.check(privacy_safe_rate_key(request, 'source', 'shop-feedback-source'), limit=10)
    phone = None
    if not payload.email:
        try:
            phone = phone_input(payload.phone)
        except ValueError:
            raise HTTPException(422, "Invalid phone") from None
        if not phone:
            raise HTTPException(422, "Contact required")
        if not current_customer:
            raise HTTPException(403, "Verified phone required")
        current_customer = await load_live_customer_record(session, current_customer, lock=True)
        phone = CustomerAuthService().normalize_phone(phone)
        if not current_customer.phone_verified_at or phone != current_customer.phone:
            raise HTTPException(403, "Verified phone required")
    contact = f"email:{payload.email.casefold()}" if payload.email else f"phone:{phone}"
    feedback_rate_limiter.check(privacy_safe_rate_key(request, contact, 'shop-feedback'), limit=5)
    await admit_shop_subject('feedback', contact)
    if current_customer is not None:
        await admit_shop_subject('feedback', f'customer:{current_customer.id}')
    if payload.order_id is not None:
        if current_customer is None:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Authentication required")
        owned_order = await session.scalar(select(Order.id).where(
            Order.id == payload.order_id,
            Order.customer_id == current_customer.id,
        ))
        if owned_order is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Order not found")
    try:
        key = TypeAdapter(UUID4).validate_python(request.headers.get("Idempotency-Key", str(uuid4())))
    except ValueError:
        raise HTTPException(422, "Invalid idempotency key") from None
    replay = digest(f"feedback:{current_customer.id if current_customer else 0}:{key}")
    signature = digest(payload.model_dump_json())
    fid = await session.scalar(insert(Feedback).values(replay=replay, digest=signature,
        email=payload.email, name=payload.name, phone=phone, topic=payload.topic,
        text=payload.text, order_id=payload.order_id).on_conflict_do_nothing(index_elements=['replay'])
        .returning(Feedback.id))
    if fid is None:
        existing = await session.scalar(select(Feedback.digest).where(Feedback.replay == replay))
        if existing != signature:
            raise HTTPException(409, "Different submission")
    else:
        item = await session.get(Feedback, fid)
        await notify(session, 'feedback', fid)
        session.add(FeedbackMail(feedback_id=fid, purpose='inbox'))
        await queue_contact(session, item)
    await session.commit()
    return FeedbackEmailResponse(message="Feedback accepted")
