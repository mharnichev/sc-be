"""Admit credential requests and bound request bodies before FastAPI parses them."""
from fastapi import HTTPException, Request

from starlette._utils import get_route_path
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from app.services.shop_ingress_limits import (
    admit_backoffice_login,
    admit_master_registration,
    admit_registration_verification_source,
)


class ShopRequestSizeMiddleware:
    def __init__(self, app: ASGIApp, max_bytes: int = 65536):
        self.app = app
        self.max_bytes = max_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path = get_route_path(scope)
        registration = path.rstrip("/") == "/api/v1/public/master-registrations"
        backoffice_auth = path.startswith("/api/v1/backoffice/auth/")
        backoffice_sign_in = path.rstrip("/") in {
            "/api/v1/backoffice/auth/login",
            "/api/v1/backoffice/auth/session",
        }
        verification = path.startswith("/api/v1/public/master-registrations/email-verifications/")
        protected = registration or backoffice_auth or verification or any(path.startswith('/api/v1/public/' + part) for part in (
            'customers', 'orders', 'feedback', 'products', 'checkout-reminders',
        ))
        if scope['method'] not in {'POST', 'PATCH', 'PUT'} or not protected:
            await self.app(scope, receive, send)
            return
        credential_admission = (
            admit_master_registration if registration else
            admit_registration_verification_source if verification else
            admit_backoffice_login if backoffice_sign_in else None
        )
        if credential_admission and scope["method"] == "POST":
            try:
                await credential_admission(Request(scope))
            except HTTPException as exc:
                await JSONResponse({"detail": exc.detail}, exc.status_code, headers=exc.headers)(scope, receive, send)
                return
        limit = (10 * 1024 * 1024 + 65536) if registration else 1024 if verification else 8192 if backoffice_auth else self.max_bytes
        detail = "Request body too large" if registration or backoffice_auth or verification else "Request body exceeds 64 KiB"
        response = JSONResponse({"detail": detail}, status_code=413)
        headers = dict(scope.get('headers', []))
        try:
            declared = int(headers.get(b'content-length', b'0'))
        except ValueError:
            declared = 0
        if declared > limit:
            await response(scope, receive, send)
            return
        body = bytearray()
        while True:
            message = await receive()
            if message['type'] == 'http.disconnect':
                return
            chunk = message.get('body', b'')
            if len(body) + len(chunk) > limit:
                await response(scope, receive, send)
                return
            body.extend(chunk)
            if not message.get('more_body', False):
                break
        delivered = False

        async def replay():
            nonlocal delivered
            if not delivered:
                delivered = True
                message = {'type': 'http.request', 'body': bytes(body), 'more_body': False}
                body.clear()
                return message
            return await receive()

        await self.app(scope, replay, send)
