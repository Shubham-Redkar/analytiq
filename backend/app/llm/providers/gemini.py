"""Google Gemini API client implementation using the official google-genai SDK."""

import asyncio
import json
import logging
import secrets
import time
from typing import Any

import httpx
from app.llm.contracts import (
    LLMHealthStatus,
    LLMProvider,
    LLMRequest,
    LLMResponse,
    MessageRole,
)
from app.llm.exceptions import (
    LLMAuthenticationError,
    LLMContextLimitExceededError,
    LLMInvalidResponseError,
    LLMModelUnavailableError,
    LLMProviderOverloadError,
    LLMProviderUnavailableError,
    LLMRateLimitError,
    LLMSafetyBlockedError,
    LLMStructuredOutputError,
    LLMTimeoutError,
)
from google import genai
from google.genai import errors, types

logger = logging.getLogger(__name__)

_SAFETY_FINISH_REASONS = frozenset(
    {"SAFETY", "RECITATION", "BLOCKLIST", "PROHIBITED_CONTENT", "SPII", "IMAGE_SAFETY"}
)
_UNSUPPORTED_SCHEMA_KEYS = frozenset({"$schema", "$id", "additionalProperties"})


def adapt_schema_for_gemini(schema: dict[str, Any]) -> dict[str, Any]:
    """Return a clean JSON Schema copy without keywords rejected by Gemini."""
    adapted: dict[str, Any] = {}
    for key, value in schema.items():
        if key in _UNSUPPORTED_SCHEMA_KEYS:
            continue
        if isinstance(value, dict):
            adapted[key] = adapt_schema_for_gemini(value)
        elif isinstance(value, list):
            adapted[key] = [
                adapt_schema_for_gemini(item) if isinstance(item, dict) else item for item in value
            ]
        else:
            adapted[key] = value
    return adapted


def _extract_finish_reason(response: Any) -> str | None:
    """Extract normalized finish reason string from a Gemini response."""
    candidates = getattr(response, "candidates", None)
    if not candidates:
        return None
    raw_reason = getattr(candidates[0], "finish_reason", None)
    if raw_reason is None:
        return None
    return str(getattr(raw_reason, "value", raw_reason)).upper().split(".")[-1]


def _extract_usage_metadata(response: Any) -> tuple[int | None, int | None, dict[str, Any]]:
    """Extract normalized token usage without fabricating missing values."""
    usage = getattr(response, "usage_metadata", None)
    if usage is None:
        return None, None, {}
    input_tokens = getattr(usage, "prompt_token_count", None)
    output_tokens = getattr(usage, "candidates_token_count", None)
    extra: dict[str, Any] = {}
    for field_name, meta_key in (
        ("total_token_count", "total_tokens"),
        ("cached_content_token_count", "cached_tokens"),
        ("thoughts_token_count", "thinking_tokens"),
    ):
        val = getattr(usage, field_name, None)
        if isinstance(val, int):
            extra[meta_key] = val
    return (
        input_tokens if isinstance(input_tokens, int) else None,
        output_tokens if isinstance(output_tokens, int) else None,
        extra,
    )


