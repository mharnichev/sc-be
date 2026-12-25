import json
import logging
from hmac import compare_digest, digest
import re
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
from io import BytesIO
from secrets import randbelow, token_urlsafe
from struct import error as StructError
from typing import Annotated, Literal
from unicodedata import category, combining, name as unicode_name, normalize
from zoneinfo import ZoneInfo

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request, Response, UploadFile
from app.core.security import get_registration_password_hash
from PIL import Image, ImageOps
from python_multipart.exceptions import MultipartParseError
from python_multipart.multipart import parse_options_header
from pydantic import BaseModel, EmailStr, StringConstraints, TypeAdapter, ValidationError, ValidationInfo, field_validator
from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import DataError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import undefer
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile as MultipartUpload
from starlette.formparsers import MultiPartException, MultiPartParser

from app.core.config import settings
from app.core.database import get_db_session
from app.dependencies.auth import get_backoffice_staff, get_superuser
from app.models.admin_user import AdminUser
from app.models.booking import Master
from app.models.master_registration import MasterRegistration
from app.models.upload import Upload
from app.services.booking import BookingServiceLayer
from app.services.customer_auth import CustomerAuthService
from app.services.email_notifications import email_notification_service
from app.services.shop_ingress_limits import (
    admit_registration_confirm,
    admit_registration_email,
    admit_registration_send,
)
from app.services.uploads import delete_upload_file, save_image_upload

Session = Annotated[AsyncSession, Depends(get_db_session)]
Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=2, max_length=255)]
PHOTO_FORMATS = frozenset({"JPEG", "PNG", "WEBP"})
MAX_PHOTO_BYTES = 5 * 1024 * 1024
VERIFICATION_LIFETIME = timedelta(hours=24)
CODE_LIFETIME = timedelta(minutes=10)
EXPIRED_RECORD_RETENTION = timedelta(days=7)
EMAIL = TypeAdapter(Annotated[EmailStr, StringConstraints(max_length=255)])
MULTIPART_BOUNDARY = re.compile(rb"[A-Za-z0-9'()+_,./:=? -]{1,70}")
logger = logging.getLogger(__name__)
booking_service = BookingServiceLayer()
public_router = APIRouter(prefix="/master-registrations")


backoffice_router = APIRouter(
    prefix="/master-registrations",
    dependencies=[Depends(get_backoffice_staff)],
)


class VerificationRequiredResponse(BaseModel):
    status: Literal["email_verification_required"] = "email_verification_required"
    verification_id: str


class PendingResponse(BaseModel):
    status: Literal["pending"] = "pending"


class RegistrationProfile(BaseModel):
    first_name: Name
    last_name: Name
    first_name_en: Name
    last_name_en: Name
    phone: Annotated[str, StringConstraints(strip_whitespace=True, min_length=3, max_length=50)]
    description: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]
    start_date: date


class RegistrationSubmission(RegistrationProfile):
    @field_validator("first_name", "last_name", "first_name_en", "last_name_en", mode="before")
    @classmethod
    def validate_name(cls, value: str, info: ValidationInfo) -> str:
        value = " ".join(clean_text(value).split())
        if not all(valid_name_word(word, english=info.field_name.endswith("_en"))
                   for word in re.split(r"(?:\. ?|[ '’ʼ\-‐‑])", value.removesuffix("."))):
            raise ValueError("Invalid name")
        return value

    @field_validator("description", mode="before")
    @classmethod
    def validate_plain_text(cls, value: str) -> str:
        value = clean_text(value, multiline=True)
        if "<" in value or ">" in value:
            raise ValueError("Use plain text")
        return value

    @field_validator("phone", mode="before")
    @classmethod
    def validate_phone(cls, value: str) -> str:
        value = clean_text(value)
        if len(value) > 50 or not re.fullmatch(r"\+?[0-9 ()-]+", value):
            raise ValueError("Invalid phone number")
        if ("(" in value or ")" in value) and not re.fullmatch(r"[^()]*\([0-9]{1,5}\)[^()]*", value):
            raise ValueError("Invalid phone number")
        digits = re.sub(r"[+ ()-]", "", value)
        if len(digits) == 10 and digits.startswith("0") and not value.startswith("+"):
            digits = "38" + digits
        if digits.startswith("0") or not 10 <= len(digits) <= 15:
            raise ValueError("Invalid phone number")
        return CustomerAuthService().normalize_phone(digits)

    @field_validator("start_date", mode="before")
    @classmethod
    def validate_start_date(cls, value: str) -> date:
        if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
            raise ValueError("Use YYYY-MM-DD")
        parsed = date.fromisoformat(value)
        latest = datetime.now(ZoneInfo("Europe/Kyiv")).date() + timedelta(days=366)
        if not date(2000, 1, 1) <= parsed <= latest:
            raise ValueError("Start date is outside the permitted range")
        return parsed


