"""Application settings loaded from environment variables and ``.env``."""

from decimal import Decimal
import re
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from pydantic import AliasChoices, Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


DEVELOPMENT_JWT_SECRET = "development-only-change-this-secret"  # noqa: S105 - rejected in production  # nosec B105


def reveal(value: SecretStr | str | None) -> str | None:
    """Return the plain value of a secret setting (tests may patch plain strings)."""
    if isinstance(value, SecretStr):
        return value.get_secret_value() or None
    return value or None


class Settings(BaseSettings):
    """Application settings loaded from environment variables and ``.env``, validated at startup."""

    database_url: str = ""

    @field_validator("database_url", mode="before")
    @classmethod
    def require_database_url(cls, value: object) -> str:
        if not isinstance(value, str) or not value.strip():
            raise ValueError("Set DATABASE_URL in DineBookBackend/.env to your PostgreSQL connection URL.")
        return value

    frontend_url: str
    frontend_public_url: str | None = None

    smtp_host: str | None = None
    smtp_port: int | None = None
    smtp_username: str | None = None
    smtp_password: SecretStr | None = None
    smtp_from_email: str | None = None
    smtp_use_tls: bool = True
    max_image_upload_size_mb: int = 5

    # Keep the legacy development key for local session compatibility, but never
    # permit it in a production deployment (validated below).
    jwt_secret_key: SecretStr = SecretStr(DEVELOPMENT_JWT_SECRET)
    app_env: str = "development"
    jwt_issuer: str = "dinebook-api"
    jwt_audience: str = "dinebook-web"
    jwt_expire_minutes: int = 60 * 24 * 7
    auth_cookie_secure: bool = False
    max_request_body_bytes: int = Field(default=20 * 1024 * 1024, ge=1024)
    max_json_body_bytes: int = Field(default=1024 * 1024, ge=1024)
    rate_limit_enabled: bool = True
    google_client_id: str | None = None
    google_client_secret: SecretStr | None = None
    google_redirect_uri: str | None = None
    # Media storage backend: DEBUG=true uses Cloudinary, false (default) uses AWS S3.
    debug: bool = False
    cloudinary_cloud_name: str | None = None
    cloudinary_api_key: str | None = None
    cloudinary_api_secret: SecretStr | None = None
    aws_access_key_id: str | None = None
    aws_secret_access_key: SecretStr | None = None
    aws_region: str | None = None
    aws_s3_bucket_name: str | None = None
    # Public media (``public/`` prefix) is served from this CloudFront domain; the bucket stays private.
    aws_cloudfront_domain: str | None = None
    aws_private_url_expiry_seconds: int = Field(default=300, ge=60, le=3600)
    razorpay_key_id: str | None = None
    razorpay_key_secret: SecretStr | None = None
    razorpay_webhook_secret: SecretStr | None = None
    razorpay_webhook_previous_secret: SecretStr | None = None
    # Database connection pool (per worker process).
    db_pool_size: int = Field(default=5, ge=1, le=50)
    db_max_overflow: int = Field(default=10, ge=0, le=100)
    db_pool_recycle_seconds: int = Field(default=1800, ge=60)
    db_pool_timeout_seconds: int = Field(default=30, ge=1, le=120)

    # Reservations. All restaurants currently operate in one timezone.
    restaurant_timezone: str = "Asia/Kolkata"
    reservation_hold_minutes: int = Field(default=10, ge=2, le=60)
    # How often each worker expires unpaid Razorpay holds; 0 disables the loop.
    reservation_expiry_interval_seconds: int = Field(default=60, ge=0, le=3600)
    # Cleaning/turnover gap kept free after every booking of a table. 0 keeps
    # back-to-back bookings (one ending 20:30, the next starting 20:30) allowed.
    reservation_turnover_buffer_minutes: int = Field(default=0, ge=0, le=120)
    # Smart seating allocation (Flexi Seating / Table Queue). How often each worker
    # processes released capacity (queue promotions) and expires stale queue
    # entries; 0 disables the loop (capacity is still processed inline after
    # cancellations through a background task).
    table_queue_interval_seconds: int = Field(default=30, ge=0, le=3600)
    table_queue_event_batch: int = Field(default=20, ge=1, le=500)
    # Most queue entries evaluated per capacity event (bounds each promotion run).
    table_queue_scan_limit: int = Field(default=50, ge=1, le=500)
    # Nearby alternative start times suggested when a slot is fully booked.
    fully_booked_suggestion_limit: int = Field(default=4, ge=0, le=12)
    # Table-combination policy used by automatic seating recommendations
    # (app/services/seating_layout.py). Manual selection is not restricted.
    table_combination_max_tables: int = Field(default=3, ge=1, le=6)
    table_combination_allow_diagonal: bool = False
    table_combination_same_zone_only: bool = True
    # Comma-separated table shapes that can be pushed together (round tables usually cannot).
    table_combination_joinable_shapes: str = "square,rectangle"
    table_recommendation_limit: int = Field(default=5, ge=1, le=20)

    # Background processing (Celery + Redis). Disabled by default: with
    # CELERY_ENABLED=false every job runs exactly as before (in-process).
    celery_enabled: bool = False
    # Run the periodic jobs from Celery Beat and stop the in-process asyncio
    # loops in the API workers. Only set this when one Beat process is running.
    celery_beat_enabled: bool = False
    # REDIS_URL is used for short-lived coordination keys (single-run locks,
    # reminder claims); the broker and result backend have their own databases.
    redis_url: str = "redis://localhost:6379/0"
    celery_broker_url: str = "redis://localhost:6379/1"
    # Empty = no result backend (results are not needed: every task records its
    # outcome in PostgreSQL or the logs).
    celery_result_backend: str = ""
    celery_result_expires_seconds: int = Field(default=3600, ge=60, le=7 * 86400)
    celery_broker_connect_timeout_seconds: float = Field(default=2.0, ge=0.5, le=30)
    celery_task_soft_time_limit_seconds: int = Field(default=60, ge=5, le=3600)
    celery_task_time_limit_seconds: int = Field(default=90, ge=10, le=3600)
    celery_email_max_retries: int = Field(default=5, ge=0, le=20)
    # Minutes before a confirmed reservation that the reminder goes out; 0 disables reminders.
    reservation_reminder_lead_minutes: int = Field(default=120, ge=0, le=48 * 60)
    # Read-only Razorpay check of expired holds (logs captured-but-unapplied payments).
    payment_reconciliation_enabled: bool = False

    order_tax_percent: Decimal = Field(default=Decimal("18.00"), ge=0, le=100)

    ai_support_enabled: bool = Field(
        default=True, validation_alias=AliasChoices("AI_SUPPORT_ENABLED", "AI_CHAT_ENABLED")
    )
    ollama_base_url: str = "http://127.0.0.1:11434"
    ollama_model: str = "qwen3:1.7b"
    ollama_timeout_seconds: float = Field(
        default=90, ge=1, le=180, validation_alias=AliasChoices("OLLAMA_TIMEOUT_SECONDS", "OLLAMA_TIMEOUT")
    )
    ollama_num_ctx: int = Field(default=4096, ge=2048, le=8192)
    ollama_num_predict: int = Field(default=256, ge=64, le=512)
    ollama_keep_alive: str = "5m"
    ollama_api_key: SecretStr | None = None
    ollama_ca_bundle: str | None = None
    ai_support_max_history_messages: int = Field(default=6, ge=0, le=12)
    ai_support_turn_timeout_seconds: int = Field(default=120, ge=10, le=240)
    ai_support_retention_days: int = Field(default=30, ge=1, le=365)
    ai_support_contact_url: str = ""

    @field_validator("ollama_base_url")
    @classmethod
    def validate_ollama_url(cls, value: str) -> str:
        url = urlsplit(value)
        if (
            url.scheme not in {"http", "https"}
            or not url.hostname
            or url.username
            or url.password
            or url.query
            or url.fragment
            or url.path not in {"", "/"}
        ):
            raise ValueError("OLLAMA_BASE_URL must be an HTTP(S) origin without credentials or a path.")
        return value.rstrip("/")

    @field_validator("ai_support_contact_url")
    @classmethod
    def validate_support_url(cls, value: str) -> str:
        if value and (
            urlsplit(value).scheme != "https"
            or not urlsplit(value).hostname
            or urlsplit(value).username
            or urlsplit(value).password
        ):
            raise ValueError("AI_SUPPORT_CONTACT_URL must be a verified HTTPS support URL.")
        return value

    @field_validator("google_redirect_uri")
    @classmethod
    def validate_google_redirect_uri(cls, value: str | None) -> str | None:
        if value is None or not value.strip():
            return None
        url = urlsplit(value)
        if (
            url.scheme not in {"http", "https"}
            or not url.hostname
            or url.username
            or url.password
            or url.query
            or url.fragment
            or url.path != "/api/auth/customer/google/callback"
        ):
            raise ValueError("GOOGLE_REDIRECT_URI must be the public backend /api/auth/customer/google/callback URL.")
        return value

    @field_validator("redis_url", "celery_broker_url", "celery_result_backend")
    @classmethod
    def validate_redis_urls(cls, value: str) -> str:
        if value and urlsplit(value).scheme not in {"redis", "rediss"}:
            raise ValueError(
                "REDIS_URL, CELERY_BROKER_URL and CELERY_RESULT_BACKEND must be redis:// or rediss:// URLs."
            )
        return value

    @field_validator("aws_cloudfront_domain")
    @classmethod
    def validate_cloudfront_domain(cls, value: str | None) -> str | None:
        if not value or not value.strip():
            return None
        host = value.strip().removeprefix("https://").rstrip("/")
        if not re.fullmatch(r"[A-Za-z0-9.-]+", host):
            raise ValueError("AWS_CLOUDFRONT_DOMAIN must be a bare host name, e.g. d111111abcdef8.cloudfront.net.")
        return host.lower()

    @field_validator("restaurant_timezone")
    @classmethod
    def validate_timezone(cls, value: str) -> str:
        ZoneInfo(value)  # raises for unknown zones
        return value

    @property
    def is_production(self) -> bool:
        """Return whether the app runs in production."""
        return self.app_env.lower() in {"production", "prod"}

    @property
    def restaurant_tz(self) -> ZoneInfo:
        """Return the restaurant time zone as a ``ZoneInfo``."""
        return ZoneInfo(self.restaurant_timezone)

    @property
    def trusted_origins(self) -> set[str]:
        """Frontend origins allowed to send credentialed, state-changing requests."""
        origins = {self.frontend_url.rstrip("/")}
        if self.frontend_public_url:
            origins.add(self.frontend_public_url.rstrip("/"))
        return origins

    @model_validator(mode="after")
    def enforce_production_safety(self) -> "Settings":
        if self.celery_beat_enabled and not self.celery_enabled:
            raise ValueError("CELERY_BEAT_ENABLED requires CELERY_ENABLED=true.")
        if self.celery_task_time_limit_seconds <= self.celery_task_soft_time_limit_seconds:
            raise ValueError("CELERY_TASK_TIME_LIMIT_SECONDS must be greater than the soft limit.")
        if not self.is_production:
            return self
        if self.celery_enabled:
            for url in (self.redis_url, self.celery_broker_url, self.celery_result_backend):
                parts = urlsplit(url) if url else None
                if parts and parts.scheme == "redis" and parts.hostname not in {"127.0.0.1", "localhost", "::1"}:
                    raise ValueError("Remote production Redis requires TLS (rediss://).")
        inference_url = urlsplit(self.ollama_base_url)
        if inference_url.scheme != "https" and inference_url.hostname not in {"127.0.0.1", "localhost", "::1"}:
            raise ValueError("Remote production inference requires HTTPS.")
        jwt_secret = self.jwt_secret_key.get_secret_value()
        if jwt_secret == DEVELOPMENT_JWT_SECRET or len(jwt_secret) < 32:
            raise ValueError("Production requires JWT_SECRET_KEY with at least 32 characters.")
        if not self.auth_cookie_secure:
            raise ValueError("Production requires AUTH_COOKIE_SECURE=true.")
        if not self.debug and self.aws_s3_bucket_name and not self.aws_cloudfront_domain:
            # Without it public media URLs would point at the private bucket and be stored broken.
            raise ValueError("Production requires AWS_CLOUDFRONT_DOMAIN when media is stored in S3.")
        return self

    model_config = SettingsConfigDict(
        # Resolve from the backend source directory so config works whether
        # the app is launched from Backend/src or the repository root.
        env_file=Path(__file__).resolve().parents[2] / ".env",
        extra="ignore",
    )


settings = Settings()  # type: ignore[call-arg]  # values come from the environment
