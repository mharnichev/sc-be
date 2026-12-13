from __future__ import annotations

from datetime import UTC, datetime, timedelta
import base64
import hashlib
import hmac
import re
import secrets
from typing import Any

import bcrypt
import jwt
from jwt.exceptions import InvalidTokenError as JWTError

from app.core.config import settings

ALGORITHM = "HS256"
_PASSLIB_SHA256 = re.compile(
    r"\$bcrypt-sha256\$(?:(v=2,t=2b,r=)|(2[ab]),)([0-9]{1,2})\$([./A-Za-z0-9]{22})\$([./A-Za-z0-9]{31})"
)


def verify_password(plain_password: str, hashed_password: str) -> bool:
    raw = plain_password.encode("utf-8")
    if b"\x00" in raw:
        return False
    if match := _PASSLIB_SHA256.fullmatch(hashed_password):
        # Passlib bcrypt_sha256 v2 uses the encoded salt as HMAC key.
        v2, legacy_type, rounds, salt, checksum = match.groups()
        digest = hmac.digest(salt.encode("ascii"), raw, "sha256") if v2 else hashlib.sha256(raw).digest()
        raw = base64.b64encode(digest)
        hashed_password = f"${legacy_type or '2b'}${int(rounds):02d}${salt}{checksum}"
    elif hashed_password.startswith("bcrypt_sha256$"):
        raw = hashlib.sha256(raw).hexdigest().encode("ascii")
        hashed_password = hashed_password.removeprefix("bcrypt_sha256$")
    else:
        raw = raw[:72]  # Legacy Passlib bcrypt truncated at this boundary.
    return bcrypt.checkpw(raw, hashed_password.encode("ascii"))


def _password_bytes(password: str) -> bytes:
    raw = password.encode("utf-8")
    if len(raw) > 72 or b"\x00" in raw:
        raise ValueError("Password must be at most 72 UTF-8 bytes and contain no NUL")
    return raw


def get_password_hash(password: str) -> str:
    return bcrypt.hashpw(_password_bytes(password), bcrypt.gensalt()).decode("ascii")


def get_registration_password_hash(password: str) -> str:
    """Keep Passlib's bcrypt_sha256 v2 format and full-input verification."""
    raw = _password_bytes(password)
    setting = bcrypt.gensalt()
    _, variant, rounds, salt = setting.decode("ascii").split("$")
    digest = hmac.digest(salt.encode("ascii"), raw, "sha256")
    checksum = bcrypt.hashpw(base64.b64encode(digest), setting)[-31:].decode("ascii")
    return f"$bcrypt-sha256$v=2,t={variant},r={int(rounds)}${salt}${checksum}"


def create_access_token(subject: str | Any, expires_delta: timedelta | None = None) -> str:
    expire = datetime.now(UTC) + (
        expires_delta or timedelta(minutes=settings.access_token_expire_minutes)
    )
    payload = {"sub": str(subject), "scope": "admin", "exp": expire}
    return jwt.encode(payload, settings.secret_key, algorithm=ALGORITHM)


def create_scoped_token(subject: str | Any, scope: str, expires_at: datetime, *, token_id: str | None = None, session_version: int = 0) -> str:
    payload = {"sub": str(subject), "scope": scope, "exp": expires_at}
    if token_id is not None:
        payload["jti"] = token_id
    if session_version:
        payload["sv"] = session_version
    return jwt.encode(payload, settings.secret_key, algorithm=ALGORITHM)


def create_scoped_access_token(
    subject: str | Any,
    scope: str,
    expires_delta: timedelta | None = None,
) -> str:
    expire = datetime.now(UTC) + (
        expires_delta or timedelta(minutes=settings.access_token_expire_minutes)
    )
    return create_scoped_token(subject=subject, scope=scope, expires_at=expire)


def decode_token(token: str) -> dict[str, Any]:
    return jwt.decode(token, settings.secret_key, algorithms=[ALGORITHM])


def get_token_subject(token: str) -> str | None:
    try:
        payload = decode_token(token)
    except JWTError:
        return None
    return payload.get("sub")


def get_token_scope(token: str) -> str | None:
    try:
        payload = decode_token(token)
    except JWTError:
        return None
    return payload.get("scope")


def generate_otp_code() -> str:
    return f"{secrets.randbelow(1_000_000):06d}"


def hash_otp_code(phone: str, code: str) -> str:
    payload = f"{phone}:{code}".encode("utf-8")
    return hmac.new(settings.secret_key.encode("utf-8"), payload, hashlib.sha256).hexdigest()


def verify_otp_code(phone: str, code: str, expected_hash: str) -> bool:
    return hmac.compare_digest(hash_otp_code(phone, code), expected_hash)