def clean_text(value: str, *, multiline: bool = False) -> str:
    if multiline:
        value = value.replace("\r\n", "\n").replace("\r", "\n").replace("\u2028", "\n").replace("\u2029", "\n")
    if any(
        (category(char).startswith("C") or char in "\u2028\u2029")
        and not (multiline and char in "\n\t")
        for char in value
    ):
        raise ValueError("Disallowed character")
    value = normalize("NFC", value).strip()
    return "\n".join(line.rstrip() for line in value.split("\n")) if multiline else value


def valid_name_word(word: str, *, english: bool) -> bool:
    if not word or not word[0].isalpha():
        return False
    alphabet = "LATIN " if english else "CYRILLIC "
    return all(
        (char.isalpha() and unicode_name(char, "").startswith(alphabet))
        or combining(char) > 0
        for char in word
    )


def field_error(field: str, code: str, *, status: int = 422) -> HTTPException:
    return HTTPException(status, [{"loc": ["body", field], "type": code}])


TEXT_FIELDS = (*RegistrationSubmission.model_fields, "email", "password")
FILE_FIELDS = ("photo", "avatar")


class RegistrationMultipartParser(MultiPartParser):
    complete = False
    file_bytes = 0
    header_bytes = 0

    def on_part_begin(self) -> None:
        super().on_part_begin()
        self.file_bytes = 0
        self.header_bytes = 0

    def count_header_bytes(self, size: int) -> None:
        self.header_bytes += size
        if self.header_bytes > 8192:
            raise MultiPartException("Registration part headers are too large")

    def on_header_field(self, data: bytes, start: int, end: int) -> None:
        self.count_header_bytes(end - start)
        super().on_header_field(data, start, end)

    def on_header_value(self, data: bytes, start: int, end: int) -> None:
        self.count_header_bytes(end - start)
        super().on_header_value(data, start, end)

    def on_part_data(self, data: bytes, start: int, end: int) -> None:
        if self._current_part.file is not None:
            self.file_bytes += end - start
            if self.file_bytes > min(MAX_PHOTO_BYTES, settings.max_upload_size_bytes):
                field = self._current_part.field_name
                if field in FILE_FIELDS:
                    raise field_error(field, "image_too_large", status=413)
                raise HTTPException(413, "File is too large")
        super().on_part_data(data, start, end)

    def on_part_end(self) -> None:
        if self._current_part.file is None:
            try:
                self._current_part.data.decode("utf-8")
            except UnicodeDecodeError:
                raise MultiPartException("Invalid UTF-8 in registration fields") from None
        super().on_part_end()

    def on_end(self) -> None:
        self.complete = True


class RegistrationResponse(RegistrationProfile):
    id: int
    email: EmailStr
    submitted_at: datetime
    has_avatar: bool
    approved: bool
    master_id: int | None


class ApproveResponse(BaseModel):
    master_id: int


def registration_response(registration: MasterRegistration) -> RegistrationResponse:
    return RegistrationResponse(
        **registration.profile,
        id=registration.id,
        email=registration.email,
        submitted_at=registration.submitted_at,
        has_avatar=registration.avatar_type is not None,
        approved=registration.approved_at is not None,
        master_id=registration.master_id,
    )


