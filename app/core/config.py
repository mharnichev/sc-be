from __future__ import annotations

from functools import lru_cache
import re
from ipaddress import ip_address
from datetime import date
from string import Formatter
from typing import Literal
from urllib.parse import urlsplit

from pydantic import Field, SecretStr, computed_field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    shop_notice_scheduler_enabled: bool = Field(False, alias="SHOP_NOTICE_SCHEDULER_ENABLED")
    shop_notices_enabled: bool = Field(False, alias="SHOP_NOTICES_ENABLED")
    shop_notice_key: str = Field("", alias="SHOP_NOTICE_KEY", repr=False)

    @model_validator(mode="after")
    def shop_notice_config(self):
        if self.shop_notices_enabled and (len(self.shop_notice_key) < 32 or self.shop_notice_key == self.secret_key):
            raise ValueError("A dedicated SHOP_NOTICE_KEY is required")
        return self

    sentry_incident_store: str = Field(default="data/private/sentry-incidents.sqlite3", alias="SENTRY_INCIDENT_STORE")
    # Explicit switches preserve existing barber automation; checkout is unrelated.
    background_workers_enabled: bool = Field(default=True, alias="BACKGROUND_WORKERS_ENABLED")
    background_owner_heartbeat_seconds: float = Field(default=5, ge=0.1, le=60, alias="BACKGROUND_OWNER_HEARTBEAT_SECONDS")
    customer_activity_notification_scheduler_enabled: bool = Field(default=True, alias="CUSTOMER_ACTIVITY_NOTIFICATION_SCHEDULER_ENABLED")
    # Production/staging always enforce shared budgets; this opt-in is for local tests.
    shared_ingress_limits_enabled: bool = Field(default=False, alias="SHARED_INGRESS_LIMITS_ENABLED")
    otp_source_send_limit: int = Field(default=5, ge=1, le=1000, alias="OTP_SOURCE_SEND_LIMIT")
    otp_source_verify_limit: int = Field(default=20, ge=1, le=1000, alias="OTP_SOURCE_VERIFY_LIMIT")
    checkout_source_limit: int = Field(default=30, ge=1, le=1000, alias="CHECKOUT_SOURCE_LIMIT")
    feedback_source_limit: int = Field(default=5, ge=1, le=10000, alias="FEEDBACK_SOURCE_LIMIT")
    review_source_limit: int = Field(default=10, ge=1, le=10000, alias="REVIEW_SOURCE_LIMIT")
    profile_source_limit: int = Field(default=30, ge=1, le=10000, alias="PROFILE_SOURCE_LIMIT")
    product_detail_source_limit: int = Field(default=480, ge=1, le=10000, alias="PRODUCT_DETAIL_SOURCE_LIMIT")
    search_source_limit: int = Field(default=180, ge=1, le=10000, alias="SEARCH_SOURCE_LIMIT")
    cart_source_limit: int = Field(default=120, ge=1, le=10000, alias="CART_SOURCE_LIMIT")
    source_limit_window_seconds: int = Field(default=60, ge=1, le=3600, alias="SOURCE_LIMIT_WINDOW_SECONDS")

    shop_payment_resolutions_enabled: bool = Field(default=False, alias="SHOP_PAYMENT_RESOLUTIONS_ENABLED")
    shop_payment_resolution_manual_policy: dict | None = Field(default=None, alias="SHOP_PAYMENT_RESOLUTION_MANUAL_POLICY")
    shop_np_returns_enabled: bool = Field(default=False, alias="SHOP_NP_RETURNS_ENABLED")
    shop_np_return_live_transport_enabled: bool = Field(default=False, alias="SHOP_NP_RETURN_LIVE_TRANSPORT_ENABLED")
    shop_np_return_profile: dict | None = Field(default=None, alias="SHOP_NP_RETURN_PROFILE")
    shop_np_return_api_key: SecretStr | None = Field(default=None, alias="SHOP_NP_RETURN_API_KEY")
    shop_mono_webhook_url: str | None = Field(default=None, alias="SHOP_MONO_WEBHOOK_URL")
    shop_mono_webhook_public_key: str | None = Field(default=None, alias="SHOP_MONO_WEBHOOK_PUBLIC_KEY")
    shop_online_payment_enabled: bool = Field(default=False, alias="SHOP_ONLINE_PAYMENT_ENABLED")
    shop_online_payment_invoice_create_enabled: bool = Field(default=False, alias="SHOP_ONLINE_PAYMENT_INVOICE_CREATE_ENABLED")
    shop_online_payment_link_confirmed: bool = Field(default=False, alias="SHOP_ONLINE_PAYMENT_LINK_CONFIRMED")
    shop_online_payment_operator_id: int | None = Field(default=None, ge=1, alias="SHOP_ONLINE_PAYMENT_OPERATOR_ID")
    shop_online_payment_fiscal_policy: dict | None = Field(default=None, alias="SHOP_ONLINE_PAYMENT_FISCAL_POLICY")
    shop_payments_enabled: bool = Field(default=False, alias="SHOP_PAYMENTS_ENABLED")
    shop_payment_manual_policy: dict | None = Field(default=None, alias="SHOP_PAYMENT_MANUAL_POLICY")
    shop_monobank_live_transport_enabled: bool = Field(default=False, alias="SHOP_MONOBANK_LIVE_TRANSPORT_ENABLED")
    shop_monobank_profile: dict | None = Field(default=None, alias="SHOP_MONOBANK_PROFILE")
    shop_monobank_token: SecretStr | None = Field(default=None, alias="SHOP_MONOBANK_TOKEN")
    master_monobank_profile: dict | None = Field(default=None, alias="MASTER_MONOBANK_PROFILE")
    master_monobank_token: SecretStr | None = Field(default=None, alias="MASTER_MONOBANK_TOKEN")
    master_monobank_live_transport_enabled: bool = Field(default=False, alias="MASTER_MONOBANK_LIVE_TRANSPORT_ENABLED")
    master_mono_enabled: bool = Field(default=False, alias="MASTER_MONO_ENABLED")
    master_mono_invoice_create_enabled: bool = Field(default=False, alias="MASTER_MONO_INVOICE_CREATE_ENABLED")
    master_mono_refunds_enabled: bool = Field(default=False, alias="MASTER_MONO_REFUNDS_ENABLED")
    master_mono_checkbox_link_confirmed: bool = Field(default=False, alias="MASTER_MONO_CHECKBOX_LINK_CONFIRMED")
    master_mono_fiscal_policy: dict | None = Field(default=None, alias="MASTER_MONO_FISCAL_POLICY")
    master_mono_webhook_url: str | None = Field(default=None, alias="MASTER_MONO_WEBHOOK_URL")
    master_mono_webhook_public_key: str | None = Field(default=None, alias="MASTER_MONO_WEBHOOK_PUBLIC_KEY")
    master_mono_checkbox_read_token: SecretStr | None = Field(default=None, alias="MASTER_MONO_CHECKBOX_READ_TOKEN")
    master_mono_checkbox_register_id: str | None = Field(default=None, alias="MASTER_MONO_CHECKBOX_REGISTER_ID")
    mono_checkbox_auto_enabled: bool = Field(default=False, alias="MONO_CHECKBOX_AUTO_ENABLED")
    mono_checkbox_poll_seconds: int = Field(default=30, ge=10, le=3600, alias="MONO_CHECKBOX_POLL_SECONDS")
    mono_checkbox_poll_batch_size: int = Field(default=10, ge=1, le=50, alias="MONO_CHECKBOX_POLL_BATCH_SIZE")
    shop_mono_checkbox_enabled: bool = Field(default=False, alias="SHOP_MONO_CHECKBOX_ENABLED")
    shop_mono_checkbox_refunds_enabled: bool = Field(default=False, alias="SHOP_MONO_CHECKBOX_REFUNDS_ENABLED")
    shop_checkbox_enabled: bool = Field(default=False, alias="SHOP_CHECKBOX_ENABLED")
    shop_checkbox_live_transport_enabled: bool = Field(default=False, alias="SHOP_CHECKBOX_LIVE_TRANSPORT_ENABLED")
    shop_checkbox_profile: dict | None = Field(default=None, alias="SHOP_CHECKBOX_PROFILE")
    shop_checkbox_login: SecretStr | None = Field(default=None, alias="SHOP_CHECKBOX_LOGIN")
    shop_checkbox_password: SecretStr | None = Field(default=None, alias="SHOP_CHECKBOX_PASSWORD")
    shop_checkbox_license_key: SecretStr | None = Field(default=None, alias="SHOP_CHECKBOX_LICENSE_KEY")
    checkout_reminder_live_enabled: bool = Field(default=False, alias="CHECKOUT_REMINDER_LIVE_ENABLED")
    checkout_reminder_launch_approved: bool = Field(default=False, alias="CHECKOUT_REMINDER_LAUNCH_APPROVED")
    checkout_reminder_enabled: bool = Field(default=False, alias="CHECKOUT_REMINDER_ENABLED")
    checkout_reminder_scheduler_enabled: bool = Field(default=False, alias="CHECKOUT_REMINDER_SCHEDULER_ENABLED")
    checkout_reminder_dry_run: bool = Field(default=True, alias="CHECKOUT_REMINDER_DRY_RUN")
    checkout_reminder_delay_seconds: int = Field(default=7200, ge=60, le=172800, alias="CHECKOUT_REMINDER_DELAY_SECONDS")
    checkout_reminder_ttl_hours: int = Field(default=72, ge=1, le=168, alias="CHECKOUT_REMINDER_TTL_HOURS")
    checkout_reminder_retention_days: int = Field(default=7, ge=1, le=30, alias="CHECKOUT_REMINDER_RETENTION_DAYS")
    checkout_reminder_poll_seconds: int = Field(default=60, ge=10, le=3600, alias="CHECKOUT_REMINDER_POLL_SECONDS")
    checkout_reminder_source_limit: int = Field(default=20, ge=1, le=100, alias="CHECKOUT_REMINDER_SOURCE_LIMIT")
    checkout_reminder_shop_url: str = Field(default="", alias="CHECKOUT_REMINDER_SHOP_URL")
    checkout_reminder_logo_url: str = Field(default="", alias="CHECKOUT_REMINDER_LOGO_URL")
    checkout_reminder_support_email: str = Field(default="", alias="CHECKOUT_REMINDER_SUPPORT_EMAIL")
    checkout_reminder_asset_origins: list[str] = Field(default_factory=list, alias="CHECKOUT_REMINDER_ASSET_ORIGINS")
    checkout_reminder_media_origin: str = Field(default="", alias="CHECKOUT_REMINDER_MEDIA_ORIGIN")

    @field_validator("checkout_reminder_media_origin")
    @classmethod
    def validate_reminder_media_origin(cls, value: str) -> str:
        from urllib.parse import urlsplit
        if not value:
            return value
        try:
            parsed = urlsplit(value)
            if (re.search(r"[\x00-\x20\x7f\\]", value) or parsed.scheme != "https"
                    or not parsed.hostname or parsed.username or parsed.password
                    or parsed.path not in {"", "/"} or parsed.query or parsed.fragment):
                raise ValueError("Invalid reminder media origin")
            parsed.port
        except ValueError:
            raise ValueError("CHECKOUT_REMINDER_MEDIA_ORIGIN must be an HTTPS origin") from None
        return value.rstrip("/")

    shop_checkout_enabled: bool = Field(default=False, alias="SHOP_CHECKOUT_ENABLED")
    shop_checkout_pilot_enabled: bool = Field(default=False, alias="SHOP_CHECKOUT_PILOT_ENABLED")
    shop_checkout_pilot_customer_ids: str = Field(default="", alias="SHOP_CHECKOUT_PILOT_CUSTOMER_IDS")

    @field_validator("shop_checkout_pilot_customer_ids")
    @classmethod
    def validate_checkout_pilot_ids(cls, value: str) -> str:
        if value and (len(value) > 2099 or not re.fullmatch(r"[1-9][0-9]{0,18}(,[1-9][0-9]{0,18}){0,99}", value)):
            raise ValueError("Pilot customer IDs must be empty or a comma-separated list of positive integer IDs (max 100)")
        return value

    @property
    def checkout_pilot_customer_ids(self) -> frozenset[int]:
        # Also fail closed if settings are replaced without startup validation.
        value = self.shop_checkout_pilot_customer_ids
        try:
            self.validate_checkout_pilot_ids(value)
        except (ValueError, TypeError):
            return frozenset()
        return frozenset(int(item) for item in value.split(",")) if value else frozenset()

    @model_validator(mode="after")
    def checkout_pilot_requires_closed_public_checkout(self):
        if self.shop_checkout_pilot_enabled and self.shop_checkout_enabled:
            raise ValueError("Pilot checkout requires SHOP_CHECKOUT_ENABLED=false")
        return self

    @model_validator(mode="after")
    def browser_session_absolute_lifetimes_cover_idle_ttls(self):
        if self.backoffice_browser_session_absolute_ttl_days < self.backoffice_browser_session_idle_ttl_days:
            raise ValueError("Backoffice browser session absolute TTL must cover its idle TTL")
        if self.customer_browser_session_absolute_ttl_days < self.customer_browser_session_idle_ttl_days:
            raise ValueError("Customer browser session absolute TTL must cover its idle TTL")
        return self

    shop_order_operations_enabled: bool = Field(default=False, alias="SHOP_ORDER_OPERATIONS_ENABLED")
    shop_fiscal_mock_enabled: bool = Field(default=False, alias="SHOP_FISCAL_MOCK_ENABLED")
    shop_carrier_returns_mock_enabled: bool = Field(default=False, alias="SHOP_CARRIER_RETURNS_MOCK_ENABLED")
    provider_sandbox_enabled: bool = Field(default=False, alias="PROVIDER_SANDBOX_ENABLED")
    sandbox_provider_network_enabled: bool = Field(default=False, alias="SANDBOX_PROVIDER_NETWORK_ENABLED")
    sandbox_monobank_token: SecretStr | None = Field(default=None, alias="SANDBOX_MONOBANK_TOKEN")
    sandbox_monobank_token_sha256: str = Field(default="", alias="SANDBOX_MONOBANK_TOKEN_SHA256")
    sandbox_monobank_token_source: str = Field(default="", alias="SANDBOX_MONOBANK_TOKEN_SOURCE")
    sandbox_monobank_test_token_confirmed: bool = Field(default=False, alias="SANDBOX_MONOBANK_TEST_TOKEN_CONFIRMED")
    sandbox_checkbox_login: SecretStr | None = Field(default=None, alias="SANDBOX_CHECKBOX_LOGIN")
    sandbox_checkbox_password: SecretStr | None = Field(default=None, alias="SANDBOX_CHECKBOX_PASSWORD")
    sandbox_checkbox_license_key: SecretStr | None = Field(default=None, alias="SANDBOX_CHECKBOX_LICENSE_KEY")
    sandbox_checkbox_cash_register_id: str = Field(default="", alias="SANDBOX_CHECKBOX_CASH_REGISTER_ID")
    sandbox_checkbox_cashier_id: str = Field(default="", alias="SANDBOX_CHECKBOX_CASHIER_ID")
    sandbox_checkbox_organization_id: str = Field(default="", alias="SANDBOX_CHECKBOX_ORGANIZATION_ID")
    monobank_qr_mock_enabled: bool = Field(default=False, alias="MONOBANK_QR_MOCK_ENABLED")
    checkbox_ettn_mock_enabled: bool = Field(default=False, alias="CHECKBOX_ETTN_MOCK_ENABLED")
    checkbox_mock_enabled: bool = Field(default=False, alias="CHECKBOX_MOCK_ENABLED")
    np_mock_shipments_enabled: bool = Field(default=False, alias="NP_MOCK_SHIPMENTS_ENABLED")
    local_sales_simulation_enabled: bool = Field(default=False, alias="LOCAL_SALES_SIMULATION_ENABLED")
    app_name: str = Field(default="barbershop-platform", alias="APP_NAME")
    app_env: Literal["local", "development", "staging", "production", "test"] = Field(
        default="local",
        alias="APP_ENV",
    )
    debug: bool = Field(default=True, alias="DEBUG")
    secret_key: str = Field(default="change-me", alias="SECRET_KEY")
    access_token_expire_minutes: int = Field(default=60, alias="ACCESS_TOKEN_EXPIRE_MINUTES")
    backoffice_refresh_token_expire_days: int = Field(default=7, alias="BACKOFFICE_REFRESH_TOKEN_EXPIRE_DAYS")
    customer_access_token_expire_days: int = Field(default=30, alias="CUSTOMER_ACCESS_TOKEN_EXPIRE_DAYS")
    backoffice_browser_session_idle_ttl_days: int = Field(
        default=7, ge=1, le=3650, alias="BACKOFFICE_BROWSER_SESSION_IDLE_TTL_DAYS",
    )
    backoffice_browser_session_absolute_ttl_days: int = Field(
        default=30, ge=1, le=3650, alias="BACKOFFICE_BROWSER_SESSION_ABSOLUTE_TTL_DAYS",
    )
    customer_browser_session_idle_ttl_days: int = Field(
        default=30, ge=1, le=3650, alias="CUSTOMER_BROWSER_SESSION_IDLE_TTL_DAYS",
    )
    customer_browser_session_absolute_ttl_days: int = Field(
        default=365, ge=1, le=3650, alias="CUSTOMER_BROWSER_SESSION_ABSOLUTE_TTL_DAYS",
    )
    otp_code_ttl_minutes: int = Field(default=10, alias="OTP_CODE_TTL_MINUTES")
    otp_resend_interval_seconds: int = Field(default=120, alias="OTP_RESEND_INTERVAL_SECONDS")
    otp_max_sends_per_day: int = Field(default=3, alias="OTP_MAX_SENDS_PER_DAY")
    otp_max_verify_attempts_per_day: int = Field(default=5, alias="OTP_MAX_VERIFY_ATTEMPTS_PER_DAY")

    postgres_host: str = Field(default="localhost", alias="POSTGRES_HOST")
    postgres_port: int = Field(default=5432, alias="POSTGRES_PORT")
    postgres_db: str = Field(default="barbershop_platform", alias="POSTGRES_DB")
    postgres_user: str = Field(default="postgres", alias="POSTGRES_USER")
    postgres_password: str = Field(default="postgres", alias="POSTGRES_PASSWORD")
    database_url: str | None = Field(default=None, alias="DATABASE_URL")

    cors_origins: list[str] | str = Field(
        default=[
            "http://localhost:3000",
            "http://127.0.0.1:3000",
            "http://localhost:3001",
            "http://127.0.0.1:3001",
            "http://localhost:3002",
            "http://127.0.0.1:3002",
            "http://localhost:3003",
            "http://127.0.0.1:3003",
            "http://localhost:3004",
            "http://127.0.0.1:3004",
            "http://localhost:4040",
            "http://127.0.0.1:4040",
            "http://localhost:3010",
            "http://127.0.0.1:3010",
            "http://localhost:6060",
            "http://127.0.0.1:6060",
        ],
        alias="CORS_ORIGINS",
    )

    aws_region: str | None = Field(default=None, alias="AWS_REGION")
    aws_s3_bucket: str | None = Field(default=None, alias="AWS_S3_BUCKET")
    aws_access_key_id: str | None = Field(default=None, alias="AWS_ACCESS_KEY_ID")
    aws_secret_access_key: str | None = Field(default=None, alias="AWS_SECRET_ACCESS_KEY")
    campaign_run_scheduler_enabled: bool = Field(default=False, alias="CAMPAIGN_RUN_SCHEDULER_ENABLED")
    campaign_run_scheduler_interval_seconds: int = Field(
        default=30, ge=5, le=3600, alias="CAMPAIGN_RUN_SCHEDULER_INTERVAL_SECONDS"
    )
    sms_provider: str = Field(default="stub", alias="SMS_PROVIDER")
    sms_sender_name: str | None = Field(default="Soul Cuts", alias="SMS_SENDER_NAME")
    sms_club_token: str | None = Field(default=None, alias="SMS_CLUB_TOKEN")
    sms_club_base_url: str = Field(default="https://im.smsclub.mobi", alias="SMS_CLUB_BASE_URL")
    sms_club_account_key: str = Field(default="primary", min_length=1, max_length=128, alias="SMS_CLUB_ACCOUNT_KEY")
    sms_club_requests_per_second: float = Field(default=8.0, ge=0.1, le=8.0, alias="SMS_CLUB_REQUESTS_PER_SECOND")
    sms_queue_worker_enabled: bool = Field(default=True, alias="SMS_QUEUE_WORKER_ENABLED")
    sms_queue_poll_seconds: float = Field(default=0.1, ge=0.01, le=60, alias="SMS_QUEUE_POLL_SECONDS")
    sms_queue_batch_size: int = Field(default=50, ge=1, le=1000, alias="SMS_QUEUE_BATCH_SIZE")
    sms_queue_concurrency: int = Field(default=2, ge=1, le=16, alias="SMS_QUEUE_CONCURRENCY")
    sms_campaign_recipients_per_minute: int = Field(default=60, ge=1, le=480, alias="SMS_CAMPAIGN_RECIPIENTS_PER_MINUTE")
    sms_queue_max_attempts: int = Field(default=5, ge=1, le=10, alias="SMS_QUEUE_MAX_ATTEMPTS")
    sms_queue_retry_base_seconds: float = Field(default=1, ge=0.1, le=60, alias="SMS_QUEUE_RETRY_BASE_SECONDS")
    sms_queue_retry_max_seconds: float = Field(default=60, ge=1, le=3600, alias="SMS_QUEUE_RETRY_MAX_SECONDS")
    sms_queue_lease_seconds: int = Field(default=30, ge=15, le=300, alias="SMS_QUEUE_LEASE_SECONDS")
    sms_queue_wait_seconds: float = Field(default=30, ge=1, le=120, alias="SMS_QUEUE_WAIT_SECONDS")
    sms_queue_ttl_minutes: int = Field(default=1440, ge=1, le=10080, alias="SMS_QUEUE_TTL_MINUTES")

    sms_delivery_status_scheduler_enabled: bool = Field(
        default=True,
        alias="SMS_DELIVERY_STATUS_SCHEDULER_ENABLED",
    )
    sms_delivery_status_poll_interval_seconds: int = Field(
        default=60,
        ge=15,
        alias="SMS_DELIVERY_STATUS_POLL_INTERVAL_SECONDS",
    )
    sms_delivery_status_max_age_hours: int = Field(
        default=48,
        ge=1,
        le=168,
        alias="SMS_DELIVERY_STATUS_MAX_AGE_HOURS",
    )
    sms_otp_template: str = Field(
        default="⚿ Ваш код для входу в Soul Cuts: {code}. Нікому його не повідомляйте.",
        alias="SMS_OTP_TEMPLATE",
    )
    booking_sms_notifications_enabled: bool = Field(default=False, alias="BOOKING_SMS_NOTIFICATIONS_ENABLED")
    booking_auto_completion_enabled: bool = Field(default=True, alias="BOOKING_AUTO_COMPLETION_ENABLED")
    booking_auto_completion_starts_on: date = Field(
        default=date(2026, 10, 11), alias="BOOKING_AUTO_COMPLETION_STARTS_ON",
    )
    booking_auto_completion_interval_seconds: int = Field(
        default=3600, ge=10, le=3600, alias="BOOKING_AUTO_COMPLETION_INTERVAL_SECONDS",
    )
    booking_sms_reminders_enabled: bool = Field(default=False, alias="BOOKING_SMS_REMINDERS_ENABLED")
    booking_sms_two_hour_reminders_enabled: bool = Field(default=True, alias="BOOKING_SMS_TWO_HOUR_REMINDERS_ENABLED")
    booking_sms_two_hour_reminder_lead_hours: int = Field(default=2, ge=1, alias="BOOKING_SMS_TWO_HOUR_REMINDER_LEAD_HOURS")
    booking_sms_two_hour_reminder_window_minutes: int = Field(
        default=30,
        ge=1,
        alias="BOOKING_SMS_TWO_HOUR_REMINDER_WINDOW_MINUTES",
    )
    booking_sms_confirmation_template: str = Field(
        default=(
            "Ви записані до майстра {master_name} на {appointment_date} о {appointment_time}. "
            "Чекаємо у {barbershop_name}."
        ),
        alias="BOOKING_SMS_CONFIRMATION_TEMPLATE",
    )
    booking_sms_two_hour_reminder_template: str = Field(
        default=(
            "Нагадуємо, сьогодні о {appointment_time} у вас візит до майстра {master_name}. "
            "Будемо раді бачити вас у {barbershop_name}."
        ),
        alias="BOOKING_SMS_TWO_HOUR_REMINDER_TEMPLATE",
    )
    customer_activity_token_ttl_days: int = Field(
        default=30, ge=1, le=90, alias="CUSTOMER_ACTIVITY_TOKEN_TTL_DAYS"
    )
    customer_activity_token_max_days: int = Field(
        default=90, ge=1, le=90, alias="CUSTOMER_ACTIVITY_TOKEN_MAX_DAYS"
    )
    customer_activity_browser_session_ttl_days: int = Field(
        default=30,
        ge=1,
        le=31,
        alias="CUSTOMER_ACTIVITY_BROWSER_SESSION_TTL_DAYS",
    )
    customer_activity_public_path: str = Field(
        default="/booking/manage", alias="CUSTOMER_ACTIVITY_PUBLIC_PATH"
    )
    customer_activity_cancel_public_path: str = Field(
        default="/booking/cancel", alias="CUSTOMER_ACTIVITY_CANCEL_PUBLIC_PATH"
    )
    waitlist_request_expiry_days: int = Field(default=90, ge=1, le=120, alias="WAITLIST_REQUEST_EXPIRY_DAYS")
    waitlist_offer_hold_minutes: int = Field(default=10, ge=2, le=30, alias="WAITLIST_OFFER_HOLD_MINUTES")
    waitlist_offer_frequency_minutes: int = Field(
        default=60,
        ge=0,
        le=1440,
        alias="WAITLIST_OFFER_FREQUENCY_MINUTES",
    )
    waitlist_offer_scheduler_enabled: bool = Field(default=True, alias="WAITLIST_OFFER_SCHEDULER_ENABLED")
    waitlist_offer_scheduler_interval_seconds: int = Field(
        default=60,
        ge=15,
        alias="WAITLIST_OFFER_SCHEDULER_INTERVAL_SECONDS",
    )
    waitlist_quiet_hours_from: str = Field(default="20:00", alias="WAITLIST_QUIET_HOURS_FROM")
    waitlist_quiet_hours_to: str = Field(default="10:00", alias="WAITLIST_QUIET_HOURS_TO")
    waitlist_offer_public_path: str = Field(
        default="/booking/waitlist-offer",
        alias="WAITLIST_OFFER_PUBLIC_PATH",
    )
    waitlist_offer_sms_template: str = Field(
        default=(
            "Звільнився час у {master_name}: {appointment_date} о {appointment_time}. "
            "Підтвердіть запис протягом {hold_minutes} хв: {booking_link}"
        ),
        alias="WAITLIST_OFFER_SMS_TEMPLATE",
    )
    email_notifications_enabled: bool = Field(default=False, alias="EMAIL_NOTIFICATIONS_ENABLED")
    smtp_host: str | None = Field(default=None, alias="SMTP_HOST")
    smtp_port: int = Field(default=587, alias="SMTP_PORT")
    smtp_username: str | None = Field(default=None, alias="SMTP_USERNAME")
    smtp_password: str | None = Field(default=None, alias="SMTP_PASSWORD")
    smtp_from_email: str | None = Field(default=None, alias="SMTP_FROM_EMAIL")
    feedback_recipient_email: str | None = Field(default=None, alias="FEEDBACK_RECIPIENT_EMAIL")
    smtp_from_name: str = Field(default="Soulcuts", alias="SMTP_FROM_NAME")
    smtp_use_tls: bool = Field(default=True, alias="SMTP_USE_TLS")
    smtp_timeout_seconds: int = Field(default=10, alias="SMTP_TIMEOUT_SECONDS")
    brevo_sync_enabled: bool = Field(default=False, alias="BREVO_SYNC_ENABLED")
    brevo_api_key: str | None = Field(default=None, alias="BREVO_API_KEY")
    brevo_contact_list_id: int | None = Field(default=None, alias="BREVO_CONTACT_LIST_ID")
    brevo_api_base_url: str = Field(default="https://api.brevo.com/v3", alias="BREVO_API_BASE_URL")
    brevo_timeout_seconds: int = Field(default=10, alias="BREVO_TIMEOUT_SECONDS")
    google_business_client_id: str | None = Field(default=None, alias="GOOGLE_BUSINESS_CLIENT_ID")
    google_business_client_secret: str | None = Field(default=None, alias="GOOGLE_BUSINESS_CLIENT_SECRET")
    google_business_refresh_token: str | None = Field(default=None, alias="GOOGLE_BUSINESS_REFRESH_TOKEN")
    google_business_account_id: str | None = Field(default=None, alias="GOOGLE_BUSINESS_ACCOUNT_ID")
    google_business_location_id: str | None = Field(default=None, alias="GOOGLE_BUSINESS_LOCATION_ID")
    google_business_reviews_cache_ttl_days: int = Field(default=30, alias="GOOGLE_BUSINESS_REVIEWS_CACHE_TTL_DAYS")
    google_business_reviews_page_size: int = Field(default=50, alias="GOOGLE_BUSINESS_REVIEWS_PAGE_SIZE")
    google_business_reviews_max_pages: int = Field(default=5, alias="GOOGLE_BUSINESS_REVIEWS_MAX_PAGES")
    google_business_reviews_order_by: str = Field(default="updateTime desc", alias="GOOGLE_BUSINESS_REVIEWS_ORDER_BY")
    np_tracking_enabled: bool = Field(default=False, alias="NP_TRACKING_ENABLED")
    np_tracking_poll_seconds: int = Field(default=60, ge=10, alias="NP_TRACKING_POLL_SECONDS")
    np_tracking_interval_seconds: int = Field(default=1800, ge=60, alias="NP_TRACKING_INTERVAL_SECONDS")
    np_tracking_cooldown_seconds: int = Field(default=300, ge=60, alias="NP_TRACKING_COOLDOWN_SECONDS")
    np_tracking_stale_seconds: int = Field(default=7200, ge=60, alias="NP_TRACKING_STALE_SECONDS")
    np_tracking_batch_size: int = Field(default=100, ge=1, le=100, alias="NP_TRACKING_BATCH_SIZE")
    np_tracking_request_interval_seconds: int = Field(default=2, ge=1, alias="NP_TRACKING_REQUEST_INTERVAL_SECONDS")
    np_tracking_max_backoff_seconds: int = Field(default=86400, ge=60, alias="NP_TRACKING_MAX_BACKOFF_SECONDS")
    np_tracking_terminal_interval_seconds: int = Field(default=86400, ge=60, alias="NP_TRACKING_TERMINAL_INTERVAL_SECONDS")
    nova_poshta_api_key: str | None = Field(default=None, alias="NOVA_POSHTA_API_KEY")
    nova_poshta_api_url: str = Field(default="https://api.novaposhta.ua/v2.0/json/", alias="NOVA_POSHTA_API_URL")
    nova_poshta_timeout_seconds: int = Field(default=10, alias="NOVA_POSHTA_TIMEOUT_SECONDS")
    nova_poshta_directory_enabled: bool = Field(default=True, alias="NOVA_POSHTA_DIRECTORY_ENABLED")
    nova_poshta_directory_refresh_hours: int = Field(default=8, ge=1, alias="NOVA_POSHTA_DIRECTORY_REFRESH_HOURS")
    nova_poshta_directory_poll_seconds: int = Field(default=3600, ge=60, alias="NOVA_POSHTA_DIRECTORY_POLL_SECONDS")
    product_top_scheduler_enabled: bool = Field(default=True, alias="PRODUCT_TOP_SCHEDULER_ENABLED")
    product_top_check_interval_days: int = Field(default=7, ge=1, alias="PRODUCT_TOP_CHECK_INTERVAL_DAYS")
    product_top_refresh_interval_days: int = Field(default=30, ge=1, alias="PRODUCT_TOP_REFRESH_INTERVAL_DAYS")
    product_top_window_days: int = Field(default=30, ge=1, alias="PRODUCT_TOP_WINDOW_DAYS")
    product_top_fraction: float = Field(default=0.1, gt=0, le=1, alias="PRODUCT_TOP_FRACTION")
    product_top_max_products: int = Field(default=8, ge=1, alias="PRODUCT_TOP_MAX_PRODUCTS")
    product_top_min_unique_views: int = Field(default=30, ge=0, alias="PRODUCT_TOP_MIN_UNIQUE_VIEWS")
    product_top_min_paid_orders: int = Field(default=3, ge=0, alias="PRODUCT_TOP_MIN_PAID_ORDERS")
    product_view_retention_days: int = Field(default=90, ge=30, alias="PRODUCT_VIEW_RETENTION_DAYS")
    service_popularity_scheduler_enabled: bool = Field(
        default=True,
        alias="SERVICE_POPULARITY_SCHEDULER_ENABLED",
    )
    service_popularity_check_interval_days: int = Field(
        default=7,
        ge=1,
        alias="SERVICE_POPULARITY_CHECK_INTERVAL_DAYS",
    )
    service_popularity_refresh_interval_days: int = Field(
        default=30,
        ge=1,
        alias="SERVICE_POPULARITY_REFRESH_INTERVAL_DAYS",
    )
    service_popularity_window_days: int = Field(
        default=30,
        ge=1,
        alias="SERVICE_POPULARITY_WINDOW_DAYS",
    )
    admin_telegram_orders_enabled: bool = Field(False, alias="ADMIN_TELEGRAM_ORDERS_ENABLED")
    telegram_bot_token: str | None = Field(default=None, alias="TELEGRAM_BOT_TOKEN")
    telegram_bot_username: str | None = Field(default=None, alias="TELEGRAM_BOT_USERNAME")
    telegram_api_base_url: str = Field(default="https://api.telegram.org", alias="TELEGRAM_API_BASE_URL")
    telegram_send_timeout_seconds: int = Field(default=10, alias="TELEGRAM_SEND_TIMEOUT_SECONDS")
    telegram_booking_mini_app_url: str | None = Field(default=None, alias="TELEGRAM_BOOKING_MINI_APP_URL")
    telegram_webhook_secret: str | None = Field(default=None, alias="TELEGRAM_WEBHOOK_SECRET")
    public_api_base_url: str | None = Field(default=None, alias="PUBLIC_API_BASE_URL")
    public_site_url: str = Field(default="https://soulcuts.com.ua", alias="PUBLIC_SITE_URL")
    backoffice_url: str = Field(default="https://admin.soulcuts.com.ua", alias="BACKOFFICE_URL")
    messaging_max_retry_attempts: int = Field(default=3, alias="MESSAGING_MAX_RETRY_ATTEMPTS")
    messaging_retry_delay_minutes: int = Field(default=15, alias="MESSAGING_RETRY_DELAY_MINUTES")
    messaging_batch_size: int = Field(default=50, alias="MESSAGING_BATCH_SIZE")
    master_schedule_reminder_scheduler_enabled: bool = Field(
        default=True,
        alias="MASTER_SCHEDULE_REMINDER_SCHEDULER_ENABLED",
    )
    master_schedule_reminder_scheduler_interval_seconds: int = Field(
        default=300,
        ge=15,
        alias="MASTER_SCHEDULE_REMINDER_SCHEDULER_INTERVAL_SECONDS",
    )
    messaging_default_review_url: str | None = Field(default=None, alias="MESSAGING_DEFAULT_REVIEW_URL")
    review_request_delay_minutes: int = Field(default=0, ge=0, alias="REVIEW_REQUEST_DELAY_MINUTES")
    review_daily_send_time: str = Field(default="10:00", alias="REVIEW_DAILY_SEND_TIME")
    review_request_lookback_hours: int = Field(default=24, ge=1, le=168, alias="REVIEW_REQUEST_LOOKBACK_HOURS")
    review_token_ttl_days: int = Field(default=14, ge=1, le=30, alias="REVIEW_TOKEN_TTL_DAYS")
    review_comment_max_length: int = Field(default=2000, ge=100, le=10000, alias="REVIEW_COMMENT_MAX_LENGTH")
    review_frequency_cap_days: int = Field(default=90, ge=0, alias="REVIEW_FREQUENCY_CAP_DAYS")
    review_submitted_frequency_cap_days: int = Field(
        default=270,
        ge=0,
        alias="REVIEW_SUBMITTED_FREQUENCY_CAP_DAYS",
    )
    review_quiet_hours_from: str = Field(default="20:00", alias="REVIEW_QUIET_HOURS_FROM")
    review_quiet_hours_to: str = Field(default="10:00", alias="REVIEW_QUIET_HOURS_TO")
    review_request_scheduler_enabled: bool = Field(default=True, alias="REVIEW_REQUEST_SCHEDULER_ENABLED")
    review_request_scheduler_interval_seconds: int = Field(
        default=60,
        ge=15,
        alias="REVIEW_REQUEST_SCHEDULER_INTERVAL_SECONDS",
    )
    review_validation_rate_limit: int = Field(default=30, ge=1, alias="REVIEW_VALIDATION_RATE_LIMIT")
    review_submission_rate_limit: int = Field(default=5, ge=1, alias="REVIEW_SUBMISSION_RATE_LIMIT")
    review_public_author_names_enabled: bool = Field(default=False, alias="REVIEW_PUBLIC_AUTHOR_NAMES_ENABLED")
    review_public_path: str = Field(default="/masters", alias="REVIEW_PUBLIC_PATH")
    repeat_booking_scheduler_enabled: bool = Field(default=True, alias="REPEAT_BOOKING_SCHEDULER_ENABLED")
    repeat_booking_scheduler_interval_seconds: int = Field(
        default=60, ge=15, alias="REPEAT_BOOKING_SCHEDULER_INTERVAL_SECONDS"
    )
    repeat_booking_delay_days: int = Field(default=28, ge=1, le=365, alias="REPEAT_BOOKING_DELAY_DAYS")
    repeat_booking_service_delay_days: dict[int, int] = Field(
        default_factory=dict, alias="REPEAT_BOOKING_SERVICE_DELAY_DAYS"
    )
    repeat_booking_frequency_cap_days: int = Field(
        default=30, ge=0, le=365, alias="REPEAT_BOOKING_FREQUENCY_CAP_DAYS"
    )
    repeat_booking_token_ttl_days: int = Field(
        default=30, ge=1, le=90, alias="REPEAT_BOOKING_TOKEN_TTL_DAYS"
    )
    repeat_booking_public_path: str = Field(default="/booking/repeat", alias="REPEAT_BOOKING_PUBLIC_PATH")
    repeat_booking_quiet_hours_from: str = Field(default="20:00", alias="REPEAT_BOOKING_QUIET_HOURS_FROM")
    repeat_booking_quiet_hours_to: str = Field(default="10:00", alias="REPEAT_BOOKING_QUIET_HOURS_TO")
    repeat_booking_telegram_template: str = Field(
        default=(
            "Привіт, {customer_name}! Час оновити стрижку?\n\n"
            "Поверніться до {master_name} з тією ж послугою — оберіть лише зручний час:\n"
            "{repeat_booking_link}"
        ),
        alias="REPEAT_BOOKING_TELEGRAM_TEMPLATE",
    )
    booking_funnel_hash_secret: str | None = Field(default=None, alias="BOOKING_FUNNEL_HASH_SECRET")
    booking_funnel_event_rate_limit: int = Field(
        default=120,
        ge=1,
        alias="BOOKING_FUNNEL_EVENT_RATE_LIMIT",
    )
    booking_funnel_digest_scheduler_enabled: bool = Field(
        default=True,
        alias="BOOKING_FUNNEL_DIGEST_SCHEDULER_ENABLED",
    )
    booking_funnel_digest_scheduler_interval_seconds: int = Field(
        default=3600,
        ge=60,
        alias="BOOKING_FUNNEL_DIGEST_SCHEDULER_INTERVAL_SECONDS",
    )
    booking_funnel_no_slot_alert_min_count: int = Field(
        default=3,
        ge=1,
        alias="BOOKING_FUNNEL_NO_SLOT_ALERT_MIN_COUNT",
    )
    booking_funnel_no_slot_alert_rate_percent: float = Field(
        default=20.0,
        ge=0,
        le=100,
        alias="BOOKING_FUNNEL_NO_SLOT_ALERT_RATE_PERCENT",
    )
    booking_funnel_stale_schedule_alert_count: int = Field(
        default=1,
        ge=1,
        alias="BOOKING_FUNNEL_STALE_SCHEDULE_ALERT_COUNT",
    )
    booking_funnel_error_alert_count: int = Field(
        default=1,
        ge=1,
        alias="BOOKING_FUNNEL_ERROR_ALERT_COUNT",
    )
    booking_funnel_meaningful_step_sessions: int = Field(
        default=5,
        ge=1,
        alias="BOOKING_FUNNEL_MEANINGFUL_STEP_SESSIONS",
    )
    barbershop_name: str = Field(default="Soul Cuts", alias="BARBERSHOP_NAME")
    upload_dir: str = Field(default="data/uploads", alias="UPLOAD_DIR")
    upload_url_prefix: str = Field(default="/media", alias="UPLOAD_URL_PREFIX")
    max_upload_size_bytes: int = Field(default=5 * 1024 * 1024, alias="MAX_UPLOAD_SIZE_BYTES")
    sentry_dsn: str | None = Field(default=None, alias="SENTRY_DSN")
    sentry_release: str | None = Field(default=None, alias="SENTRY_RELEASE")
    sentry_traces_sample_rate: float = Field(default=0.05, ge=0, le=1, alias="SENTRY_TRACES_SAMPLE_RATE")
    sentry_event_throttle_seconds: int = Field(default=600, ge=0, alias="SENTRY_EVENT_THROTTLE_SECONDS")

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    @field_validator("cors_origins", mode="before")
    @classmethod
    def parse_cors_origins(cls, value: str | list[str]) -> list[str]:
        if isinstance(value, str):
            return [item.strip() for item in value.split(",") if item.strip()]
        return value

    @field_validator("brevo_contact_list_id", mode="before")
    @classmethod
    def parse_optional_int(cls, value: str | int | None) -> int | None:
        if value == "":
            return None
        return value

    @field_validator(
        "waitlist_quiet_hours_from",
        "waitlist_quiet_hours_to",
        "repeat_booking_quiet_hours_from",
        "repeat_booking_quiet_hours_to",
    )
    @classmethod
    def validate_waitlist_quiet_hour(cls, value: str) -> str:
        try:
            hour, minute = (int(part) for part in value.split(":", maxsplit=1))
        except (TypeError, ValueError) as exc:
            raise ValueError("waitlist quiet hours must use HH:MM") from exc
        if not (0 <= hour <= 23 and 0 <= minute <= 59):
            raise ValueError("waitlist quiet hours must use HH:MM")
        return f"{hour:02d}:{minute:02d}"

    @field_validator("repeat_booking_service_delay_days")
    @classmethod
    def validate_repeat_booking_service_delays(cls, value: dict[int, int]) -> dict[int, int]:
        if any(service_id <= 0 or not 1 <= days <= 365 for service_id, days in value.items()):
            raise ValueError("repeat booking service cadence must map positive service ids to 1..365 days")
        return value

    @field_validator("repeat_booking_telegram_template")
    @classmethod
    def validate_repeat_booking_template(cls, value: str) -> str:
        allowed = {"customer_name", "master_name", "repeat_booking_link"}
        variables = {name for _, name, _, _ in Formatter().parse(value) if name}
        unknown = variables - allowed
        if unknown:
            raise ValueError(f"Unknown repeat booking template variables: {', '.join(sorted(unknown))}")
        if "repeat_booking_link" not in variables:
            raise ValueError("REPEAT_BOOKING_TELEGRAM_TEMPLATE must include {repeat_booking_link}")
        return value

    @field_validator("waitlist_offer_sms_template")
    @classmethod
    def validate_waitlist_offer_sms_template(cls, value: str) -> str:
        allowed = {
            "master_name",
            "appointment_date",
            "appointment_time",
            "hold_minutes",
            "booking_link",
        }
        variables = {name for _, name, _, _ in Formatter().parse(value) if name}
        unknown = variables - allowed
        if unknown:
            raise ValueError(f"Unknown waitlist SMS template variables: {', '.join(sorted(unknown))}")
        if "booking_link" not in variables:
            raise ValueError("WAITLIST_OFFER_SMS_TEMPLATE must include {booking_link}")
        return value

    @model_validator(mode="after")
    def validate_production_safety(self) -> "Settings":
        if self.app_env != "production":
            return self

        if self.debug:
            raise ValueError("DEBUG must be false when APP_ENV=production")

        normalized_secret = self.secret_key.strip()
        if len(normalized_secret) < 32 or normalized_secret in {
            "change-me",
            "change-me-to-a-long-random-string",
            "change-me-use-a-long-random-secret",
        }:
            raise ValueError("SECRET_KEY must be a non-default secret of at least 32 characters in production")

        local_origins = [
            origin
            for origin in self.cors_origins
            if "localhost" in origin or "127.0.0.1" in origin
        ]
        if local_origins:
            raise ValueError("CORS_ORIGINS must not contain localhost origins in production")

        if not self.cors_origins:
            raise ValueError("CORS_ORIGINS must contain explicit HTTPS origins in production")
        for origin in self.cors_origins:
            try:
                parsed = urlsplit(origin)
                valid_port = parsed.port is None or 1 <= parsed.port <= 65535
                try:
                    address = ip_address(parsed.hostname or "")
                    local_address = address.is_loopback or address.is_unspecified
                except ValueError:
                    local_address = False
                valid = (parsed.scheme == "https" and bool(parsed.hostname)
                         and parsed.hostname.lower() not in {"localhost", "::1", "0.0.0.0"}
                         and not parsed.hostname.lower().endswith(".localhost")
                         and not parsed.username and not parsed.password
                         and not parsed.path and not parsed.query and not parsed.fragment
                         and "*" not in origin and valid_port and not local_address
                         and not any(ord(char) <= 32 for char in origin))
            except ValueError:
                valid = False
            if not valid:
                raise ValueError("CORS_ORIGINS must contain explicit HTTPS origins in production")

        if self.telegram_bot_token and not (self.telegram_webhook_secret or "").strip():
            raise ValueError("TELEGRAM_WEBHOOK_SECRET is required when the Telegram bot is enabled in production")

        return self

    @computed_field  # type: ignore[prop-decorator]
    @property
    def sqlalchemy_database_uri(self) -> str:
        if self.database_url:
            return self.database_url
        return (
            f"postgresql+asyncpg://{self.postgres_user}:{self.postgres_password}"
            f"@{self.postgres_host}:{self.postgres_port}/{self.postgres_db}"
        )

    @computed_field  # type: ignore[prop-decorator]
    @property
    def sqlalchemy_sync_database_uri(self) -> str:
        uri = self.sqlalchemy_database_uri
        if uri.startswith("postgresql+asyncpg://"):
            return uri.replace("postgresql+asyncpg://", "postgresql+psycopg2://", 1)
        if uri.startswith("postgresql://"):
            return uri.replace("postgresql://", "postgresql+psycopg2://", 1)
        return uri


@lru_cache
def get_settings() -> Settings:
    return Settings()


settings = get_settings()
