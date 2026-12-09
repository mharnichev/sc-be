from __future__ import annotations

import base64
from datetime import UTC, datetime, timedelta
import hashlib
import hmac
import secrets
import struct
from urllib.parse import quote

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from fastapi import HTTPException, Request, Response
from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.security import JWTError, create_scoped_token, decode_token
from app.models.admin_mfa_recovery_code import AdminMfaRecoveryCode
from app.models.admin_mfa_reset_code import AdminMfaResetCode
from app.models.admin_user import AdminUser
from app.utils.customer_sessions import session_version

MFA_CHALLENGE_COOKIE = "__Host-sc-backoffice-mfa"
MFA_CHALLENGE_SCOPE = "admin_mfa_challenge"
_MFA_SECRET_CONTEXT = b"soulcuts-admin-totp-secret-aesgcm-v1\0"
_MFA_AAD = b"soulcuts-admin-totp-secret-v1"


def new_totp_secret() -> str:
    return base64.b32encode(secrets.token_bytes(20)).decode("ascii").rstrip("=")


def encrypt_totp_secret(secret: str) -> str:
    nonce = secrets.token_bytes(12)
    ciphertext = AESGCM(_encryption_key()).encrypt(nonce, secret.encode("ascii"), _MFA_AAD)
    return base64.urlsafe_b64encode(nonce + ciphertext).rstrip(b"=").decode("ascii")


def decrypt_totp_secret(encrypted: str) -> str:
    raw = base64.urlsafe_b64decode(encrypted + "=" * (-len(encrypted) % 4))
    if len(raw) < 29:
        raise ValueError("Invalid encrypted TOTP secret")
    return AESGCM(_encryption_key()).decrypt(raw[:12], raw[12:], _MFA_AAD).decode("ascii")


def totp_uri(secret: str, email: str) -> str:
    label = quote(f"Soul Cuts:{email}", safe="")
    return f"otpauth://totp/{label}?secret={secret}&issuer=Soul%20Cuts&algorithm=SHA1&digits=6&period=30"


def matching_totp_counter(secret: str, code: str, *, now: datetime | None = None) -> int | None:
    if len(code) != 6 or not code.isascii() or not code.isdigit():
        return None
    try:
        key = base64.b32decode(secret + "=" * (-len(secret) % 8), casefold=False)
    except (ValueError, TypeError):
        return None
    timestamp = int((now or datetime.now(UTC)).timestamp())
    counter = timestamp // 30
    matches: list[tuple[int, int]] = []
    for offset in (-1, 0, 1):
        candidate = counter + offset
        digest = hmac.new(key, struct.pack(">Q", candidate), hashlib.sha1).digest()
        start = digest[-1] & 0x0F
        number = (struct.unpack(">I", digest[start:start + 4])[0] & 0x7FFFFFFF) % 1_000_000
        if hmac.compare_digest(f"{number:06d}", code):
            matches.append((candidate, offset))
    if not matches:
        return None
    return min(matches, key=lambda match: (abs(match[1]), match[1] > 0))[0]


def verify_encrypted_totp_counter(
    encrypted: str,
    code: str,
    *,
    last_used_step: int | None,
) -> int | None:
    try:
        matched_step = matching_totp_counter(decrypt_totp_secret(encrypted), code)
    except (InvalidTag, ValueError):
        return None
    if matched_step is None or (last_used_step is not None and matched_step <= last_used_step):
        return None
    return matched_step


def new_admin_recovery_codes() -> tuple[str, ...]:
    codes = []
    for _ in range(10):
        raw = secrets.token_hex(8).upper()
        codes.append("-".join(raw[index:index + 4] for index in range(0, len(raw), 4)))
    return tuple(codes)


def admin_recovery_code_digest(admin_id: int, code: str) -> str | None:
    normalized = code.replace("-", "").strip().upper()
    if len(normalized) != 16 or any(character not in "0123456789ABCDEF" for character in normalized):
        return None
    payload = f"soulcuts-admin-recovery-v1:{admin_id}:{normalized}".encode("ascii")
    return hashlib.sha256(payload).hexdigest()


async def replace_admin_recovery_codes(session: AsyncSession, admin_id: int) -> list[str]:
    codes = new_admin_recovery_codes()
    await session.execute(delete(AdminMfaRecoveryCode).where(AdminMfaRecoveryCode.admin_id == admin_id))
    digests = [admin_recovery_code_digest(admin_id, code) for code in codes]
    if any(digest is None for digest in digests):
        raise ValueError("Generated administrator recovery code is invalid")
    session.add_all(AdminMfaRecoveryCode(admin_id=admin_id, code_digest=digest) for digest in digests)
    return list(codes)