def canonical_photo(content: bytes, limit: int, field: str) -> bytes:
    try:
        with Image.open(BytesIO(content), formats=sorted(PHOTO_FORMATS)) as image:
            if (max(image.size) > 8192 or image.width * image.height > 25_000_000
                    or getattr(image, "is_animated", False)):
                raise ValueError("Invalid dimensions or animation")
            image.verify()
        with Image.open(BytesIO(content), formats=sorted(PHOTO_FORMATS)) as image:
            image.load()
            image = ImageOps.exif_transpose(image)
            pixels = image.convert("RGBA" if "A" in image.getbands() or "transparency" in image.info else "RGB")
            pixels.info.clear()
            output = BytesIO()
            pixels.save(output, format="WEBP", quality=90)
    except (Image.DecompressionBombError, OSError, ValueError, EOFError, SyntaxError, TypeError, StructError):
        raise field_error(field, "invalid_image") from None
    if output.tell() > limit:
        raise field_error(field, "image_too_large", status=413)
    return output.getvalue()


async def read_photo(file: MultipartUpload, field: str) -> bytes:
    limit = min(MAX_PHOTO_BYTES, settings.max_upload_size_bytes)
    content = await file.read(limit + 1)
    if len(content) > limit:
        raise field_error(field, "image_too_large", status=413)
    return await run_in_threadpool(canonical_photo, content, limit, field)


async def email_exists(session: AsyncSession, email: str) -> bool:
    return await session.scalar(select(AdminUser.id).where(func.lower(AdminUser.email) == email)) is not None


async def ensure_email_available(session: AsyncSession, email: str) -> None:
    if await email_exists(session, email):
        raise HTTPException(409, "An account already exists for this email")


@public_router.post("", status_code=202, openapi_extra={
    "requestBody": {"required": True, "content": {"multipart/form-data": {"schema": {
        "type": "object", "required": [*TEXT_FIELDS, "photo"],
        "properties": {
            **{field: {"type": "string"} for field in TEXT_FIELDS},
            **{field: {"type": "string", "format": "binary"} for field in FILE_FIELDS},
        },
    }}}},
})
async def submit_registration(
    request: Request, session: Session, background_tasks: BackgroundTasks,
) -> VerificationRequiredResponse:
    content_type, parameters = parse_options_header(request.headers.get("content-type", ""))
    if content_type.lower() != b"multipart/form-data":
        raise HTTPException(415, "Use multipart/form-data")
    if parameters.get(b"charset", b"utf-8").lower() != b"utf-8":
        raise HTTPException(400, "Use UTF-8 multipart fields")
    boundary = parameters.get(b"boundary", b"")
    if not MULTIPART_BOUNDARY.fullmatch(boundary) or boundary.endswith(b" "):
        raise HTTPException(400, "Invalid registration form")
    parser = RegistrationMultipartParser(
        request.headers, request.stream(), max_files=2, max_fields=len(TEXT_FIELDS) + 1, max_part_size=8192,
    )
    try:
        form = await parser.parse()
        if not parser.complete:
            raise MultiPartException("Incomplete registration")
    except BaseException as exc:
        for file in parser._files_to_close_on_error:
            file.close()
        if isinstance(exc, (MultiPartException, MultipartParseError)):
            raise HTTPException(400, "Invalid registration form") from None
        raise
    try:
        values = {}
        for field, value in form.multi_items():
            if field not in (*TEXT_FIELDS, *FILE_FIELDS):
                raise field_error("form", "unexpected_field")
            if field in values:
                raise field_error(field, "duplicate")
            if not isinstance(value, MultipartUpload if field in FILE_FIELDS else str):
                raise field_error(field, "invalid_type")
            values[field] = value
        for field in (*TEXT_FIELDS, "photo"):
            if field not in values:
                raise field_error(field, "missing")
        return await submit_profile(session, values, background_tasks, request)
    finally:
        await form.close()


def valid_registration_password(password: str) -> bool:
    distinct = {char for char in password if category(char)[0] in "LNPS"}
    return len(password) >= 15 and len(password.encode("utf-8")) <= 72 and len(distinct) >= 3 and "\x00" not in password


def verification_key(verification_id: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9_-]{43}", verification_id):
        raise HTTPException(404, "Verification not found")
    return sha256(f"master-registration:{verification_id}".encode()).hexdigest()


def verification_code_digest(key: str, code: str) -> str:
    return digest(settings.secret_key.encode(), f"registration-code:{key}:{code}".encode(), "sha256").hex()


