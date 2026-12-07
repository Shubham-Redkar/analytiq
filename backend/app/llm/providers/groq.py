"""Groq Cloud API client implementation using the official groq Python SDK."""

import asyncio
import json
import logging
import secrets
import time
from typing import Any

import groq
import httpx
from app.llm.contracts import (
    LLMHealthStatus,
    LLMProvider,
    LLMRequest,
    LLMResponse,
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

logger = logging.getLogger(__name__)

_STRIPPED_SCHEMA_KEYS = frozenset({"$schema", "$id"})
_REASONING_MODELS_PREFIX = "openai/gpt-oss-"


def _make_nullable(prop_schema: dict[str, Any]) -> dict[str, Any]:
    """Ensure a property schema permits null values for strict JSON Schema mode."""
    if "anyOf" in prop_schema:
        variants = list(prop_schema["anyOf"])
        if not any(isinstance(v, dict) and v.get("type") == "null" for v in variants):
            variants.append({"type": "null"})
        return {**prop_schema, "anyOf": variants}

    prop_type = prop_schema.get("type")
    if isinstance(prop_type, list):
        if "null" not in prop_type:
            return {**prop_schema, "type": [*prop_type, "null"]}
        return prop_schema

    if isinstance(prop_type, str) and prop_type != "null":
        if "enum" in prop_schema:
            return {"anyOf": [prop_schema, {"type": "null"}]}
        return {**prop_schema, "type": [prop_type, "null"]}

    return {"anyOf": [prop_schema, {"type": "null"}]}


def adapt_schema_for_groq(schema: dict[str, Any]) -> dict[str, Any]:
    """Return a clean JSON Schema copy compatible with Groq strict json_schema mode.

    Preserves the original canonical schema untouched while enforcing
    ``additionalProperties: false`` and full ``required`` lists on object nodes.
    """
    if "$ref" in schema:
        return {"$ref": schema["$ref"]}

    adapted: dict[str, Any] = {}
    for key, value in schema.items():
        if key in _STRIPPED_SCHEMA_KEYS:
            continue
        if key == "properties" and isinstance(value, dict):
            adapted[key] = {
                prop_name: (
                    adapt_schema_for_groq(prop_val) if isinstance(prop_val, dict) else prop_val
                )
                for prop_name, prop_val in value.items()
            }
        elif key in ("$defs", "definitions") and isinstance(value, dict):
            adapted[key] = {
                def_name: (adapt_schema_for_groq(def_val) if isinstance(def_val, dict) else def_val)
                for def_name, def_val in value.items()
            }
        elif isinstance(value, dict):
            adapted[key] = adapt_schema_for_groq(value)
        elif isinstance(value, list):
            adapted[key] = [
                adapt_schema_for_groq(item) if isinstance(item, dict) else item for item in value
            ]
        else:
            adapted[key] = value

    is_object = adapted.get("type") == "object" or "properties" in adapted
    if is_object:
        adapted["additionalProperties"] = False
        props = adapted.get("properties")
        if isinstance(props, dict):
            orig_required = set(adapted.get("required") or [])
            updated_props: dict[str, Any] = {}
            for prop_name, prop_val in props.items():
                if prop_name not in orig_required and isinstance(prop_val, dict):
                    updated_props[prop_name] = _make_nullable(prop_val)
                else:
                    updated_props[prop_name] = prop_val
            adapted["properties"] = updated_props
            adapted["required"] = list(updated_props.keys())

    return adapted


def _extract_usage_metadata(response: Any) -> tuple[int | None, int | None, dict[str, Any]]:
    """Extract normalized token usage without inventing missing values or double-counting."""
    usage = getattr(response, "usage", None)
    if usage is None:
        return None, None, {}
    input_tokens = getattr(usage, "prompt_tokens", None)
    output_tokens = getattr(usage, "completion_tokens", None)
    extra: dict[str, Any] = {}
    total_tokens = getattr(usage, "total_tokens", None)
    if isinstance(total_tokens, int):
        extra["total_tokens"] = total_tokens

    completion_details = getattr(usage, "completion_tokens_details", None)
    if completion_details is not None:
        reasoning_tokens = getattr(completion_details, "reasoning_tokens", None)
        if isinstance(reasoning_tokens, int):
            extra["reasoning_tokens"] = reasoning_tokens

    return (
        input_tokens if isinstance(input_tokens, int) else None,
        output_tokens if isinstance(output_tokens, int) else None,
        extra,
    )


def _extract_rate_limit_metadata(headers: Any) -> dict[str, Any]:
    """Extract normalized Groq rate-limit headers without exposing sensitive data."""
    if headers is None or not hasattr(headers, "get"):
        return {}
    meta: dict[str, Any] = {}
    for header_name, meta_key, is_int in (
        ("x-ratelimit-limit-requests", "limit_requests_rpd", True),
        ("x-ratelimit-remaining-requests", "remaining_requests_rpd", True),
        ("x-ratelimit-reset-requests", "reset_requests_rpd", False),
        ("x-ratelimit-limit-tokens", "limit_tokens_tpm", True),
        ("x-ratelimit-remaining-tokens", "remaining_tokens_tpm", True),
        ("x-ratelimit-reset-tokens", "reset_tokens_tpm", False),
    ):
        raw = headers.get(header_name)
        if raw is None:
            continue
        if is_int:
            try:
                meta[meta_key] = int(raw)
            except (TypeError, ValueError):
                continue
        else:
            meta[meta_key] = str(raw)
    return meta


def _extract_retry_after(exc: Exception) -> float | None:
    """Safely parse bounded Retry-After seconds from a Groq API exception."""
    resp_obj = getattr(exc, "response", None)
    headers = getattr(resp_obj, "headers", None)
    if headers is None or not hasattr(headers, "get"):
        return None
    raw_ra = headers.get("retry-after") or headers.get("Retry-After")
    if raw_ra is None:
        return None
    try:
        parsed = float(raw_ra)
        if 0.0 < parsed <= 60.0:
            return parsed
    except (TypeError, ValueError):
        return None
    return None


def _is_daily_quota_exhausted(exc: Exception, msg_lower: str) -> bool:
    """Determine if a 429 response indicates daily quota exhaustion rather than RPM/TPM."""
    resp_obj = getattr(exc, "response", None)
    headers = getattr(resp_obj, "headers", None)
    if headers is not None and hasattr(headers, "get"):
        rem_req = headers.get("x-ratelimit-remaining-requests")
        if rem_req is not None and str(rem_req).strip() == "0":
            return True
    return any(
        marker in msg_lower
        for marker in ("per day", "daily", "rpd", "tpd", "requests per day", "tokens per day")
    )


class GroqProvider(LLMProvider):
    """Concrete LLMProvider connecting to Groq Cloud via the official groq AsyncGroq SDK."""

    def __init__(
        self,
        *,
        api_key: str,
        model: str = "openai/gpt-oss-20b",
        connect_timeout: float = 5.0,
        request_timeout: float = 120.0,
        max_retries: int = 1,
        reasoning_effort: str = "low",
        client: Any | None = None,
    ) -> None:
        if client is None and not api_key.strip():
            raise LLMAuthenticationError(
                "GROQ_API_KEY is required when LLM_PROVIDER is 'groq'.",
                provider="groq",
            )
        self.model = model
        self.connect_timeout = connect_timeout
        self.request_timeout = request_timeout
        self.max_retries = max_retries
        self.reasoning_effort = reasoning_effort
        self._own_client = client is None
        self._last_generation_status: str | None = None
        self._last_generation_error: str | None = None
        self._last_generation_at: float = 0.0
        self._client: Any = client or groq.AsyncGroq(
            api_key=api_key,
            timeout=httpx.Timeout(request_timeout, connect=connect_timeout),
            max_retries=0,
        )

    def _build_request_kwargs(
        self,
        request: LLMRequest,
        target_model: str,
        remaining_timeout: float,
    ) -> dict[str, Any]:
        messages = [msg.to_dict() for msg in request.messages]
        if request.response_schema is not None:
            response_format: dict[str, Any] = {
                "type": "json_schema",
                "json_schema": {
                    "name": "analytiq_structured_output",
                    "strict": True,
                    "schema": adapt_schema_for_groq(request.response_schema),
                },
            }
        else:
            response_format = {"type": "json_object"}

        kwargs: dict[str, Any] = {
            "model": target_model,
            "messages": messages,
            "temperature": request.temperature,
            "max_completion_tokens": request.max_tokens,
            "response_format": response_format,
            "timeout": remaining_timeout,
        }
        if target_model.startswith(_REASONING_MODELS_PREFIX):
            kwargs["reasoning_effort"] = self.reasoning_effort
            kwargs["include_reasoning"] = False
        return kwargs

    async def generate(self, request: LLMRequest) -> LLMResponse:
        """Call Groq chat.completions.create asynchronously with bounded retries and deadline."""
        target_model = request.model or self.model
        timeout_val = request.timeout_seconds or self.request_timeout

        attempts = 0
        start_time = time.perf_counter()
        last_exception: Exception | None = None

        while attempts <= self.max_retries:
            attempts += 1
            elapsed = time.perf_counter() - start_time
            remaining = timeout_val - elapsed
            if remaining <= 0.1:
                raise LLMTimeoutError(
                    f"Groq request exceeded deadline ({timeout_val:.1f}s).",
                    provider="groq",
                )

            kwargs = self._build_request_kwargs(request, target_model, remaining)
            try:
                response = await asyncio.wait_for(
                    self._client.chat.completions.create(**kwargs),
                    timeout=remaining,
                )
                duration_ms = (time.perf_counter() - start_time) * 1000.0
                parsed_resp = self._parse_response(
                    response=response,
                    target_model=target_model,
                    duration_ms=duration_ms,
                    attempts=attempts,
                    response_schema=request.response_schema,
                )
                self._last_generation_status = "verified"
                self._last_generation_error = None
                self._last_generation_at = time.monotonic()
                return parsed_resp

            except asyncio.CancelledError:
                raise
            except (groq.APITimeoutError, TimeoutError) as exc:
                last_exception = LLMTimeoutError(
                    f"Groq request timed out after {timeout_val:.1f}s.",
                    provider="groq",
                )
                last_exception.__cause__ = exc
                self._record_generation_failure("transient_error", last_exception.message)
                if attempts > self.max_retries:
                    raise last_exception from exc
            except groq.APIStatusError as exc:
                mapped, retryable, retry_after = self._classify_status_error(exc, target_model)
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
            except (groq.APIConnectionError, httpx.HTTPError, OSError) as exc:
                last_exception = LLMProviderUnavailableError(
                    f"Groq network error: {type(exc).__name__}",
                    provider="groq",
                )
                last_exception.__cause__ = exc
                self._record_generation_failure("transient_error", last_exception.message)
                if attempts > self.max_retries:
                    raise last_exception from exc

            remaining_after = timeout_val - (time.perf_counter() - start_time)
            jitter = (int.from_bytes(secrets.token_bytes(2), "big") / 65535.0) * 0.30 + 0.05
            backoff = min(2.0 * (2 ** (attempts - 1)), 5.0) + jitter
            if remaining_after <= backoff + 0.5:
                assert last_exception is not None
                raise last_exception
            await asyncio.sleep(backoff)

        raise last_exception or LLMProviderUnavailableError(
            "Groq generation failed after retries.", provider="groq"
        )

    def _classify_status_error(
        self, exc: groq.APIStatusError, target_model: str
    ) -> tuple[Exception, bool, float | None]:
        code = getattr(exc, "status_code", None)
        msg_lower = (getattr(exc, "message", "") or str(exc)).lower()
        retry_after = _extract_retry_after(exc)

        if isinstance(exc, (groq.AuthenticationError, groq.PermissionDeniedError)) or code in (
            401,
            403,
        ):
            return (
                LLMAuthenticationError(
                    "Groq authentication failed. Check server GROQ_API_KEY configuration.",
                    provider="groq",
                    fallback_eligible=False,
                ),
                False,
                None,
            )
        if isinstance(exc, groq.NotFoundError) or code == 404:
            return (
                LLMModelUnavailableError(
                    f"Groq model '{target_model}' was not found or is unavailable.",
                    provider="groq",
                    fallback_eligible=True,
                ),
                False,
                None,
            )
        if isinstance(exc, groq.RateLimitError) or code == 429:
            is_daily_exhausted = _is_daily_quota_exhausted(exc, msg_lower)
            resp_obj = getattr(exc, "response", None)
            rl_meta = _extract_rate_limit_metadata(getattr(resp_obj, "headers", None))
            return (
                LLMRateLimitError(
                    "Groq rate limit or quota exceeded. Please retry shortly.",
                    provider="groq",
                    retry_after_seconds=retry_after,
                    fallback_eligible=True,
                    rate_limit_metadata=rl_meta,
                ),
                not is_daily_exhausted,
                retry_after if not is_daily_exhausted else None,
            )
        if isinstance(exc, (groq.BadRequestError, groq.UnprocessableEntityError)) or code in (
            400,
            422,
        ):
            if any(
                tok in msg_lower for tok in ("token", "context", "too large", "maximum context")
            ):
                return (
                    LLMContextLimitExceededError(
                        "Groq request exceeded model context/token limits.",
                        provider="groq",
                        fallback_eligible=False,
                    ),
                    False,
                    None,
                )
            return (
                LLMInvalidResponseError(
                    f"Groq rejected request (HTTP {code or 400}).",
                    provider="groq",
                    fallback_eligible=False,
                ),
                False,
                None,
            )
        if isinstance(exc, groq.InternalServerError) or code in (500, 502, 503, 504):
            return (
                LLMProviderOverloadError(
                    f"Groq service temporarily unavailable (HTTP {code or 500}).",
                    provider="groq",
                    retry_after_seconds=retry_after,
                    fallback_eligible=True,
                ),
                True,
                retry_after,
            )
        return (
            LLMProviderUnavailableError(
                f"Groq API error (HTTP {code or 'unknown'}).",
                provider="groq",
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
        response_schema: dict[str, Any] | None = None,
    ) -> LLMResponse:
        choices = getattr(response, "choices", None)
        if not choices:
            raise LLMInvalidResponseError("Groq returned no completion choices.", provider="groq")

        choice = choices[0]
        raw_reason = getattr(choice, "finish_reason", None)
        finish_reason = str(raw_reason).upper() if raw_reason is not None else None
        if finish_reason == "CONTENT_FILTER":
            raise LLMSafetyBlockedError(
                "Groq response blocked by content filter.",
                provider="groq",
            )

        message = getattr(choice, "message", None)
        raw_text = getattr(message, "content", None) if message is not None else None
        content = raw_text.strip() if isinstance(raw_text, str) else ""
        if not content:
            raise LLMInvalidResponseError("Groq returned an empty response.", provider="groq")

        try:
            parsed_json = json.loads(content)
        except json.JSONDecodeError as exc:
            if finish_reason == "LENGTH":
                raise LLMStructuredOutputError(
                    "Groq output was truncated at max_completion_tokens before completing JSON.",
                    provider="groq",
                ) from exc
            raise LLMStructuredOutputError(
                f"Groq returned invalid JSON: {exc}",
                provider="groq",
            ) from exc

        if not isinstance(parsed_json, dict):
            raise LLMStructuredOutputError(
                f"Groq JSON output must be an object, got {type(parsed_json).__name__}.",
                provider="groq",
            )

        if response_schema is not None:
            orig_required = set(response_schema.get("required") or [])
            parsed_json = {
                k: v for k, v in parsed_json.items() if v is not None or k in orig_required
            }

        input_tokens, output_tokens, usage_extra = _extract_usage_metadata(response)
        metadata: dict[str, Any] = {
            "processing_mode": "cloud",
            "attempts": attempts,
            "retries": max(0, attempts - 1),
            **usage_extra,
        }
        provider_request_id = getattr(response, "id", None)
        if isinstance(provider_request_id, str) and provider_request_id:
            metadata["provider_request_id"] = provider_request_id

        return LLMResponse(
            content=content,
            provider="groq",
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
        """Lightweight metadata check via models.list combined with recent generation status."""
        probe_timeout = min(self.connect_timeout, 5.0)
        try:
            models_resp = await asyncio.wait_for(
                self._client.models.list(),
                timeout=probe_timeout,
            )
            model_ids = {
                getattr(item, "id", None) for item in (getattr(models_resp, "data", None) or [])
            }
            if self.model not in model_ids:
                return LLMHealthStatus(
                    available=False,
                    provider="groq",
                    model=self.model,
                    status="model_unavailable",
                    error=f"Configured Groq model '{self.model}' was not found.",
                    metadata={"processing_mode": "cloud", "metadata_available": False},
                )
            now = time.monotonic()
            gen_status = self._last_generation_status
            gen_age = now - self._last_generation_at
            if gen_status in ("model_restricted", "auth_error") and gen_age < 600.0:
                return LLMHealthStatus(
                    available=False,
                    provider="groq",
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
                    provider="groq",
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
                provider="groq",
                model=self.model,
                status="ready",
                metadata={
                    "processing_mode": "cloud",
                    "metadata_available": True,
                    "generation_status": reported_gen,
                },
            )
        except groq.APIStatusError as exc:
            code = getattr(exc, "status_code", None)
            if isinstance(exc, (groq.AuthenticationError, groq.PermissionDeniedError)) or code in (
                401,
                403,
            ):
                return LLMHealthStatus(
                    available=False,
                    provider="groq",
                    model=self.model,
                    status="auth_error",
                    error="Groq API key is invalid or unauthorized.",
                    metadata={"processing_mode": "cloud"},
                )
            if isinstance(exc, groq.NotFoundError) or code == 404:
                return LLMHealthStatus(
                    available=False,
                    provider="groq",
                    model=self.model,
                    status="model_unavailable",
                    error=f"Configured Groq model '{self.model}' was not found.",
                    metadata={"processing_mode": "cloud"},
                )
            if isinstance(exc, groq.RateLimitError) or code == 429:
                return LLMHealthStatus(
                    available=False,
                    provider="groq",
                    model=self.model,
                    status="rate_limited",
                    error="Groq API rate limit exceeded.",
                    metadata={"processing_mode": "cloud"},
                )
            return LLMHealthStatus(
                available=False,
                provider="groq",
                model=self.model,
                status="unavailable",
                error=f"Groq API error (HTTP {code or 'unknown'}).",
                metadata={"processing_mode": "cloud"},
            )
        except (groq.APITimeoutError, TimeoutError):
            return LLMHealthStatus(
                available=False,
                provider="groq",
                model=self.model,
                status="timeout",
                error="Timed out checking Groq model availability.",
                metadata={"processing_mode": "cloud"},
            )
        except Exception as exc:
            logger.warning("Groq health check failed: %s", type(exc).__name__)
            return LLMHealthStatus(
                available=False,
                provider="groq",
                model=self.model,
                status="unavailable",
                error=f"Groq availability check failed ({type(exc).__name__}).",
                metadata={"processing_mode": "cloud"},
            )

    async def close(self) -> None:
        """Release underlying groq AsyncGroq client resources."""
        if self._own_client and hasattr(self._client, "close"):
            await self._client.close()