class GeminiProvider(LLMProvider):
    """Concrete LLMProvider connecting to Google Gemini Developer API via google-genai."""

    def __init__(
        self,
        *,
        api_key: str,
        model: str = "gemini-3.5-flash-lite",
        connect_timeout: float = 5.0,
        request_timeout: float = 120.0,
        max_retries: int = 1,
        client: Any | None = None,
    ) -> None:
        if client is None and not api_key.strip():
            raise LLMAuthenticationError(
                "GEMINI_API_KEY is required when LLM_PROVIDER is 'gemini'.",
                provider="gemini",
            )
        self.model = model
        self.connect_timeout = connect_timeout
        self.request_timeout = request_timeout
        self.max_retries = max_retries
        self._own_client = client is None
        self._last_generation_status: str | None = None
        self._last_generation_error: str | None = None
        self._last_generation_at: float = 0.0
        self._client: Any = client or genai.Client(
            api_key=api_key,
            http_options=types.HttpOptions(
                timeout=max(1000, int(request_timeout * 1000)),
                retry_options=types.HttpRetryOptions(attempts=1),
            ),
        )

    def _build_contents_and_config(
        self,
        request: LLMRequest,
        timeout_val: float,
    ) -> tuple[list[types.Content], types.GenerateContentConfig]:
        system_parts: list[str] = []
        contents: list[types.Content] = []
        for msg in request.messages:
            if msg.role == MessageRole.SYSTEM:
                if msg.content.strip():
                    system_parts.append(msg.content)
            elif msg.role == MessageRole.ASSISTANT:
                contents.append(
                    types.Content(role="model", parts=[types.Part.from_text(text=msg.content)])
                )
            else:
                contents.append(
                    types.Content(role="user", parts=[types.Part.from_text(text=msg.content)])
                )

        if not contents:
            contents.append(types.Content(role="user", parts=[types.Part.from_text(text="")]))

        schema_dict = (
            adapt_schema_for_gemini(request.response_schema)
            if request.response_schema is not None
            else None
        )
        config = types.GenerateContentConfig(
            system_instruction="\n\n".join(system_parts) if system_parts else None,
            temperature=request.temperature,
            max_output_tokens=request.max_tokens,
            response_mime_type="application/json",
            response_json_schema=schema_dict,
            http_options=types.HttpOptions(
                timeout=max(1000, int(timeout_val * 1000)),
                retry_options=types.HttpRetryOptions(attempts=1),
            ),
        )
        return contents, config

    async def generate(self, request: LLMRequest) -> LLMResponse:
        """Call Gemini models.generate_content asynchronously with bounded retries and deadline."""
        target_model = request.model or self.model
        timeout_val = request.timeout_seconds or self.request_timeout
        contents, config = self._build_contents_and_config(request, timeout_val)

        attempts = 0
        start_time = time.perf_counter()
        last_exception: Exception | None = None

        while attempts <= self.max_retries:
            attempts += 1
            elapsed = time.perf_counter() - start_time
            remaining = timeout_val - elapsed
            if remaining <= 0.1:
                raise LLMTimeoutError(
                    f"Gemini request exceeded deadline ({timeout_val:.1f}s).",
                    provider="gemini",
                )

            try:
                response = await asyncio.wait_for(
                    self._client.aio.models.generate_content(
                        model=target_model,
                        contents=contents,
                        config=config,
                    ),
                    timeout=remaining,
                )
                duration_ms = (time.perf_counter() - start_time) * 1000.0
                parsed_resp = self._parse_response(
                    response=response,
                    target_model=target_model,
                    duration_ms=duration_ms,
                    attempts=attempts,
                )
                self._last_generation_status = "verified"
                self._last_generation_error = None
                self._last_generation_at = time.monotonic()
                return parsed_resp

            except asyncio.CancelledError:
                raise
            except TimeoutError as exc:
                last_exception = LLMTimeoutError(
                    f"Gemini request timed out after {timeout_val:.1f}s.",
                    provider="gemini",
                    fallback_eligible=True,
                )
                last_exception.__cause__ = exc
                self._record_generation_failure("transient_error", last_exception.message)
                if attempts > self.max_retries:
                    raise last_exception from exc
            except errors.APIError as exc:
                mapped, retryable, retry_after = self._classify_api_error(exc, target_model)
                last_exception = mapped
                if isinstance(mapped, LLMModelUnavailableError):
                    self._record_generation_failure("model_restricted", mapped.message)
                elif isinstance(mapped, LLMAuthenticationError):
                    self._record_generation_failure("auth_error", mapped.message)
                elif isinstance(mapped, LLMRateLimitError):
                    self._record_generation_failure("quota_exhausted", mapped.message)
                elif isinstance(mapped, (LLMProviderOverloadError, LLMProviderUnavailableError)):
                    self._record_generation_failure("transient_error", mapped.message)
                if not retryable or attempts > self.max_retries:
                    raise mapped from exc
                if retry_after is not None:
                    remaining_after = timeout_val - (time.perf_counter() - start_time)
                    if remaining_after <= retry_after + 0.5:
                        raise mapped from exc
                    await asyncio.sleep(retry_after)
                    continue
            except (httpx.HTTPError, OSError) as exc:
                last_exception = LLMProviderUnavailableError(
                    f"Gemini network error: {type(exc).__name__}",
                    provider="gemini",
                    fallback_eligible=True,
                )
                last_exception.__cause__ = exc
                self._record_generation_failure("transient_error", last_exception.message)
                if attempts > self.max_retries:
                    raise last_exception from exc

            # Bounded jittered backoff respecting overall deadline
            remaining_after = timeout_val - (time.perf_counter() - start_time)
            jitter = (int.from_bytes(secrets.token_bytes(2), "big") / 65535.0) * 0.30 + 0.05
            backoff = min(2.0 * (2 ** (attempts - 1)), 5.0) + jitter
            if remaining_after <= backoff + 0.5:
                assert last_exception is not None
                raise last_exception
            await asyncio.sleep(backoff)

        raise last_exception or LLMProviderUnavailableError(
            "Gemini generation failed after retries.", provider="gemini"
        )

    def _classify_api_error(
        self, exc: errors.APIError, target_model: str
    ) -> tuple[Exception, bool, float | None]:
        code = getattr(exc, "code", None)
        msg_lower = (getattr(exc, "message", "") or str(exc)).lower()
        retry_after: float | None = None
        resp_obj = getattr(exc, "response", None)
        headers = getattr(resp_obj, "headers", None)
        if headers is not None and hasattr(headers, "get"):
            raw_ra = headers.get("retry-after") or headers.get("Retry-After")
            if raw_ra is not None:
                try:
                    parsed_ra = float(raw_ra)
                    if 0.0 < parsed_ra <= 60.0:
                        retry_after = parsed_ra
                except (TypeError, ValueError):
                    retry_after = None

        if code in (401, 403):
            return (
                LLMAuthenticationError(
                    "Gemini authentication failed. Check server GEMINI_API_KEY configuration.",
                    provider="gemini",
                    fallback_eligible=False,
                ),
                False,
                None,
            )
        if code == 404:
            return (
                LLMModelUnavailableError(
                    f"Gemini model '{target_model}' was not found or is unavailable.",
                    provider="gemini",
                    fallback_eligible=True,
                ),
                False,
                None,
            )
        if code == 429 or "resource_exhausted" in msg_lower or "quota" in msg_lower:
            is_daily_exhausted = any(
                marker in msg_lower for marker in ("per day", "daily", "rpd", "requests_per_day")
            )
            is_rpm = any(
                marker in msg_lower for marker in ("per minute", "rpm", "requests_per_minute")
            )
            is_tpm = any(
                marker in msg_lower for marker in ("tokens per minute", "tpm", "tokens_per_minute")
            )
            rate_limit_category = (
                "rpd"
                if is_daily_exhausted
                else ("rpm" if is_rpm else ("tpm" if is_tpm else "unknown"))
            )
            return (
                LLMRateLimitError(
                    "Gemini rate limit or quota exceeded. Please retry shortly.",
                    provider="gemini",
                    retry_after_seconds=retry_after,
                    fallback_eligible=True,
                    rate_limit_metadata={
                        "daily_exhausted": is_daily_exhausted,
                        "category": rate_limit_category,
                    },
                ),
                not is_daily_exhausted,
                retry_after if not is_daily_exhausted else None,
            )
        if code == 400:
            if "token" in msg_lower or "context" in msg_lower or "too large" in msg_lower:
                return (
                    LLMContextLimitExceededError(
                        "Gemini request exceeded model context/token limits.",
                        provider="gemini",
                        fallback_eligible=False,
                    ),
                    False,
                    None,
                )
            return (
                LLMInvalidResponseError(
                    "Gemini rejected request (HTTP 400).",
                    provider="gemini",
                    fallback_eligible=False,
                ),
                False,
                None,
            )
        if code in (500, 502, 503, 504):
            return (
                LLMProviderOverloadError(
                    f"Gemini service temporarily unavailable (HTTP {code}).",
                    provider="gemini",
                    retry_after_seconds=retry_after,
                    fallback_eligible=True,
                ),
                True,
                retry_after,
            )
        return (
            LLMProviderUnavailableError(
                f"Gemini API error (HTTP {code or 'unknown'}).",
                provider="gemini",
                fallback_eligible=True,
            ),
            False,
            None,
        )

    def _parse_response(
        self,
        *,
        response: Any,
        target_model: str,
        duration_ms: float,
        attempts: int,
    ) -> LLMResponse:
        finish_reason = _extract_finish_reason(response)
        if finish_reason in _SAFETY_FINISH_REASONS:
            raise LLMSafetyBlockedError(
                f"Gemini response blocked by safety policy ({finish_reason}).",
                provider="gemini",
            )

        raw_text = getattr(response, "text", None)
        content = raw_text.strip() if isinstance(raw_text, str) else ""
        if not content:
            raise LLMInvalidResponseError(
                "Gemini returned an empty response.",
                provider="gemini",
            )

        try:
            parsed_json = json.loads(content)
        except json.JSONDecodeError as exc:
            if finish_reason == "MAX_TOKENS":
                raise LLMStructuredOutputError(
                    "Gemini output was truncated at max_output_tokens before completing JSON.",
                    provider="gemini",
                ) from exc
            raise LLMStructuredOutputError(
                f"Gemini returned invalid JSON: {exc}",
                provider="gemini",
            ) from exc

        if not isinstance(parsed_json, dict):
            raise LLMStructuredOutputError(
                f"Gemini JSON output must be an object, got {type(parsed_json).__name__}.",
                provider="gemini",
            )

        input_tokens, output_tokens, usage_extra = _extract_usage_metadata(response)
        metadata: dict[str, Any] = {
            "processing_mode": "cloud",
            "attempts": attempts,
            "retries": max(0, attempts - 1),
            **usage_extra,
        }
        return LLMResponse(
            content=content,
            provider="gemini",
            model=target_model,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            finish_reason=finish_reason,
            duration_ms=duration_ms,
            structured_data=parsed_json,
            metadata=metadata,
        )

    def _record_generation_failure(self, status: str, message: str) -> None:
        self._last_generation_status = status
        self._last_generation_error = message
        self._last_generation_at = time.monotonic()

    async def health_check(self) -> LLMHealthStatus:
        """Lightweight metadata check via models.get combined with recent generation status."""
        probe_timeout = min(self.connect_timeout, 5.0)
        try:
            await asyncio.wait_for(
                self._client.aio.models.get(model=self.model),
                timeout=probe_timeout,
            )
            now = time.monotonic()
            gen_status = self._last_generation_status
            gen_age = now - self._last_generation_at
            if gen_status in ("model_restricted", "auth_error") and gen_age < 600.0:
                return LLMHealthStatus(
                    available=False,
                    provider="gemini",
                    model=self.model,
                    status=gen_status,
                    error=self._last_generation_error,
                    metadata={
                        "processing_mode": "cloud",
                        "metadata_available": True,
                        "generation_status": gen_status,
                    },
                )
            if gen_status == "quota_exhausted" and gen_age < 120.0:
                return LLMHealthStatus(
                    available=False,
                    provider="gemini",
                    model=self.model,
                    status="quota_exhausted",
                    error=self._last_generation_error,
                    metadata={
                        "processing_mode": "cloud",
                        "metadata_available": True,
                        "generation_status": "quota_exhausted",
                    },
                )
            reported_gen = "verified" if gen_status == "verified" else "unverified"
            return LLMHealthStatus(
                available=True,
                provider="gemini",
                model=self.model,
                status="ready",
                metadata={
                    "processing_mode": "cloud",
                    "metadata_available": True,
                    "generation_status": reported_gen,
                },
            )
        except errors.APIError as exc:
            code = getattr(exc, "code", None)
            if code in (401, 403):
                return LLMHealthStatus(
                    available=False,
                    provider="gemini",
                    model=self.model,
                    status="auth_error",
                    error="Gemini API key is invalid or unauthorized.",
                    metadata={"processing_mode": "cloud"},
                )
            if code == 404:
                return LLMHealthStatus(
                    available=False,
                    provider="gemini",
                    model=self.model,
                    status="model_unavailable",
                    error=f"Configured Gemini model '{self.model}' was not found.",
                    metadata={"processing_mode": "cloud"},
                )
            return LLMHealthStatus(
                available=False,
                provider="gemini",
                model=self.model,
                status="unavailable",
                error=f"Gemini API error (HTTP {code or 'unknown'}).",
                metadata={"processing_mode": "cloud"},
            )
        except TimeoutError:
            return LLMHealthStatus(
                available=False,
                provider="gemini",
                model=self.model,
                status="timeout",
                error="Timed out checking Gemini model availability.",
                metadata={"processing_mode": "cloud"},
            )
        except Exception as exc:
            logger.warning("Gemini health check failed: %s", type(exc).__name__)
            return LLMHealthStatus(
                available=False,
                provider="gemini",
                model=self.model,
                status="unavailable",
                error=f"Gemini availability check failed ({type(exc).__name__}).",
                metadata={"processing_mode": "cloud"},
            )

    async def close(self) -> None:
        """Release underlying google-genai async client resources."""
        if self._own_client:
            aio = getattr(self._client, "aio", None)
            if aio is not None and hasattr(aio, "aclose"):
                await aio.aclose()
