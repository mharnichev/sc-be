from __future__ import annotations

from datetime import date, datetime
from typing import Annotated, Any, Literal

from pydantic import AliasChoices, AwareDatetime, BaseModel, ConfigDict, EmailStr, Field, field_validator, model_validator

from app.models.booking import BookingStatus, MasterPosition
from app.models.promotion import PromotionApplicationMode, PromotionEligibilityType
from app.schemas.common import ORMModel, TimestampedResponse
from app.schemas.upload import UploadResponse


def sync_service_text_data(data: dict[str, Any]) -> dict[str, Any]:
    has_title_uk = "title_uk" in data
    has_name = "name" in data
    if has_title_uk and data["title_uk"] is not None and (not has_name or data["name"] is None):
        data["name"] = data["title_uk"]
    elif has_name and data["name"] is not None and (not has_title_uk or data["title_uk"] is None):
        data["title_uk"] = data["name"]

    has_description_uk = "description_uk" in data
    has_description = "description" in data
    if has_description_uk and (not has_description or data["description"] is None):
        data["description"] = data["description_uk"]
    elif has_description and (not has_description_uk or data["description_uk"] is None):
        data["description_uk"] = data["description"]
    return data


class ServiceTextFields(BaseModel):
    name: str | None = Field(default=None, min_length=2, max_length=255)
    title_uk: str | None = Field(default=None, min_length=2, max_length=255)
    title_en: str | None = Field(default=None, min_length=2, max_length=255)
    description: str | None = None
    description_uk: str | None = None
    description_en: str | None = None

    @model_validator(mode="after")
    def sync_legacy_text_fields(self) -> "ServiceTextFields":
        if self.name is None and self.title_uk is not None:
            self.name = self.title_uk
        elif self.title_uk is None and self.name is not None:
            self.title_uk = self.name

        if self.description is None and self.description_uk is not None:
            self.description = self.description_uk
        elif self.description_uk is None and self.description is not None:
            self.description_uk = self.description
        return self


class ServiceFields(ServiceTextFields):
    duration_minutes: int = Field(gt=0, le=720)
    price: int = Field(ge=0)
    is_active: bool = True

    @model_validator(mode="after")
    def validate_title_present(self) -> "ServiceFields":
        if self.name is None:
            raise ValueError("name or title_uk is required")
        return self


class BaseServiceCreate(ServiceFields):
    pass


class BaseServiceUpdate(ServiceTextFields):
    name: str | None = Field(default=None, min_length=2, max_length=255)
    duration_minutes: int | None = Field(default=None, gt=0, le=720)
    price: int | None = Field(default=None, ge=0)
    is_active: bool | None = None

    @field_validator("duration_minutes", "price", "is_active", mode="before")
    @classmethod
    def reject_null_required_fields(cls, value: Any) -> Any:
        if value is None:
            raise ValueError("field must not be null")
        return value

    @model_validator(mode="after")
    def validate_updated_name(self) -> "BaseServiceUpdate":
        if "name" in self.model_fields_set and self.name is None:
            raise ValueError("name or title_uk must not be null")
        return self


class BaseServiceResponse(TimestampedResponse):
    id: int
    name: str
    title_uk: str | None = None
    title_en: str | None = None
    description: str | None
    description_uk: str | None = None
    description_en: str | None = None
    duration_minutes: int
    price: int
    is_active: bool


class BarberServiceCreate(ServiceTextFields):
    base_service_id: int | None = None
    duration_minutes: int | None = Field(default=None, gt=0, le=720)
    price: int | None = Field(default=None, ge=0)
    is_active: bool = True

    @model_validator(mode="after")
    def validate_custom_service_fields(self) -> "BarberServiceCreate":
        if self.base_service_id is None:
            missing = [
                field
                for field in ("name", "duration_minutes", "price")
                if getattr(self, field) is None
            ]
            if missing:
                raise ValueError("name/title_uk, duration_minutes and price are required for custom barber services")
        return self


