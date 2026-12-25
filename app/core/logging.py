from __future__ import annotations

import contextvars
import logging
import re
from logging.config import dictConfig
from uuid import uuid4

request_id_var: contextvars.ContextVar[str] = contextvars.ContextVar("request_id", default="-")


class RequestIDContext:
    def set_request_id(self, request_id: str) -> None:
        request_id_var.set(request_id)

    def new_request_id(self) -> str:
        request_id = str(uuid4())
        self.set_request_id(request_id)
        return request_id


request_id_context = RequestIDContext()


class RequestIDFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        record.request_id = request_id_var.get()
        return True


class MonobankQueryFilter(logging.Filter):
    """Keep HTTP method/status diagnostics without invoice IDs in HTTPX URLs."""

    def filter(self, record: logging.LogRecord) -> bool:
        if record.msg == 'HTTP Request: %s %s "%s %d %s"' and isinstance(record.args, tuple) and len(record.args) == 5:
            method, url, version, status, reason = record.args
            url_text = str(url)
            if "/admin-telegram" in url_text or "/telegram/webhook" in url_text or "/public/shop-status" in url_text or "/shop/status" in url_text:
                return False
            if url_text.startswith("https://api.monobank.ua/api/merchant/invoice/"):
                record.args = method, url_text.partition("?")[0], version, status, reason
        return True


class RegistrationAccessFilter(logging.Filter):
    _verification_path = re.compile(r"(/master-registrations/email-verifications/)[^/?\s]+")

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple) and len(record.args) == 5:
            peer, method, path, version, status = record.args
            if isinstance(path, str) and ("/admin-telegram" in path or "/telegram/webhook" in path or "/public/shop-status" in path or "/shop/status" in path):
                return False
            if isinstance(path, str) and self._verification_path.search(path):
                redacted = self._verification_path.sub(r"\1[redacted]", path.partition("?")[0])
                record.args = peer, method, redacted, version, status
        return True


def configure_logging() -> None:
    dictConfig(
        {
            "version": 1,
            "disable_existing_loggers": False,
            "filters": {
                "request_id": {"()": RequestIDFilter},
                "monobank_query": {"()": MonobankQueryFilter},
                "registration_access": {"()": RegistrationAccessFilter},
            },
            "loggers": {
                "httpx": {"filters": ["monobank_query"]},
                "uvicorn.access": {"filters": ["registration_access"]},
            },
            "formatters": {
                "default": {
                    "format": "%(asctime)s %(levelname)s [%(name)s] [%(request_id)s] %(message)s",
                }
            },
            "handlers": {
                "console": {
                    "class": "logging.StreamHandler",
                    "formatter": "default",
                    "filters": ["request_id"],
                }
            },
            "root": {"level": "INFO", "handlers": ["console"]},
        }
    )