def new_code(registration: MasterRegistration, now: datetime) -> str:
    number = randbelow(1_000_000)
    code = f"{number:06d}"
    hashed = verification_code_digest(registration.token_digest, code)
    if hashed == registration.code_digest:
        code = f"{(number + 1) % 1_000_000:06d}"
        hashed = verification_code_digest(registration.token_digest, code)
    registration.code_digest = hashed
    registration.code_expires_at = min(now + CODE_LIFETIME, registration.expires_at)
    return code


async def deliver_verification_code(email: str, code: str) -> None:
    try:
        await email_notification_service.send_master_registration_code(email, code)
    except Exception:
        # SMTP exceptions can contain recipient addresses and mail server details.
        logger.warning("Master registration verification email could not be sent")


async def email_already_registered(session: AsyncSession, email: str) -> bool:
    existing_account = select(AdminUser.id).where(func.lower(AdminUser.email) == email).exists()
    existing_application = select(MasterRegistration.id).where(
        func.lower(MasterRegistration.email) == email,
        MasterRegistration.verified_at.is_not(None),
        MasterRegistration.submitted_at.is_not(None),
    ).exists()
    return bool(await session.scalar(select(existing_account | existing_application)))


def ensure_registration_mail_configured() -> None:
    if not (settings.email_notifications_enabled and settings.smtp_from_email and settings.smtp_host):
        raise HTTPException(503, "Verification email is temporarily unavailable")


async def purge_expired_registrations(session: AsyncSession, now: datetime) -> None:
    expired = (
        select(MasterRegistration.id).where(
            MasterRegistration.verified_at.is_(None),
            MasterRegistration.code_expires_at.is_not(None),
        ).order_by(MasterRegistration.expires_at).limit(64).with_for_update(skip_locked=True)
    )
    await session.execute(delete(MasterRegistration).where(MasterRegistration.id.in_(
        expired.where(MasterRegistration.expires_at < now - EXPIRED_RECORD_RETENTION)
    )))
    await session.execute(update(MasterRegistration).where(MasterRegistration.id.in_(
        expired.where(MasterRegistration.expires_at <= now, MasterRegistration.photo.is_not(None))
    )).values(
        email="", submitted_at=None, profile=None, password_hash=None, photo=None, photo_type=None,
        avatar=None, avatar_type=None, code_digest=None,
    ))


async def submit_profile(
    session: AsyncSession, values: dict[str, str | MultipartUpload],
    background_tasks: BackgroundTasks, request: Request,
) -> VerificationRequiredResponse:
    try:
        mailbox = clean_text(values["email"])
        if "<" in mailbox or ">" in mailbox:
            raise ValueError("Use a mailbox address")
        email = EMAIL.validate_python(mailbox).lower()
    except ValueError:
        raise field_error("email", "invalid_email") from None
    password = values["password"]
    if not valid_registration_password(password):
        raise field_error("password", "invalid_password")
    try:
        profile = RegistrationSubmission.model_validate({
            field: values[field] for field in RegistrationSubmission.model_fields
        })
    except ValidationError as exc:
        raise HTTPException(422, [
            {"loc": ["body", *issue["loc"]], "type": issue["type"]}
            for issue in exc.errors(include_input=False, include_context=False, include_url=False)
        ]) from None

    photo = await read_photo(values["photo"], "photo")
    avatar = await read_photo(values["avatar"], "avatar") if "avatar" in values else None
    ensure_registration_mail_configured()
    await admit_registration_email(request, email)
    password_hash = await run_in_threadpool(get_registration_password_hash, password)
    already_registered = await email_already_registered(session, email)

    now = datetime.now(UTC)
    await purge_expired_registrations(session, now)
    verification_id = token_urlsafe(32)
    key = verification_key(verification_id)
    await admit_registration_send(key)
    # Keep the storage work uniform for known and new addresses. A decoy
    # never has submitted_at, so it cannot be confirmed or reviewed.
    registration = MasterRegistration(
        token_digest=key, email=email, expires_at=now + VERIFICATION_LIFETIME,
        submitted_at=None if already_registered else now,
        profile=profile.model_dump(mode="json"), password_hash=password_hash,
        photo=photo, photo_type="image/webp", avatar=avatar,
        avatar_type="image/webp" if avatar is not None else None,
    )
    code = new_code(registration, now)
    session.add(registration)
    await session.commit()
    if not already_registered:
        background_tasks.add_task(deliver_verification_code, email, code)
    return VerificationRequiredResponse(verification_id=verification_id)