class BarberServiceUpdate(ServiceTextFields):
    name: str | None = Field(default=None, min_length=2, max_length=255)
    duration_minutes: int | None = Field(default=None, gt=0, le=720)
    price: int | None = Field(default=None, ge=0)
    is_active: bool | None = None
    base_service_id: int | None = None

    @field_validator("duration_minutes", "price", "is_active", mode="before")
    @classmethod
    def reject_null_required_fields(cls, value: Any) -> Any:
        if value is None:
            raise ValueError("field must not be null")
        return value

    @model_validator(mode="after")
    def validate_updated_name(self) -> "BarberServiceUpdate":
        if "name" in self.model_fields_set and self.name is None:
            raise ValueError("name or title_uk must not be null")
        return self


class PublicPromotionOfferResponse(BaseModel):
    id: int
    code: str | None = None
    name_uk: str
    name_en: str
    discount_percent: int
    application_mode: PromotionApplicationMode = PromotionApplicationMode.code
    eligibility_type: PromotionEligibilityType = PromotionEligibilityType.all_customers
    eligibility_scope: Literal["barbershop"] | None = None
    requires_code: bool = True
    conditional: bool = True
    description_uk: str | None = None
    description_en: str | None = None
    starts_at: datetime | None = None
    ends_at: datetime | None = None
    applies_to_all_masters: bool = True
    master_ids: list[int] = Field(default_factory=list)
    applies_to_all_services: bool = True
    base_service_ids: list[int] = Field(default_factory=list)


class PublicServicePromotionResponse(PublicPromotionOfferResponse):
    discount_amount: int
    promotional_price: int


class BarberServiceBaseServiceResponse(ORMModel):
    id: int
    name: str
    title_uk: str | None = None
    title_en: str | None = None
    description: str | None = None
    description_uk: str | None = None
    description_en: str | None = None
    duration_minutes: int
    price: int
    is_active: bool


class BarberServiceResponse(TimestampedResponse):
    id: int
    barber_id: int
    base_service_id: int | None
    source_type: str
    name: str
    title_uk: str | None = None
    title_en: str | None = None
    description: str | None
    description_uk: str | None = None
    description_en: str | None = None
    duration_minutes: int
    price: int
    is_active: bool
    base_service: BarberServiceBaseServiceResponse | None = None
    active_promotion: PublicServicePromotionResponse | None = None


class PublicServiceCatalogBarberService(ORMModel):
    id: int
    barber_id: int
    name: str
    title_uk: str | None = None
    title_en: str | None = None
    description: str | None
    description_uk: str | None = None
    description_en: str | None = None
    duration_minutes: int
    price: int
    is_active: bool
    active_promotion: PublicServicePromotionResponse | None = None


class PublicServiceCatalogItem(BaseModel):
    catalog_id: str
    base_service_id: int | None
    source_type: str
    name: str
    title_uk: str | None = None
    title_en: str | None = None
    description: str | None
    description_uk: str | None = None
    description_en: str | None = None
    duration_minutes: int
    price: int
    active_promotion: PublicServicePromotionResponse | None = None
    barber_ids: list[int]
    barber_service_ids: list[int]
    barber_services: list[PublicServiceCatalogBarberService]


class SyncDefaultServicesResponse(BaseModel):
    barber_id: int
    created_count: int


BookingServiceCreate = BarberServiceCreate
BookingServiceUpdate = BarberServiceUpdate
BookingServiceResponse = BarberServiceResponse


