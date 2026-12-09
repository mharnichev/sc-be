from __future__ import annotations

from datetime import UTC, datetime, timedelta

from fastapi import HTTPException, status
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import run_in_threadpool

from app.core.config import settings
from app.core.security import create_scoped_token, verify_password
from app.models.admin_user import AdminUser
from app.utils.customer_sessions import session_version

ADMIN_ACCESS_SCOPE = "admin"
DUMMY_PASSWORD_HASH = "$2b$12$2zBu8eiWq1BITlfGoGO9RerWvWbE4pkbUjaOiQh7v0SjF10milO3y"


def login_failed() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Incorrect email or password",
        headers={"WWW-Authenticate": "Bearer", "Cache-Control": "no-store, private"},
    )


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
        if not (valid and verified and user and user.is_active and not user.is_locked):
            raise login_failed()
        return user

    def issue_access_token(self, user: AdminUser) -> str:
        if user.totp_required or user.totp_reenrollment_required or user.totp_enabled:
            raise login_failed()
        return create_scoped_token(
            subject=user.id,
            scope=ADMIN_ACCESS_SCOPE,
            expires_at=datetime.now(UTC) + timedelta(minutes=settings.access_token_expire_minutes),
            session_version=session_version(user),
        )