async def consume_admin_recovery_code(session: AsyncSession, admin_id: int, code: str) -> bool:
    digest = admin_recovery_code_digest(admin_id, code)
    if digest is None:
        return False
    consumed = await session.scalar(
        delete(AdminMfaRecoveryCode)
        .where(
            AdminMfaRecoveryCode.admin_id == admin_id,
            AdminMfaRecoveryCode.code_digest == digest,
        )
        .returning(AdminMfaRecoveryCode.id)
    )
    return consumed is not None


def new_email_reset_code() -> str:
    return f"{secrets.randbelow(100_000_000):08d}"


def email_reset_code_digest(admin_id: int, code: str) -> str:
    payload = f"soulcuts-admin-mfa-email-reset-v1:{admin_id}:{code}".encode("ascii")
    return hmac.new(settings.secret_key.encode("utf-8"), payload, hashlib.sha256).hexdigest()


def verify_email_reset_code(admin_id: int, code: str, expected_digest: str) -> bool:
    if len(code) != 8 or not code.isascii() or not code.isdigit():
        return False
    return hmac.compare_digest(email_reset_code_digest(admin_id, code), expected_digest)


async def clear_admin_recovery_codes(session: AsyncSession, admin_id: int) -> None:
    await session.execute(delete(AdminMfaRecoveryCode).where(AdminMfaRecoveryCode.admin_id == admin_id))


async def clear_admin_reset_code(session: AsyncSession, admin_id: int) -> None:
    await session.execute(delete(AdminMfaResetCode).where(AdminMfaResetCode.admin_id == admin_id))


async def store_admin_reset_code(
    session: AsyncSession,
    *,
    admin_id: int,
    code_digest: str,
    expires_at: datetime,
) -> None:
    statement = pg_insert(AdminMfaResetCode).values(
        admin_id=admin_id,
        code_digest=code_digest,
        attempts=0,
        expires_at=expires_at,
    )
    await session.execute(statement.on_conflict_do_update(
        index_elements=[AdminMfaResetCode.admin_id],
        set_={"code_digest": code_digest, "attempts": 0, "expires_at": expires_at, "created_at": datetime.now(UTC)},
    ))


def set_mfa_challenge(response: Response, user: AdminUser) -> None:
    expires_at = datetime.now(UTC) + timedelta(minutes=5)
    token = create_scoped_token(
        subject=user.id,
        scope=MFA_CHALLENGE_SCOPE,
        expires_at=expires_at,
        token_id=secrets.token_urlsafe(16),
        session_version=session_version(user),
    )
    response.headers["Cache-Control"] = "no-store, private"
    response.set_cookie(
        MFA_CHALLENGE_COOKIE,
        token,
        max_age=300,
        expires=expires_at,
        path="/",
        secure=True,
        httponly=True,
        samesite="lax",
    )


def clear_mfa_challenge(response: Response) -> None:
    response.delete_cookie(MFA_CHALLENGE_COOKIE, path="/", secure=True, httponly=True, samesite="lax")


async def require_mfa_challenge(request: Request, session: AsyncSession) -> AdminUser:
    token = request.cookies.get(MFA_CHALLENGE_COOKIE)
    try:
        claims = decode_token(token or "")
        user_id = int(claims["sub"])
        if claims.get("scope") != MFA_CHALLENGE_SCOPE or not claims.get("jti"):
            raise ValueError
    except (JWTError, KeyError, TypeError, ValueError):
        raise HTTPException(
            401,
            "MFA setup challenge expired",
            headers={"Cache-Control": "no-store, private"},
        ) from None

    user = await session.scalar(
        select(AdminUser)
        .where(AdminUser.id == user_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if (
        user is None
        or not user.is_active
        or user.security_locked_at is not None
        or claims.get("sv", 0) != session_version(user)
    ):
        raise HTTPException(
            401,
            "MFA setup challenge expired",
            headers={"Cache-Control": "no-store, private"},
        )
    return user


def _encryption_key() -> bytes:
    return hashlib.sha256(_MFA_SECRET_CONTEXT + settings.secret_key.encode("utf-8")).digest()
