"""Process configuration. Everything is env-driven; no secrets in code.

Defaults are chosen so `ENV=dev` runs offline with no credentials. `ENV=prod` refuses to
boot with development secrets (see `Settings.validate`), so a misconfigured deploy fails
loudly instead of quietly exposing weak auth.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # identity / runtime -----------------------------------------------------
    env: str = "dev"
    log_level: str = "info"
    service_name: str = "vela-api"
    public_base_url: str = "http://localhost:8000"
    app_base_url: str = "http://localhost:8000"

    # database ---------------------------------------------------------------
    database_url: str = "postgresql://vela:vela@localhost:5433/vela"
    db_pool_min: int = 1
    db_pool_max: int = 10
    db_command_timeout: int = 30

    # auth -------------------------------------------------------------------
    jwt_secret: str = "dev-only-change-me"
    jwt_ttl_hours: int = 168
    otp_pepper: str = "dev-only-pepper"
    otp_ttl_minutes: int = 10
    otp_max_attempts: int = 5
    dev_otp_code: str = "000000"
    session_cookie_name: str = "vela_session"
    cookie_secure: bool | None = None
    admin_emails: str = "admin@vela.local"
    trusted_proxy_headers: bool = False

    # http -------------------------------------------------------------------
    allowed_hosts: str = "*"
    cors_origins: str = ""
    max_request_bytes: int = 6 * 1024 * 1024
    max_resume_bytes: int = 5 * 1024 * 1024

    # rate limiting ----------------------------------------------------------
    rate_limit_enabled: bool = True
    rate_limit_per_minute: int = 180
    rate_limit_auth_per_hour: int = 30
    rate_limit_mcp_per_minute: int = 90

    # email ------------------------------------------------------------------
    email_backend: str = "log"  # log | postmark | smtp | ses
    postmark_token: str = ""
    email_from: str = "matches@vela.local"
    email_reply_to: str = ""
    smtp_host: str = "localhost"
    smtp_port: int = 1025
    smtp_user: str = ""
    smtp_password: str = ""
    smtp_starttls: bool = False
    ses_region: str = "us-east-1"

    # storage ----------------------------------------------------------------
    storage_backend: str = "local"  # local | s3
    storage_dir: str = ".data/storage"
    storage_url_ttl_seconds: int = 900
    s3_bucket: str = ""
    s3_region: str = "us-east-1"
    s3_endpoint_url: str = ""
    s3_access_key_id: str = ""
    s3_secret_access_key: str = ""
    s3_use_ssl: bool = True

    # models -----------------------------------------------------------------
    llm_provider: str = "none"  # none | openai | anthropic
    llm_model: str = ""
    llm_fallback_model: str = ""
    openai_api_key: str = ""
    anthropic_api_key: str = ""

    embedding_provider: str = "hash"  # hash | openai
    embedding_model: str = "text-embedding-3-small"
    embedding_dim: int = 1536

    # matching ---------------------------------------------------------------
    digest_top_k: int = 4
    retrieval_limit: int = 50
    min_match_score: float = 0.55
    job_freshness_days: int = 7

    # billing ----------------------------------------------------------------
    billing_provider: str = "fake"  # fake | manual | stripe
    stripe_secret_key: str = ""
    stripe_webhook_secret: str = ""
    billing_currency: str = "USD"

    # oauth / mcp ------------------------------------------------------------
    oauth_enabled: bool = True
    oauth_access_ttl_minutes: int = 60
    oauth_refresh_ttl_days: int = 30

    # privacy / retention ----------------------------------------------------
    deletion_grace_days: int = 7
    retention_days_events: int = 395

    # workers ----------------------------------------------------------------
    worker_poll_seconds: float = 3.0
    worker_concurrency: int = 4
    worker_id: str = ""
    webhook_timeout_seconds: int = 10
    webhook_allow_private: bool = False
    metrics_token: str = ""

    # safety -----------------------------------------------------------------
    strict_production: bool = True

    @property
    def is_dev(self) -> bool:
        return self.env in {"dev", "test", "local"}

    @property
    def is_prod(self) -> bool:
        return self.env in {"prod", "production"}

    @property
    def cookie_is_secure(self) -> bool:
        if self.cookie_secure is not None:
            return self.cookie_secure
        return self.public_base_url.startswith("https://")

    @property
    def admin_email_set(self) -> set[str]:
        return {e.strip().lower() for e in self.admin_emails.split(",") if e.strip()}

    @property
    def cors_origin_list(self) -> list[str]:
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]

    @property
    def allowed_host_list(self) -> list[str]:
        return [h.strip() for h in self.allowed_hosts.split(",") if h.strip()] or ["*"]

    @property
    def storage_path(self) -> Path:
        return Path(self.storage_dir).expanduser().resolve()

    def validate(self) -> None:
        """Fail closed on unsafe production configuration.

        A demo laptop is allowed to run with printed OTPs and local files. A production
        process is not: a forgotten secret is how test credentials reach real users.
        """
        problems: list[str] = []
        if self.env == "test":
            return
        if self.is_prod and self.strict_production:
            if self.jwt_secret in {"dev-only-change-me", "dev-secret", ""}:
                problems.append("JWT_SECRET must be set to a strong random value")
            if len(self.jwt_secret) < 32:
                problems.append("JWT_SECRET must be at least 32 characters")
            if self.otp_pepper in {"dev-only-pepper", ""}:
                problems.append("OTP_PEPPER must be set to a strong random value")
            if not self.public_base_url.startswith("https://"):
                problems.append("PUBLIC_BASE_URL must be https:// in production")
            if not self.app_base_url.startswith("https://"):
                problems.append("APP_BASE_URL must be https:// in production")
            if self.email_backend == "log":
                problems.append("EMAIL_BACKEND must not be 'log' in production")
            if self.email_backend == "postmark" and not self.postmark_token:
                problems.append("POSTMARK_TOKEN is required when EMAIL_BACKEND=postmark")
            if self.billing_provider == "fake":
                problems.append("BILLING_PROVIDER must not be 'fake' in production")
            if self.billing_provider == "stripe" and not self.stripe_secret_key:
                problems.append("STRIPE_SECRET_KEY is required when BILLING_PROVIDER=stripe")
            if self.billing_provider == "stripe" and not self.stripe_webhook_secret:
                problems.append(
                    "STRIPE_WEBHOOK_SECRET is required when BILLING_PROVIDER=stripe"
                )
            if self.llm_provider == "openai" and not self.openai_api_key:
                problems.append("OPENAI_API_KEY is required when LLM_PROVIDER=openai")
            if self.llm_provider == "anthropic" and not self.anthropic_api_key:
                problems.append("ANTHROPIC_API_KEY is required when LLM_PROVIDER=anthropic")
            if self.embedding_provider == "openai" and not self.openai_api_key:
                problems.append("OPENAI_API_KEY is required when EMBEDDING_PROVIDER=openai")
            if self.allowed_host_list == ["*"]:
                problems.append("ALLOWED_HOSTS must list the production hostnames")
            if "*" in self.cors_origin_list:
                problems.append("CORS_ORIGINS must not use '*' in production")
            if not self.admin_email_set:
                problems.append("ADMIN_EMAILS must contain at least one operator address")
            if not self.metrics_token:
                problems.append("METRICS_TOKEN is required in production")
        if self.storage_backend == "s3" and not self.s3_bucket:
            problems.append("S3_BUCKET is required when STORAGE_BACKEND=s3")
        if self.storage_backend not in {"local", "s3"}:
            problems.append(f"unknown STORAGE_BACKEND {self.storage_backend!r}")
        if self.email_backend not in {"log", "postmark", "smtp", "ses"}:
            problems.append(f"unknown EMAIL_BACKEND {self.email_backend!r}")
        if self.billing_provider not in {"fake", "manual", "stripe"}:
            problems.append(f"unknown BILLING_PROVIDER {self.billing_provider!r}")
        if self.llm_provider not in {"none", "openai", "anthropic"}:
            problems.append(f"unknown LLM_PROVIDER {self.llm_provider!r}")
        if self.embedding_provider not in {"hash", "openai"}:
            problems.append(f"unknown EMBEDDING_PROVIDER {self.embedding_provider!r}")
        if problems:
            raise RuntimeError("invalid configuration:\n  - " + "\n  - ".join(problems))

    def public_url(self, path: str) -> str:
        return f"{self.public_base_url.rstrip('/')}/{path.lstrip('/')}"

    def app_url(self, path: str) -> str:
        return f"{self.app_base_url.rstrip('/')}/{path.lstrip('/')}"


@lru_cache
def get_settings() -> Settings:
    return Settings()


settings = get_settings()