class MasterBase(BaseModel):
    full_name: str = Field(min_length=2, max_length=255)
    last_name: str | None = Field(default=None, min_length=2, max_length=255)
    first_name_en: str | None = Field(default=None, min_length=2, max_length=255)
    last_name_en: str | None = Field(default=None, min_length=2, max_length=255)
    position: MasterPosition = MasterPosition.master
    email: str | None = Field(default=None, max_length=255)
    telegram_chat_id: str | None = Field(default=None, max_length=128)
    phone: str | None = Field(default=None, max_length=50)
    description: str | None = None
    photo_upload_id: int | None = None
    avatar_url: str | None = Field(default=None, max_length=500)
    avatar_upload_id: int | None = None
    passport_photo_upload_id: int | None = None
    booking_redirect_master_id: int | None = Field(
        default=None,
        validation_alias=AliasChoices("booking_redirect_master_id", "bookingRedirectMasterId"),
        serialization_alias="bookingRedirectMasterId",
    )
    show_on_master_block: bool = Field(
        default=True,
        validation_alias=AliasChoices("show_on_master_block", "showOnMasterBlock"),
        serialization_alias="showOnMasterBlock",
    )
    is_active: bool = True
    service_ids: list[int] = Field(default_factory=list)
    admin_user_id: int | None = None


class MasterCreate(MasterBase):
    password: str | None = Field(default=None, min_length=6, max_length=72)
    login_enabled: bool | None = None

    @field_validator("password")
    @classmethod
    def validate_password_bytes(cls, value: str | None) -> str | None:
        if value is not None and (len(value.encode("utf-8")) > 72 or "\x00" in value):
            raise ValueError("Password must be at most 72 UTF-8 bytes and contain no NUL")
        return value


class MasterUpdate(BaseModel):
    login_enabled: bool | None = None
    full_name: str | None = Field(default=None, min_length=2, max_length=255)
    last_name: str | None = Field(default=None, min_length=2, max_length=255)
    first_name_en: str | None = Field(default=None, min_length=2, max_length=255)
    last_name_en: str | None = Field(default=None, min_length=2, max_length=255)
    position: MasterPosition | None = None
    email: str | None = Field(default=None, max_length=255)
    telegram_chat_id: str | None = Field(default=None, max_length=128)
    phone: str | None = Field(default=None, max_length=50)
    description: str | None = None
    photo_upload_id: int | None = None
    avatar_url: str | None = Field(default=None, max_length=500)
    avatar_upload_id: int | None = None
    passport_photo_upload_id: int | None = None
    booking_redirect_master_id: int | None = Field(
        default=None,
        validation_alias=AliasChoices("booking_redirect_master_id", "bookingRedirectMasterId"),
        serialization_alias="bookingRedirectMasterId",
    )
    show_on_master_block: bool | None = Field(
        default=None,
        validation_alias=AliasChoices("show_on_master_block", "showOnMasterBlock"),
        serialization_alias="showOnMasterBlock",
    )
    is_active: bool | None = None
    service_ids: list[int] | None = None
    admin_user_id: int | None = None


class MasterResponse(TimestampedResponse):
    id: int
    admin_user_id: int | None
    full_name: str
    last_name: str | None = None
    first_name_uk: str
    last_name_uk: str | None = None
    first_name_en: str | None = None
    last_name_en: str | None = None
    full_name_uk: str
    full_name_en: str | None = None
    position: MasterPosition
    position_uk: str
    position_en: str
    email: str | None
    telegram_chat_id: str | None = None
    phone: str | None
    description: str | None
    photo_url: str | None
    photo_width: int | None = None
    photo_upload_id: int | None
    photo: UploadResponse | None = None
    avatar_url: str | None
    avatar_thumbnail_url: str | None = None
    avatar_upload_id: int | None
    avatar: UploadResponse | None = None
    show_on_master_block: bool = Field(serialization_alias="showOnMasterBlock")
    is_active: bool
    public_content_updated_at: datetime | None = None
    services: list[BarberServiceResponse] = Field(default_factory=list)

    @field_validator("position", mode="before")
    @classmethod
    def default_position(cls, value: MasterPosition | str | None) -> MasterPosition:
        return value or MasterPosition.master


class MasterBackofficeResponse(MasterResponse):
    login_enabled: bool | None = None
    passport_photo_url: str | None = None
    passport_photo_upload_id: int | None = None
    passport_photo: UploadResponse | None = None
    booking_redirect_master_id: int | None = Field(default=None, serialization_alias="bookingRedirectMasterId")


class AvailableSlotResponse(BaseModel):
    start_at: datetime
    end_at: datetime