async def lock_verification(session: AsyncSession, key: str) -> MasterRegistration:
    registration = await session.scalar(
        select(MasterRegistration).where(
            MasterRegistration.token_digest == key, MasterRegistration.code_expires_at.is_not(None),
        ).with_for_update()
    )
    if registration is None:
        raise HTTPException(404, "Verification not found")
    if registration.verified_at is None and registration.expires_at <= datetime.now(UTC):
        raise HTTPException(410, "Verification expired")
    return registration


@public_router.post("/email-verifications/{verification_id}/confirm", openapi_extra={
    "requestBody": {"required": True, "content": {"application/json": {"schema": {
        "type": "object", "required": ["code"], "additionalProperties": False,
        "properties": {"code": {"type": "string", "pattern": "^[0-9]{6}$"}},
    }}}},
})
async def confirm_email(verification_id: str, request: Request, session: Session) -> PendingResponse:
    key = verification_key(verification_id)
    try:
        payload = json.loads(await request.body(), object_pairs_hook=tuple)
    except ValueError:
        raise field_error("code", "invalid_code") from None
    if not isinstance(payload, tuple) or len(payload) != 1 or payload[0][0] != "code":
        raise field_error("code", "invalid_code")
    code = payload[0][1]
    if not isinstance(code, str) or not re.fullmatch(r"[0-9]{6}", code):
        raise field_error("code", "invalid_code")

    registration = await lock_verification(session, key)
    if registration.verified_at is not None:
        return PendingResponse()
    await admit_registration_confirm(key)
    now = datetime.now(UTC)
    matches = compare_digest(verification_code_digest(key, code), registration.code_digest or "0" * 64)
    if not matches or registration.code_expires_at <= now or registration.submitted_at is None:
        raise field_error("code", "invalid_or_expired_code")

    # Different handles for the same email can each have valid codes. Serialize
    # confirmation by normalized email and recheck eligibility after locking.
    lock_digest = digest(settings.secret_key.encode(), f"registration-email:{registration.email}".encode(), "sha256")
    await session.execute(select(func.pg_advisory_xact_lock(int.from_bytes(lock_digest[:8], "big", signed=True))))
    if await email_already_registered(session, registration.email):
        registration.submitted_at = None
        registration.profile = None
        registration.password_hash = None
        registration.photo = registration.avatar = None
        registration.photo_type = registration.avatar_type = None
    registration.verified_at = datetime.now(UTC)
    if registration.submitted_at is not None and registration.approved_at is None:
        from app.services.attention import notify
        await notify(session, 'master_verified', registration.id)
    registration.code_digest = None
    await session.commit()
    return PendingResponse()


@public_router.post("/email-verifications/{verification_id}/resend", status_code=204)
async def resend_email(
    verification_id: str, session: Session, background_tasks: BackgroundTasks, request: Request,
) -> Response:
    key = verification_key(verification_id)
    registration = await lock_verification(session, key)
    if registration.verified_at is not None:
        return Response(status_code=204)
    ensure_registration_mail_configured()
    await admit_registration_send(key)
    email = registration.email
    await admit_registration_email(request, email)
    code = new_code(registration, datetime.now(UTC))
    should_send = registration.submitted_at is not None and not await email_already_registered(session, email)
    await session.commit()
    if should_send:
        background_tasks.add_task(deliver_verification_code, email, code)
    return Response(status_code=204)


@backoffice_router.get("")
async def list_registrations(session: Session) -> list[RegistrationResponse]:
    registrations = await session.scalars(
        select(MasterRegistration)
        .where(
            MasterRegistration.verified_at.is_not(None),
            MasterRegistration.submitted_at.is_not(None),
            MasterRegistration.approved_at.is_(None),
        )
        .order_by(MasterRegistration.submitted_at.desc(), MasterRegistration.id.desc())
    )
    return [registration_response(registration) for registration in registrations]


@backoffice_router.get("/{registration_id}")
async def get_registration(registration_id: int, session: Session) -> RegistrationResponse:
    registration = await session.get(MasterRegistration, registration_id)
    if registration is None or registration.verified_at is None or registration.submitted_at is None:
        raise HTTPException(404, "Registration not found")
    return registration_response(registration)


