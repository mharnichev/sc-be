from __future__ import annotations

import asyncio
import logging
import smtplib
from ssl import create_default_context
from dataclasses import dataclass
from datetime import datetime
from email.message import EmailMessage
from email.utils import formataddr, make_msgid
from html import escape
from pathlib import Path
from string import Template

from app.core.config import settings
from app.services.booking import KYIV_TZ

logger = logging.getLogger(__name__)
EMAIL_ASSETS = Path(__file__).with_name("email_assets")


@dataclass(frozen=True)
class NewBookingEmail:
    booking_id: int
    master_name: str
    master_email: str | None
    service_name: str
    customer_name: str
    customer_phone: str
    customer_comment: str | None
    start_at: datetime
    end_at: datetime


@dataclass(frozen=True)
class FeedbackEmail:
    name: str
    email: str
    topic: str
    text: str
    order_id: int | None = None


class EmailNotificationService:
    async def send_master_registration_code(self, email: str, code: str) -> None:
        if not settings.email_notifications_enabled or not settings.smtp_from_email:
            raise RuntimeError("Registration email is unavailable")
        await asyncio.to_thread(self._send_message, self.build_master_registration_email(email, code))

    async def send_admin_mfa_reset_code(self, email: str, code: str) -> None:
        if not settings.email_notifications_enabled or not settings.smtp_from_email or not settings.smtp_host:
            raise RuntimeError("Administrator recovery email is unavailable")
        message = EmailMessage()
        message["Subject"] = "Код для відновлення двофакторної автентифікації Soul Cuts"
        message["From"] = formataddr((settings.smtp_from_name, settings.smtp_from_email))
        message["To"] = email
        message.set_content(
            f"Код для відновлення двофакторної автентифікації: {code}\n"
            "Код діє 10 хвилин і може бути використаний один раз.\n"
            "Якщо ви не починали відновлення, проігноруйте цей лист."
        )
        await asyncio.to_thread(self._send_message, message)

    def build_master_registration_email(self, email: str, code: str) -> EmailMessage:
        if not settings.smtp_from_email:
            raise RuntimeError("Registration email sender is unavailable")
        message = EmailMessage()
        message["Subject"] = "Підтвердіть email для реєстрації майстра Soul Cuts"
        message["From"] = formataddr((settings.smtp_from_name, settings.smtp_from_email))
        message["To"] = email
        message.set_content(
            f"Ваш код підтвердження: {code}\n"
            "Код діє 10 хвилин. Введіть його у формі, яку ви щойно заповнили.\n"
            "Після підтвердження заявку розгляне адміністратор.\n"
            "Якщо ви не починали реєстрацію, проігноруйте цей лист."
        )
        logo_cid = make_msgid()
        template = Template((EMAIL_ASSETS / "master-registration-code.html").read_text(encoding="utf-8"))
        message.add_alternative(template.substitute(code=escape(code), logo_cid=logo_cid[1:-1]), subtype="html")
        message.get_payload()[-1].add_related(
            (EMAIL_ASSETS / "soul-cuts-logo.png").read_bytes(),
            maintype="image",
            subtype="png",
            cid=logo_cid,
            disposition="inline",
        )
        return message

    async def send_feedback(self, feedback: FeedbackEmail) -> None:
        if not settings.email_notifications_enabled:
            raise RuntimeError("Email notifications are disabled")
        message = self.build_feedback_message(feedback)
        await asyncio.to_thread(self._send_message, message)

    def build_feedback_message(self, feedback: FeedbackEmail) -> EmailMessage:
        recipient = settings.feedback_recipient_email
        if not recipient:
            raise RuntimeError("FEEDBACK_RECIPIENT_EMAIL is required for contact requests")
        if not settings.smtp_from_email:
            raise RuntimeError("SMTP_FROM_EMAIL is required for email notifications")
        order_reference = f"\nЗамовлення: #{feedback.order_id}" if feedback.order_id is not None else ""
        message = EmailMessage()
        message["Subject"] = f"Звернення з магазину: {feedback.topic}"
        message["From"] = formataddr((settings.smtp_from_name, settings.smtp_from_email))
        message["To"] = recipient
        message["Reply-To"] = feedback.email
        message.set_content(
            f"Тема: {feedback.topic}\nІм’я: {feedback.name}\nEmail: {feedback.email}"
            f"{order_reference}\n\n{feedback.text}"
        )
        return message

    async def send_new_booking_to_master(self, notification: NewBookingEmail) -> None:
        if not notification.master_email:
            logger.info("Booking email notification skipped: master has no email", extra={"booking_id": notification.booking_id})
            return
        if not settings.email_notifications_enabled:
            logger.info(
                "Booking email notification skipped: email notifications are disabled",
                extra={"booking_id": notification.booking_id, "master_email": notification.master_email},
            )
            return

        message = self.build_new_booking_message(notification)
        await asyncio.to_thread(self._send_message, message)

    def build_new_booking_message(self, notification: NewBookingEmail) -> EmailMessage:
        if not settings.smtp_from_email:
            raise RuntimeError("SMTP_FROM_EMAIL is required for email notifications")

        start_at = notification.start_at.astimezone(KYIV_TZ)
        end_at = notification.end_at.astimezone(KYIV_TZ)
        comment = notification.customer_comment or "-"
        subject = f"Нова запис #{notification.booking_id}"
        body = (
            "Нова запис\n\n"
            f"Майстер: {notification.master_name}\n"
            f"Послуга: {notification.service_name}\n"
            f"Час: {start_at:%d.%m.%Y %H:%M} - {end_at:%H:%M}\n"
            f"Клієнт: {notification.customer_name}\n"
            f"Телефон: {notification.customer_phone}\n"
            f"Коментар: {comment}\n"
        )

        message = EmailMessage()
        message["Subject"] = subject
        message["From"] = formataddr((settings.smtp_from_name, settings.smtp_from_email))
        message["To"] = notification.master_email
        message.set_content(body)
        return message

    def _send_message(self, message: EmailMessage) -> None:
        if not settings.smtp_host:
            raise RuntimeError("SMTP_HOST is required for email notifications")

        with smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=settings.smtp_timeout_seconds) as smtp:
            if settings.smtp_use_tls:
                smtp.starttls(context=create_default_context())
            if settings.smtp_username and settings.smtp_password:
                smtp.login(settings.smtp_username, settings.smtp_password)
            refused_recipients = smtp.send_message(message)
            if refused_recipients:
                raise smtplib.SMTPRecipientsRefused(refused_recipients)


email_notification_service = EmailNotificationService()
