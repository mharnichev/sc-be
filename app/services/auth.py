from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from fastapi import HTTPException, status
from jose import JWTError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import run_in_threadpool

from app.core.config import settings
from app.core.security import create_scoped_token, decode_token, verify_password
from app.models.admin_user import AdminUser


ADMIN_ACCESS_SCOPE = "admin"
ADMIN_REFRESH_SCOPE = "admin_refresh"
DUMMY_PASSWORD_HASH = "$2b$12$2zBu8eiWq1BITlfGoGO9RerWvWbE4pkbUjaOiQh7v0SjF10milO3y"


def login_failed() -> HTTPException:
    return HTTPException(status_code=401, detail="Incorrect email or password",
                         headers={"WWW-Authenticate": "Bearer"})


@dataclass(frozen=True)
class TokenPair:
    access_token: str
    refresh_token: str


class AuthService:
    async def authenticate(self, session: AsyncSession, email: str, password: str) -> AdminUser:
        # Older account-creation paths can store mixed-case addresses.
        matches = (await session.scalars(
            select(AdminUser)
            .where(func.lower(AdminUser.email) == email.lower())
            .order_by((AdminUser.email == email).desc())
            .limit(2)
        )).all()
        user = matches[0] if matches and (len(matches) == 1 or matches[0].email == email) else None
        valid = 0 < len(password.encode("utf-8")) <= 1024 and "\x00" not in password
        candidate = password if valid else "invalid-password"
        password_hash = user.hashed_password if user and valid else DUMMY_PASSWORD_HASH
        try:
            verified = await run_in_threadpool(verify_password, candidate, password_hash)
        except ValueError:
            await run_in_threadpool(verify_password, candidate, DUMMY_PASSWORD_HASH)
            verified = False
        if not (valid and verified and user and user.is_active):
            raise login_failed()
        return user

    def issue_token_pair(self, user: AdminUser, *, session_expires_at: datetime | None = None) -> TokenPair:
        session_expires_at = session_expires_at or (
            datetime.now(UTC) + timedelta(days=settings.backoffice_refresh_token_expire_days)
        )
        access_expires_at = min(
            datetime.now(UTC) + timedelta(minutes=settings.access_token_expire_minutes),
            session_expires_at,
        )
        return TokenPair(
            access_token=create_scoped_token(
                subject=user.id,
                scope=ADMIN_ACCESS_SCOPE,
                expires_at=access_expires_at,
                session_version=user.session_version or 0,
            ),
            refresh_token=create_scoped_token(
                subject=user.id,
                scope=ADMIN_REFRESH_SCOPE,
                expires_at=session_expires_at,
                session_version=user.session_version or 0,
            ),
        )

    def issue_access_token(self, user: AdminUser) -> str:
        return self.issue_token_pair(user).access_token

    async def refresh_token_pair(self, session: AsyncSession, refresh_token: str) -> TokenPair:
        try:
            payload = decode_token(refresh_token)
        except JWTError:
            raise self._credentials_exception()

        if payload.get("scope") != ADMIN_REFRESH_SCOPE:
            raise self._credentials_exception()

        try:
            user_id = int(payload.get("sub"))
            session_expires_at = datetime.fromtimestamp(int(payload["exp"]), tz=UTC)
        except (TypeError, ValueError, KeyError):
            raise self._credentials_exception()

        user = await session.get(AdminUser, user_id)
        if not user or not user.is_active or payload.get("sv", 0) != (user.session_version or 0):
            raise self._credentials_exception()

        return self.issue_token_pair(user, session_expires_at=session_expires_at)

    def _credentials_exception(self) -> HTTPException:
        return HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Could not validate credentials",
            headers={"WWW-Authenticate": "Bearer"},
        )