class AvailabilityRangeDayResponse(BaseModel):
    date: date
    status: Literal["available", "unavailable"]


class AvailabilityRangeResponse(BaseModel):
    days: list[AvailabilityRangeDayResponse]


def normalize_service_ids(service_id: int | None, service_ids: list[int] | None) -> tuple[int, list[int]]:
    ids = list(service_ids or ([] if service_id is None else [service_id]))
    if service_id is not None and service_id not in ids:
        ids.insert(0, service_id)
    if not ids:
        raise ValueError("service_id or service_ids is required")
    if len(set(ids)) != len(ids):
        raise ValueError("service_ids must not contain duplicates")
    return ids[0], ids


class PublicBookingCreate(BaseModel):
    sms_consent: bool = Field(
        default=False, strict=True,
        description="Explicit acceptance of transactional and marketing SMS disclosed by the website booking form.",
    )
    offer_token: str | None = Field(default=None, min_length=43, max_length=43, pattern=r"^[A-Za-z0-9_-]+$", description="Recipient offer token; grants no account access. Preserve across booking navigation.")
    master_id: int
    expected_total_amount: int | None = Field(default=None, ge=0, strict=True)
    service_id: int | None = None
    service_ids: list[int] | None = None
    duration_minutes: int | None = Field(default=None, gt=0, le=720)
    customer_name: str = Field(min_length=2, max_length=255)
    customer_phone: str = Field(min_length=5, max_length=50)
    customer_email: EmailStr | None = None
    customer_comment: str | None = None
    start_at: datetime
    promotion_code: str | None = Field(
        default=None,
        min_length=3,
        max_length=50,
        validation_alias=AliasChoices("promotion_code", "promotionCode"),
        serialization_alias="promotionCode",
    )
    funnel_session_id: str | None = Field(
        default=None,
        min_length=16,
        max_length=128,
        pattern=r"^[A-Za-z0-9._:-]+$",
        validation_alias=AliasChoices("funnel_session_id", "funnelSessionId"),
        serialization_alias="funnelSessionId",
        description=(
            "Anonymous booking-attempt identifier used only for privacy-safe funnel attribution. "
            "It is keyed-hashed before persistence."
        ),
    )
    recovery_source: Literal["alternative"] | None = Field(
        default=None,
        validation_alias=AliasChoices("recovery_source", "recoverySource"),
        serialization_alias="recoverySource",
        description="Set to 'alternative' when this booking came from the recovery alternatives response.",
    )
    recovery_search_context_id: str | None = Field(
        default=None, min_length=16, max_length=128, pattern=r"^[A-Za-z0-9._:-]+$",
        validation_alias=AliasChoices("recovery_search_context_id", "recoverySearchContextId"),
        serialization_alias="recoverySearchContextId",
    )
    recovery_offer_id: str | None = Field(
        default=None, min_length=16, max_length=128, pattern=r"^[A-Za-z0-9._:-]+$",
        validation_alias=AliasChoices("recovery_offer_id", "recoveryOfferId"),
        serialization_alias="recoveryOfferId",
    )

    @model_validator(mode="after")
    def validate_services(self) -> "PublicBookingCreate":
        self.service_id, self.service_ids = normalize_service_ids(self.service_id, self.service_ids)
        if self.recovery_source == "alternative" and not self.funnel_session_id:
            raise ValueError("funnel_session_id is required for alternative recovery attribution")
        if (self.recovery_search_context_id is None) != (self.recovery_offer_id is None):
            raise ValueError("recovery_search_context_id and recovery_offer_id must be provided together")
        return self


class PublicBookingQuoteRequest(BaseModel):
    offer_token: str | None = Field(default=None, min_length=43, max_length=43, pattern=r"^[A-Za-z0-9_-]+$", description="Recipient offer token; grants no account access. Preserve across booking navigation.")
    master_id: int
    service_id: int | None = None
    service_ids: list[int] | None = None
    start_at: datetime
    customer_phone: str | None = Field(default=None, min_length=5, max_length=50)
    customer_email: EmailStr | None = None
    promotion_code: str | None = Field(
        default=None, min_length=3, max_length=50,
        validation_alias=AliasChoices("promotion_code", "promotionCode"),
        serialization_alias="promotionCode",
    )

    @model_validator(mode="after")
    def validate_services(self) -> "PublicBookingQuoteRequest":
        self.service_id, self.service_ids = normalize_service_ids(self.service_id, self.service_ids)
        return self


