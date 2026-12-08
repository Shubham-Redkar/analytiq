"""AnalytIQ Backend - Centralized application configuration.

All settings are loaded from environment variables or the .env file.
Pydantic Settings validates values at startup; a misconfigured environment
raises an error before the server accepts requests.
"""

import json
import logging
from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Application-wide configuration loaded from environment variables."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # ------------------------------------------------------------------
    # Application
    # ------------------------------------------------------------------
    app_name: str = Field(default="AnalytIQ API", description="Human-readable service name.")
    environment: str = Field(default="development", description="Runtime environment.")
    debug: bool = Field(default=False, description="Enable debug mode.")

    # ------------------------------------------------------------------
    # Server
    # ------------------------------------------------------------------
    api_host: str = Field(default="0.0.0.0", description="Bind host for the API server.")
    api_port: int = Field(default=8000, description="Bind port for the API server.")

    # ------------------------------------------------------------------
    # Database
    # ------------------------------------------------------------------
    postgres_host: str = Field(default="127.0.0.1", description="PostgreSQL hostname.")
    postgres_port: int = Field(default=5433, description="PostgreSQL port.")
    postgres_db: str = Field(default="analytiq_db", description="PostgreSQL database name.")
    postgres_user: str = Field(default="analytiq", description="PostgreSQL username.")
    postgres_password: str = Field(
        default="",
        repr=False,
        description="PostgreSQL password.",
    )

    @property
    def database_url(self) -> str:
        """Async SQLAlchemy database URL assembled from individual fields."""
        return (
            f"postgresql+asyncpg://{self.postgres_user}:{self.postgres_password}"
            f"@{self.postgres_host}:{self.postgres_port}/{self.postgres_db}"
        )

    # ------------------------------------------------------------------
    # Dataset Storage & Limits (M2)
    # ------------------------------------------------------------------
    storage_dir: str = Field(
        default="",
        description="Root storage directory path. If empty, defaults to repository root / storage.",
    )
    max_upload_size_bytes: int = Field(
        default=25 * 1024 * 1024,  # 25 MiB
        description="Maximum upload size in bytes (25 MiB).",
    )
    max_parsed_rows: int = Field(
        default=250_000,
        description="Maximum allowed row count for ingested datasets.",
    )
    max_parsed_columns: int = Field(
        default=200,
        description="Maximum allowed column count for ingested datasets.",
    )
    duckdb_memory_limit: str = Field(
        default="512MB",
        description="Maximum DuckDB memory limit per connection/query.",
    )

    @property
    def storage_path(self) -> Path:
        """Resolve absolute Path to dataset storage root."""
        if self.storage_dir.strip():
            return Path(self.storage_dir).resolve()
        # Default to <repo_root>/storage
        return (Path(__file__).resolve().parents[3] / "storage").resolve()

    # ------------------------------------------------------------------
    # CORS, Trusted Hosts & Security Headers
    # ------------------------------------------------------------------
    cors_origins: list[str] = Field(
        default=["http://localhost:3000", "http://127.0.0.1:3000"],
        description="Allowed CORS origins (comma-separated string or JSON list).",
    )
    trusted_hosts: list[str] = Field(
        default=["localhost", "127.0.0.1", "testserver"],
        description="Allowed Host header values for TrustedHostMiddleware.",
    )
    enable_api_docs: bool = Field(
        default=False,
        description="Explicitly expose OpenAPI /docs in production environments.",
    )
    rate_limit_enabled: bool = Field(
        default=True,
        description="Enable in-process sliding-window rate limiting on sensitive endpoints.",
    )

    # ------------------------------------------------------------------
    # Authentication & Session
    # ------------------------------------------------------------------
    session_cookie_name: str = Field(
        default="analytiq_session",
        description="Name of the HTTP-only session cookie.",
    )
    session_expire_days: int = Field(
        default=7,
        description="Session validity lifetime in days.",
    )
    cookie_secure: bool = Field(
        default=False,
        description="Enable Secure flag on cookies (HTTPS required).",
    )
    cookie_samesite: str = Field(
        default="lax",
        description="SameSite policy for session cookies (lax, strict, none).",
    )
    max_login_attempts: int = Field(
        default=5,
        description="Maximum consecutive failed login attempts before lockout.",
    )
    lockout_duration_minutes: int = Field(
        default=15,
        description="Duration of account lockout in minutes.",
    )

    # ------------------------------------------------------------------
    # Google OAuth 2.0 / OIDC (M8.1.1)
    # ------------------------------------------------------------------
    google_oauth_enabled: bool = Field(
        default=False,
        description="Explicitly enable Google OAuth 2.0 / OIDC authentication.",
    )
    google_oauth_client_id: str = Field(
        default="",
        description="Google Cloud OAuth 2.0 Client ID.",
    )
    google_oauth_client_secret: str = Field(
        default="",
        repr=False,
        description="Google Cloud OAuth 2.0 Client Secret.",
    )
    google_oauth_redirect_uri: str = Field(
        default="",
        description="Exact authorized Google OAuth callback URL.",
    )
    google_oauth_transaction_ttl_seconds: int = Field(
        default=600,
        ge=60,
        le=1800,
        description="Lifetime in seconds for single-use OAuth authorization transactions.",
    )
    frontend_base_url: str = Field(
        default="http://localhost:3000",
        description="Browser-facing frontend base URL for post-OAuth redirects.",
    )

    # ------------------------------------------------------------------
    # LLM Provider Configuration (M3)
    # ------------------------------------------------------------------
    llm_provider: str = Field(
        default="ollama",
        description="Active LLM provider: 'ollama', 'gemini', 'groq', or 'mock' (test/dev only).",
    )
    llm_model: str = Field(
        default="qwen2.5:7b",
        description="Model identifier for the active LLM provider.",
    )
    ollama_base_url: str = Field(
        default="http://127.0.0.1:11434",
        description="Server-controlled base URL for local Ollama runtime.",
    )
    gemini_api_key: SecretStr = Field(
        default=SecretStr(""),
        description="Server-side Google Gemini API key (required when LLM_PROVIDER=gemini).",
    )
    groq_api_key: SecretStr = Field(
        default=SecretStr(""),
        description="Server-side Groq Cloud API key (required when LLM_PROVIDER=groq).",
    )
    llm_failover_enabled: bool = Field(
        default=False,
        description="Enable automatic cloud provider failover (e.g. Gemini -> Groq).",
    )
    llm_fallback_provider: str = Field(
        default="",
        description="Optional automatic fallback cloud provider ('groq' or 'mock' in tests).",
    )
    llm_fallback_model: str = Field(
        default="",
        description="Model identifier for the configured fallback LLM provider.",
    )
    llm_circuit_failure_threshold: int = Field(
        default=3,
        ge=1,
        le=20,
        description="Consecutive eligible failures before opening a provider circuit breaker.",
    )
    llm_circuit_initial_cooldown_seconds: float = Field(
        default=30.0,
        ge=1.0,
        le=3600.0,
        description="Initial transient cooldown in seconds when a circuit opens.",
    )
    llm_circuit_max_cooldown_seconds: float = Field(
        default=300.0,
        ge=5.0,
        le=86400.0,
        description="Maximum exponential transient cooldown in seconds.",
    )
    llm_circuit_unknown_rate_limit_cooldown_seconds: float = Field(
        default=60.0,
        ge=1.0,
        le=3600.0,
        description="Conservative cooldown in seconds for rate limits without reset metadata.",
    )
    llm_temperature: float = Field(
        default=0.0,
        ge=0.0,
        le=2.0,
        description="Sampling temperature for LLM generation.",
    )
    llm_connect_timeout_seconds: float = Field(
        default=5.0,
        ge=1.0,
        le=60.0,
        description="Connection timeout in seconds for provider HTTP requests.",
    )
    llm_request_timeout_seconds: float = Field(
        default=120.0,
        ge=5.0,
        le=600.0,
        description="Read / request timeout in seconds for provider HTTP requests.",
    )
    llm_max_output_tokens: int = Field(
        default=2048,
        ge=128,
        le=8192,
        description="Maximum generation output tokens.",
    )
    llm_max_provider_retries: int = Field(
        default=1,
        ge=0,
        le=5,
        description="Maximum retries on transient network/provider errors.",
    )

    # ------------------------------------------------------------------
    # Persistent Per-User Analytical Query Quotas (M8.3.3)
    # ------------------------------------------------------------------
    analysis_user_quota_enabled: bool = Field(
        default=True,
        description="Enable persistent rolling-window per-user analytical query quota.",
    )
    analysis_user_quota_limit: int = Field(
        default=10,
        ge=1,
        le=1000,
        description="Maximum chargeable analytical questions per rolling window.",
    )
    analysis_user_quota_window_seconds: int = Field(
        default=21600,
        ge=60,
        le=2592000,
        description="Rolling quota window duration in seconds (default 6 hours = 21600s).",
    )
    analysis_user_quota_reservation_ttl_seconds: int = Field(
        default=180,
        ge=30,
        le=3600,
        description="Lifetime of an undispatched quota reservation before expiration.",
    )
    analysis_user_quota_retention_seconds: int = Field(
        default=604800,
        ge=86400,
        le=7776000,
        description="Retention horizon for terminal quota ledger records (default 7 days).",
    )

    # ------------------------------------------------------------------
    # Persistent Global Provider Budgets (M8.3.4)
    # ------------------------------------------------------------------
    llm_global_budget_enabled: bool = Field(
        default=True,
        description="Enable persistent PostgreSQL global provider request/token budgets.",
    )
    llm_budget_reservation_ttl_seconds: int = Field(
        default=30,
        ge=5,
        le=300,
        description="Short-lived lifetime of an undispatched global provider budget reservation.",
    )
    llm_budget_retention_seconds: int = Field(
        default=604800,
        ge=86400,
        le=7776000,
        description="Retention horizon for terminal global provider usage ledger records.",
    )
    llm_budget_safety_margin_ratio: float = Field(
        default=1.15,
        ge=1.0,
        le=2.0,
        description="Conservative safety multiplier applied to pre-dispatch input token estimates.",
    )
    groq_budget_scope_key: str = Field(
        default="groq:default_org",
        description="Non-secret shared quota pool key for Groq organization ceilings.",
    )
    groq_budget_account_rpm: int = Field(default=30, ge=1)
    groq_budget_account_rpd: int = Field(default=1000, ge=1)
    groq_budget_account_tpm: int = Field(default=8000, ge=1)
    groq_budget_account_tpd: int = Field(default=200000, ge=1)
    groq_budget_rpm: int | None = Field(default=24, ge=1)
    groq_budget_rpd: int | None = Field(default=800, ge=1)
    groq_budget_tpm: int | None = Field(default=6400, ge=1)
    groq_budget_tpd: int | None = Field(default=160000, ge=1)

    gemini_budget_scope_key: str = Field(
        default="gemini:default_project",
        description="Non-secret shared quota pool key for Gemini Google Cloud project ceilings.",
    )
    gemini_budget_account_rpm: int | None = Field(default=None, ge=1)
    gemini_budget_account_rpd: int | None = Field(default=None, ge=1)
    gemini_budget_account_tpm: int | None = Field(default=None, ge=1)
    gemini_budget_account_tpd: int | None = Field(default=None, ge=1)
    gemini_budget_rpm: int | None = Field(default=None, ge=1)
    gemini_budget_rpd: int | None = Field(default=None, ge=1)
    gemini_budget_tpm: int | None = Field(default=None, ge=1)
    gemini_budget_tpd: int | None = Field(default=None, ge=1)
    gemini_budget_accounting_mode: Literal["total", "input"] = Field(
        default="total",
        description="Verified Gemini TPM/TPD accounting metric ('total' or 'input').",
    )

    @field_validator(
        "groq_budget_rpm",
        "groq_budget_rpd",
        "groq_budget_tpm",
        "groq_budget_tpd",
        "gemini_budget_account_rpm",
        "gemini_budget_account_rpd",
        "gemini_budget_account_tpm",
        "gemini_budget_account_tpd",
        "gemini_budget_rpm",
        "gemini_budget_rpd",
        "gemini_budget_tpm",
        "gemini_budget_tpd",
        mode="before",
    )
    @classmethod
    def _coerce_empty_budget_int_to_none(cls, v: object) -> object:
        if isinstance(v, str) and not v.strip():
            return None
        return v

    # ------------------------------------------------------------------
    # Analytical Engine & Query Security (M3/M4)
    # ------------------------------------------------------------------
    analysis_max_question_length: int = Field(
        default=2000,
        ge=10,
        le=10000,
        description="Maximum allowed characters in user analytical question.",
    )
    analysis_max_correction_attempts: int = Field(
        default=1,
        ge=0,
        le=3,
        description="Maximum bounded correction attempts for syntax/schema errors.",
    )
    analysis_max_concurrent_requests: int = Field(
        default=1,
        ge=1,
        le=16,
        description="Maximum concurrent analytical queries executed per application worker.",
    )
    analysis_max_pending_requests: int = Field(
        default=2,
        ge=0,
        le=32,
        description="Maximum queued pending analytical requests before rejecting with 429.",
    )
    analysis_max_llm_calls_per_workflow: int = Field(
        default=4,
        ge=1,
        le=10,
        description="Maximum logical LLM calls per analytical workflow execution.",
    )
    analysis_max_graph_transitions: int = Field(
        default=20,
        ge=5,
        le=50,
        description="Maximum state transitions in multi-agent LangGraph workflow.",
    )
    analysis_query_timeout_seconds: float = Field(
        default=15.0,
        ge=1.0,
        le=120.0,
        description="Maximum execution deadline for analytical DuckDB queries.",
    )
    analysis_max_result_rows: int = Field(
        default=1000,
        ge=1,
        le=10000,
        description="Maximum row limit returned to client in analytical result sets.",
    )
    analysis_max_result_bytes: int = Field(
        default=2 * 1024 * 1024,  # 2 MiB
        ge=1024,
        le=50 * 1024 * 1024,
        description="Maximum serialization payload size for analytical results.",
    )
    analysis_duckdb_memory_limit: str = Field(
        default="512MB",
        description="DuckDB in-memory analytical query ceiling.",
    )
    analysis_duckdb_threads: int = Field(
        default=2,
        ge=1,
        le=8,
        description="Maximum CPU threads allocated to DuckDB analytical queries.",
    )

    @field_validator("llm_fallback_provider", mode="before")
    @classmethod
    def validate_llm_fallback_provider(cls, value: str) -> str:
        provider = str(value).strip().lower()
        if not provider:
            return ""
        if provider not in ("groq", "gemini", "mock"):
            raise ValueError(
                f"Unsupported fallback LLM provider '{value}'. "
                "Must be 'groq', 'gemini', or 'mock' (test only)."
            )
        return provider

    @field_validator("llm_provider", mode="before")
    @classmethod
    def validate_llm_provider(cls, value: str) -> str:
        provider = str(value).strip().lower()
        if provider not in ("ollama", "gemini", "groq", "mock"):
            raise ValueError(
                f"Unsupported LLM provider '{value}'. "
                "Must be 'ollama', 'gemini', 'groq', or 'mock'."
            )
        return provider

    @field_validator("cors_origins", "trusted_hosts", mode="before")
    @classmethod
    def parse_cors_origins(cls, value: object) -> list[str]:
        """Accept a JSON list string, a comma-separated string, or a list of origins/hosts."""
        if isinstance(value, str):
            stripped = value.strip()
            if not stripped:
                return []
            if stripped.startswith("["):
                return json.loads(stripped)
            return [origin.strip() for origin in stripped.split(",") if origin.strip()]
        if isinstance(value, list):
            return [str(v) for v in value]
        return []

    @model_validator(mode="after")
    def validate_production_security(self) -> "Settings":
        """Fail fast on insecure settings when running in production mode."""
        if self.environment == "production":
            if self.debug:
                raise ValueError("DEBUG must be False in production environment.")
            if not self.postgres_password.strip():
                raise ValueError("POSTGRES_PASSWORD must be configured in production.")
            if not self.cookie_secure:
                raise ValueError("COOKIE_SECURE must be True in production (HTTPS required).")
            if self.llm_provider == "mock":
                raise ValueError("LLM_PROVIDER cannot be 'mock' in production.")
            if not self.cors_origins or any(o.strip() == "*" for o in self.cors_origins):
                raise ValueError("CORS_ORIGINS must be explicit (no wildcard '*') in production.")
            if not self.trusted_hosts or any(h.strip() == "*" for h in self.trusted_hosts):
                raise ValueError("TRUSTED_HOSTS must be explicit (no wildcard '*') in production.")
        if self.llm_provider == "gemini":
            if not self.gemini_api_key.get_secret_value().strip():
                raise ValueError("GEMINI_API_KEY is required when LLM_PROVIDER is 'gemini'.")
            model_name = self.llm_model.strip()
            if not model_name or ":" in model_name:
                raise ValueError(
                    f"LLM_MODEL '{self.llm_model}' is not a valid Gemini model identifier."
                )
        if self.llm_provider == "groq":
            if not self.groq_api_key.get_secret_value().strip():
                raise ValueError("GROQ_API_KEY is required when LLM_PROVIDER is 'groq'.")
            model_name = self.llm_model.strip()
            if not model_name or ":" in model_name:
                raise ValueError(
                    f"LLM_MODEL '{self.llm_model}' is not a valid Groq model identifier."
                )
        if self.llm_circuit_max_cooldown_seconds < self.llm_circuit_initial_cooldown_seconds:
            raise ValueError(
                "LLM_CIRCUIT_MAX_COOLDOWN_SECONDS must be >= LLM_CIRCUIT_INITIAL_COOLDOWN_SECONDS."
            )
        if self.llm_failover_enabled:
            if self.llm_provider == "ollama":
                raise ValueError(
                    "Automatic cloud failover cannot be enabled when LLM_PROVIDER is 'ollama'."
                )
            fb_provider = self.llm_fallback_provider.strip().lower()
            if not fb_provider:
                raise ValueError(
                    "LLM_FALLBACK_PROVIDER is required when LLM_FAILOVER_ENABLED is True."
                )
            if fb_provider == self.llm_provider:
                raise ValueError(
                    "LLM_FALLBACK_PROVIDER must differ from LLM_PROVIDER (no cyclic routing)."
                )
            if self.environment == "production" and fb_provider == "mock":
                raise ValueError("LLM_FALLBACK_PROVIDER cannot be 'mock' in production.")
            fb_model = self.llm_fallback_model.strip()
            if not fb_model or (fb_provider in ("groq", "gemini") and ":" in fb_model):
                raise ValueError(
                    f"LLM_FALLBACK_MODEL '{self.llm_fallback_model}' is invalid "
                    f"for fallback provider '{fb_provider}'."
                )
            if fb_provider == "groq" and not self.groq_api_key.get_secret_value().strip():
                raise ValueError("GROQ_API_KEY is required when LLM_FALLBACK_PROVIDER is 'groq'.")
            if fb_provider == "gemini" and not self.gemini_api_key.get_secret_value().strip():
                raise ValueError(
                    "GEMINI_API_KEY is required when LLM_FALLBACK_PROVIDER is 'gemini'."
                )
        if self.environment == "production" and not self.analysis_user_quota_enabled:
            raise ValueError("ANALYSIS_USER_QUOTA_ENABLED cannot be disabled in production.")
        if (
            self.analysis_user_quota_enabled
            and self.analysis_user_quota_reservation_ttl_seconds < self.llm_request_timeout_seconds
        ):
            raise ValueError(
                "ANALYSIS_USER_QUOTA_RESERVATION_TTL_SECONDS must be >= "
                "LLM_REQUEST_TIMEOUT_SECONDS."
            )
        if not self.groq_budget_scope_key.strip() or not self.gemini_budget_scope_key.strip():
            raise ValueError("Provider budget scope keys must be non-empty strings.")
        for app_val, acc_val, dim_name in (
            (self.groq_budget_rpm, self.groq_budget_account_rpm, "GROQ_BUDGET_RPM"),
            (self.groq_budget_rpd, self.groq_budget_account_rpd, "GROQ_BUDGET_RPD"),
            (self.groq_budget_tpm, self.groq_budget_account_tpm, "GROQ_BUDGET_TPM"),
            (self.groq_budget_tpd, self.groq_budget_account_tpd, "GROQ_BUDGET_TPD"),
            (self.gemini_budget_rpm, self.gemini_budget_account_rpm, "GEMINI_BUDGET_RPM"),
            (self.gemini_budget_rpd, self.gemini_budget_account_rpd, "GEMINI_BUDGET_RPD"),
            (self.gemini_budget_tpm, self.gemini_budget_account_tpm, "GEMINI_BUDGET_TPM"),
            (self.gemini_budget_tpd, self.gemini_budget_account_tpd, "GEMINI_BUDGET_TPD"),
        ):
            if app_val is not None and acc_val is not None and app_val > acc_val:
                raise ValueError(
                    f"{dim_name} ({app_val}) cannot exceed verified account ceiling ({acc_val})."
                )
        if self.environment == "production":
            if not self.llm_global_budget_enabled:
                raise ValueError("LLM_GLOBAL_BUDGET_ENABLED cannot be disabled in production.")
            active_providers = {self.llm_provider}
            if self.llm_failover_enabled and self.llm_fallback_provider:
                active_providers.add(self.llm_fallback_provider.strip().lower())
            if "groq" in active_providers and any(
                v is None
                for v in (
                    self.groq_budget_rpm,
                    self.groq_budget_rpd,
                    self.groq_budget_tpm,
                    self.groq_budget_tpd,
                )
            ):
                raise ValueError(
                    "Verified GROQ_BUDGET_* ceilings are required when Groq is active "
                    "in production."
                )
            if "gemini" in active_providers and any(
                v is None
                for v in (self.gemini_budget_rpm, self.gemini_budget_rpd, self.gemini_budget_tpm)
            ):
                raise ValueError(
                    "Verified GEMINI_BUDGET_RPM, GEMINI_BUDGET_RPD, and GEMINI_BUDGET_TPM "
                    "are required when Gemini is active in production."
                )
        if self.google_oauth_enabled:
            if (
                not self.google_oauth_client_id.strip()
                or not self.google_oauth_client_secret.strip()
                or not self.google_oauth_redirect_uri.strip()
            ):
                raise ValueError(
                    "GOOGLE_OAUTH_CLIENT_ID, GOOGLE_OAUTH_CLIENT_SECRET, and "
                    "GOOGLE_OAUTH_REDIRECT_URI are required when GOOGLE_OAUTH_ENABLED is True."
                )
            if self.environment == "production":
                if not self.google_oauth_redirect_uri.strip().startswith("https://"):
                    raise ValueError("GOOGLE_OAUTH_REDIRECT_URI must use HTTPS in production.")
                if not self.frontend_base_url.strip().startswith("https://"):
                    raise ValueError("FRONTEND_BASE_URL must use HTTPS in production.")
        return self

    # ------------------------------------------------------------------
    # Logging
    # ------------------------------------------------------------------
    log_level: str = Field(default="INFO", description="Logging level.")

    @field_validator("log_level", mode="before")
    @classmethod
    def uppercase_log_level(cls, value: str) -> str:
        return value.upper()

    @field_validator("environment", mode="before")
    @classmethod
    def lowercase_environment(cls, value: str) -> str:
        return value.lower()


@lru_cache
def get_settings() -> Settings:
    """Return cached application settings.

    Using lru_cache ensures settings are parsed once at startup and reused
    across the application, avoiding repeated environment lookups.
    """
    return Settings()


def configure_logging(settings: Settings) -> None:
    """Configure root logger based on application settings."""
    numeric_level = getattr(logging, settings.log_level, logging.INFO)
    logging.basicConfig(
        level=numeric_level,
        format="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S",
    )
