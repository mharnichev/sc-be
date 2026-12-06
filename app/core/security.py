from __future__ import annotations

from datetime import UTC, datetime, timedelta
import hashlib
import hmac
import secrets
from typing import Any

import jwt
from jwt.exceptions import InvalidTokenError as JWTError
from passlib.context import CryptContext

from app.core.config import settings

ALGORITHM = "HS256"
pwd_context = CryptContext(schemes=["bcrypt", "bcrypt_sha256"], deprecated="auto")


def verify_password(plain_password: str, hashed_password: str) -> bool:
    return pwd_context.verify(plain_password, hashed_password)


def get_password_hash(password: str) -> str:
    return pwd_context.hash(password)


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