class AppliedPromotionResponse(BaseModel):
    id: int
    code: str | None = None
    name_uk: str
    name_en: str
    discount_percent: int
    application_mode: PromotionApplicationMode
    eligibility_type: PromotionEligibilityType


class BookingQuoteEligibilityResponse(BaseModel):
    status: str
    explanation: str


class BookingQuoteResponse(BaseModel):
    subtotal_amount: int
    applied_promotion: AppliedPromotionResponse | None = None
    discount_amount: int
    total_amount: int
    eligibility: BookingQuoteEligibilityResponse


ManualBookingId = Annotated[int, Field(gt=0, le=2_147_483_647, strict=True)]


class MasterBookingCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    master_id: ManualBookingId
    service_id: ManualBookingId
    service_ids: list[ManualBookingId] | None = Field(default=None, min_length=1, max_length=20)
    customer_name: str = Field(min_length=2, max_length=255)
    customer_phone: str = Field(min_length=5, max_length=50)
    customer_email: None = None
    customer_comment: str | None = None
    note: str | None = None
    promotion_code: None = None
    status: Literal["confirmed"] = "confirmed"
    start_at: AwareDatetime
    end_at: AwareDatetime
    duration_minutes: int | None = Field(default=None, gt=0, le=720, strict=True)

    @model_validator(mode="after")
    def validate_manual_slot(self) -> "MasterBookingCreate":
        if self.service_ids and self.service_ids[0] != self.service_id:
            raise ValueError("service_id must match the first selected service")
        self.service_id, self.service_ids = normalize_service_ids(self.service_id, self.service_ids)
        seconds = (self.end_at - self.start_at).total_seconds()
        if not 0 < seconds <= 720 * 60 or seconds % 60:
            raise ValueError("Expected a positive whole-minute interval up to 12 hours")
        if self.duration_minutes is not None and self.duration_minutes * 60 != seconds:
            raise ValueError("duration_minutes must match the selected interval")
        self.duration_minutes = int(seconds // 60)
        return self


class AdminBookingCreate(PublicBookingCreate):
    pass


class BookingCustomerResponse(ORMModel):
    id: int
    phone: str
    email: EmailStr | None = None
    name: str | None = None
    surname: str | None = None


class BookingRedirectMasterResponse(ORMModel):
    id: int
    full_name: str


class BookingResponse(TimestampedResponse):
    id: int
    master_id: int = Field(validation_alias=AliasChoices("public_master_id", "master_id"))
    service_id: int
    service_ids: list[int]
    services: list[BarberServiceResponse] = Field(default_factory=list)
    service_prices: dict[int, int] = Field(default_factory=dict)
    customer_id: int | None = None
    customer_name: str
    customer_phone: str
    customer_email: EmailStr | None = None
    customer_comment: str | None
    start_at: datetime
    end_at: datetime
    status: BookingStatus
    cancelled_at: datetime | None
    completed_at: datetime | None
    subtotal_amount: int | None = None
    discount_amount: int | None = None
    total_amount: int | None = None
    promotion_id: int | None = None
    promotion_code: str | None = None
    promotion_name_uk: str | None = None
    promotion_name_en: str | None = None
    promotion_discount_percent: int | None = None
    promotion_application_mode_snapshot: str | None = None
    promotion_eligibility_type_snapshot: str | None = None
    customer: BookingCustomerResponse | None = None


class BookingBackofficeResponse(BookingResponse):
    master_id: int = Field(validation_alias="master_id")
    redirected_from_master_id: int | None = Field(default=None, serialization_alias="redirectedFromMasterId")
    redirected_from_master: BookingRedirectMasterResponse | None = Field(
        default=None,
        serialization_alias="redirectedFromMaster",
    )


class BookingUpdate(BaseModel):
    start_at: datetime | None = None
    end_at: datetime | None = None
    service_ids: list[int] | None = None

    @model_validator(mode="after")
    def validate_service_ids(self) -> "BookingUpdate":
        if self.service_ids is not None:
            if not self.service_ids:
                raise ValueError("service_ids must contain at least one service")
            if len(set(self.service_ids)) != len(self.service_ids):
                raise ValueError("service_ids must not contain duplicates")
        return self


class BookingServicePriceUpdate(BaseModel):
    service_id: int = Field(gt=0)
    price_amount: int = Field(ge=0)


class AdminBookingUpdate(BookingUpdate):
    model_config = ConfigDict(extra="forbid")

    service_prices: list[BookingServicePriceUpdate] | None = None
    promotion_code: str | None = Field(default=None, max_length=50)

    @field_validator("promotion_code")
    @classmethod
    def normalize_promotion_code(cls, value: str | None) -> str | None:
        if value is None:
            return None
        normalized = value.strip().upper()
        return normalized or None

    @model_validator(mode="after")
    def validate_service_prices(self) -> "AdminBookingUpdate":
        if self.service_prices is not None:
            if not self.service_prices:
                raise ValueError("service_prices must contain at least one service")
            service_ids = [item.service_id for item in self.service_prices]
            if len(set(service_ids)) != len(service_ids):
                raise ValueError("service_prices must not contain duplicate service ids")
        return self


class CustomerBookingStatsItem(BaseModel):
    id: int | None = None
    name: str
    count: int


class CustomerBookingStatsResponse(BaseModel):
    total_bookings: int
    most_visited_barber: CustomerBookingStatsItem | None
    most_used_services: list[CustomerBookingStatsItem]
    last_visit_date: datetime | None


class BookingStatusUpdate(BaseModel):
    status: BookingStatus

    @field_validator("status")
    @classmethod
    def status_must_be_actionable(cls, value: BookingStatus) -> BookingStatus:
        if value == BookingStatus.pending:
            raise ValueError("Pending booking status is not supported")
        return value


class MasterTimeBlockCreate(BaseModel):
    start_at: datetime
    end_at: datetime
    reason: str | None = None


class AdminMasterTimeBlockCreate(MasterTimeBlockCreate):
    master_id: int


class MasterTimeBlockUpdate(BaseModel):
    start_at: datetime | None = None
    end_at: datetime | None = None
    reason: str | None = None


class AdminMasterTimeBlockUpdate(MasterTimeBlockUpdate):
    master_id: int | None = None


class MasterTimeBlockResponse(TimestampedResponse):
    id: int
    master_id: int
    start_at: datetime
    end_at: datetime
    reason: str | None


class CalendarHoldResponse(ORMModel):
    kind: Literal["waitlist_hold"] = "waitlist_hold"
    master_id: int
    start_at: datetime
    end_at: datetime
    expires_at: datetime


class CalendarCapacityRangeResponse(ORMModel):
    kind: Literal["booking"] = "booking"
    master_id: int
    start_at: datetime
    end_at: datetime


class MasterAvailabilityDaysCreate(BaseModel):
    dates: list[date] = Field(min_length=1)

    @field_validator("dates")
    @classmethod
    def dates_must_be_unique(cls, value: list[date]) -> list[date]:
        if len(set(value)) != len(value):
            raise ValueError("dates must not contain duplicates")
        return value


class AdminMasterAvailabilityDaysCreate(MasterAvailabilityDaysCreate):
    master_id: int


class MasterAvailabilityWindowCreate(BaseModel):
    start_at: datetime
    end_at: datetime


class AdminMasterAvailabilityWindowCreate(MasterAvailabilityWindowCreate):
    master_id: int


class MasterAvailabilityWindowResponse(TimestampedResponse):
    id: int
    master_id: int
    start_at: datetime
    end_at: datetime