@backoffice_router.get("/{registration_id}/photo/{kind}")
async def get_registration_photo(
    registration_id: int, kind: Literal["photo", "avatar"], session: Session
) -> Response:
    image_column = getattr(MasterRegistration, kind)
    type_column = getattr(MasterRegistration, f"{kind}_type")
    result = (
        await session.execute(select(image_column, type_column).where(
            MasterRegistration.id == registration_id,
            MasterRegistration.verified_at.is_not(None),
            MasterRegistration.submitted_at.is_not(None),
        ))
    ).one_or_none()
    if result is None or result[0] is None:
        raise HTTPException(404, "Photo not found")
    content, media_type = result
    return Response(content, media_type=media_type, headers={"Cache-Control": "private, no-store"})


@backoffice_router.delete("/{registration_id}", status_code=204, dependencies=[Depends(get_superuser)])
async def discard_registration(registration_id: int, session: Session) -> Response:
    registration = await session.get(MasterRegistration, registration_id, with_for_update=True)
    if registration is None or registration.verified_at is None or registration.submitted_at is None:
        raise HTTPException(404, "Registration not found")
    if registration.approved_at is not None:
        raise HTTPException(409, "Registration already approved")
    await session.delete(registration)
    await session.commit()
    return Response(status_code=204)


@backoffice_router.post("/{registration_id}/approve")
async def approve_registration(registration_id: int, session: Session) -> ApproveResponse:
    registration = await session.scalar(
        select(MasterRegistration)
        .where(MasterRegistration.id == registration_id)
        .options(
            undefer(MasterRegistration.password_hash),
            undefer(MasterRegistration.photo),
            undefer(MasterRegistration.avatar),
        )
        .with_for_update()
    )
    if registration is None or registration.verified_at is None or registration.submitted_at is None:
        raise HTTPException(404, "Registration not found")
    if registration.approved_at is not None:
        if registration.master_id is None:
            raise HTTPException(409, "The approved master was removed")
        return ApproveResponse(master_id=registration.master_id)

    email = registration.email
    await ensure_email_available(session, email)
    profile = RegistrationProfile.model_validate(registration.profile)
    user = AdminUser(email=registration.email, hashed_password=registration.password_hash, is_active=True)
    master = Master(
        admin_user=user,
        full_name=profile.first_name,
        last_name=profile.last_name,
        first_name_en=profile.first_name_en,
        last_name_en=profile.last_name_en,
        email=registration.email,
        phone=profile.phone,
        description=profile.description,
        is_active=False,
        show_on_master_block=False,
    )
    session.add(master)
    try:
        await session.flush()
    except IntegrityError as exc:
        await session.rollback()
        if await email_exists(session, email):
            raise HTTPException(409, "An account already exists for this email") from exc
        raise

    saved_paths: list[str] = []
    commit_started = False
    try:
        for kind, folder in (("photo", "barbers"), ("avatar", "barbers/avatars")):
            content = getattr(registration, kind)
            if content is None:
                continue
            with BytesIO(content) as image_file:
                upload_file = UploadFile(image_file, filename=kind)
                metadata = await save_image_upload(upload_file, folder=folder, allowed_formats=PHOTO_FORMATS)
            saved_paths.append(metadata["file_path"])
            setattr(master, f"{kind}_upload", Upload(**metadata))
            setattr(master, f"{kind}_url", metadata["file_url"])
        await booking_service.copy_active_base_services_to_master(session, master)
        registration.master_id = master.id
        registration.approved_at = datetime.now(UTC)
        registration.password_hash = None
        registration.photo = None
        registration.photo_type = None
        registration.avatar = None
        registration.avatar_type = None
        await session.flush()
        commit_started = True
        await session.commit()
    except BaseException as exc:
        try:
            await session.rollback()
        except Exception:
            logger.exception("Registration rollback failed")
        else:
            commit_rejected = isinstance(exc, (IntegrityError, DataError)) and not exc.connection_invalidated
            if not commit_started or commit_rejected:
                for path in saved_paths:
                    try:
                        delete_upload_file(path)
                    except OSError:
                        logger.exception("Failed to clean up a registration photo")
        raise
    return ApproveResponse(master_id=master.id)
