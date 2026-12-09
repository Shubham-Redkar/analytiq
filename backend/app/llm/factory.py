"""LLM Provider factory and dependency injection utilities."""

from typing import Any

from app.core.config import Settings, get_settings
from app.llm.contracts import LLMProvider
from app.llm.providers.gemini import GeminiProvider
from app.llm.providers.groq import GroqProvider
from app.llm.providers.mock import MockLLMProvider
from app.llm.providers.ollama import OllamaProvider
from app.llm.routing import CircuitBreaker, FailoverLLMRouter


def _build_single_provider(
    *,
    cfg: Settings,
    provider_name: str,
    model_name: str,
    max_retries: int,
    overrides: dict[str, Any],
) -> LLMProvider:
    if provider_name == "mock":
        return MockLLMProvider(
            model=model_name,
            canned_responses=overrides.get("canned_responses"),
            simulate_error=overrides.get("simulate_error"),
            simulate_unhealthy=overrides.get("simulate_unhealthy", False),
        )

    if provider_name == "ollama":
        return OllamaProvider(
            base_url=overrides.get("base_url", cfg.ollama_base_url),
            model=model_name,
            connect_timeout=overrides.get("connect_timeout", cfg.llm_connect_timeout_seconds),
            request_timeout=overrides.get("request_timeout", cfg.llm_request_timeout_seconds),
            max_retries=max_retries,
            http_client=overrides.get("http_client"),
        )

    if provider_name == "gemini":
        api_key = overrides.get("api_key", cfg.gemini_api_key.get_secret_value())
        return GeminiProvider(
            api_key=api_key,
            model=model_name,
            connect_timeout=overrides.get("connect_timeout", cfg.llm_connect_timeout_seconds),
            request_timeout=overrides.get("request_timeout", cfg.llm_request_timeout_seconds),
            max_retries=max_retries,
            client=overrides.get("client"),
        )

    if provider_name == "groq":
        api_key = overrides.get("api_key", cfg.groq_api_key.get_secret_value())
        return GroqProvider(
            api_key=api_key,
            model=model_name,
            connect_timeout=overrides.get("connect_timeout", cfg.llm_connect_timeout_seconds),
            request_timeout=overrides.get("request_timeout", cfg.llm_request_timeout_seconds),
            max_retries=max_retries,
            client=overrides.get("client"),
        )

    raise ValueError(f"Unknown or unsupported LLM provider: '{provider_name}'")


def create_llm_provider(
    settings: Settings | None = None,
    **overrides: Any,
) -> LLMProvider:
    """Instantiate configured LLMProvider (or FailoverLLMRouter) based on settings."""
    cfg = settings or get_settings()
    explicit_provider = "provider" in overrides
    provider_name = str(overrides.get("provider", cfg.llm_provider)).lower()
    model_name = str(overrides.get("model", cfg.llm_model))
    failover_enabled = bool(
        overrides.get("failover_enabled", False if explicit_provider else cfg.llm_failover_enabled)
    )

    if failover_enabled:
        fb_provider_name = str(
            overrides.get("fallback_provider", cfg.llm_fallback_provider)
        ).lower()
        fb_model_name = str(overrides.get("fallback_model", cfg.llm_fallback_model))
        if not fb_provider_name or fb_provider_name == provider_name:
            raise ValueError("Invalid automatic failover provider configuration.")

        # Disable per-provider retries under FailoverLLMRouter to prevent retry multiplication.
        primary = overrides.get("primary_provider_instance") or _build_single_provider(
            cfg=cfg,
            provider_name=provider_name,
            model_name=model_name,
            max_retries=0,
            overrides=overrides,
        )
        fallback = overrides.get("fallback_provider_instance") or _build_single_provider(
            cfg=cfg,
            provider_name=fb_provider_name,
            model_name=fb_model_name,
            max_retries=0,
            overrides={},
        )
        primary_breaker = overrides.get("primary_breaker") or CircuitBreaker(
            provider_name=provider_name,
            model_name=model_name,
            failure_threshold=cfg.llm_circuit_failure_threshold,
            initial_cooldown_seconds=cfg.llm_circuit_initial_cooldown_seconds,
            max_cooldown_seconds=cfg.llm_circuit_max_cooldown_seconds,
            unknown_rate_limit_cooldown_seconds=cfg.llm_circuit_unknown_rate_limit_cooldown_seconds,
        )
        fallback_breaker = overrides.get("fallback_breaker") or CircuitBreaker(
            provider_name=fb_provider_name,
            model_name=fb_model_name,
            failure_threshold=cfg.llm_circuit_failure_threshold,
            initial_cooldown_seconds=cfg.llm_circuit_initial_cooldown_seconds,
            max_cooldown_seconds=cfg.llm_circuit_max_cooldown_seconds,
            unknown_rate_limit_cooldown_seconds=cfg.llm_circuit_unknown_rate_limit_cooldown_seconds,
        )
        return FailoverLLMRouter(
            primary_provider=primary,
            fallback_provider=fallback,
            primary_name=provider_name,
            primary_model=model_name,
            fallback_name=fb_provider_name,
            fallback_model=fb_model_name,
            primary_breaker=primary_breaker,
            fallback_breaker=fallback_breaker,
        )

    # Disable internal provider retry loops when global budget enforcement is active on cloud
    # providers so every network attempt passes through durable budget & user-quota reservation.
    default_retries = (
        0
        if (cfg.llm_global_budget_enabled and provider_name in ("gemini", "groq"))
        else cfg.llm_max_provider_retries
    )
    return _build_single_provider(
        cfg=cfg,
        provider_name=provider_name,
        model_name=model_name,
        max_retries=overrides.get("max_retries", default_retries),
        overrides=overrides,
    )
