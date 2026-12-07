"""Concurrency-safe, in-process provider circuit breaker."""

import asyncio
import time
from collections.abc import Callable
from typing import Any

from app.llm.exceptions import (
    LLMModelUnavailableError,
    LLMProviderOverloadError,
    LLMProviderUnavailableError,
    LLMRateLimitError,
    LLMTimeoutError,
)
from app.llm.routing.contracts import CircuitState
from app.llm.routing.policy import classify_error_category, parse_duration_seconds


class CircuitBreaker:
    """In-process circuit breaker scoped to a configured (provider, model) pair.

    Limitations:
    - State is process-local (not shared across multiple backend workers).
    - State is reset when the backend process restarts.
    """

    def __init__(
        self,
        *,
        provider_name: str,
        model_name: str,
        failure_threshold: int = 3,
        initial_cooldown_seconds: float = 30.0,
        max_cooldown_seconds: float = 300.0,
        unknown_rate_limit_cooldown_seconds: float = 60.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.provider_name = provider_name
        self.model_name = model_name
        self.failure_threshold = max(1, failure_threshold)
        self.initial_cooldown_seconds = initial_cooldown_seconds
        self.max_cooldown_seconds = max(initial_cooldown_seconds, max_cooldown_seconds)
        self.unknown_rate_limit_cooldown_seconds = unknown_rate_limit_cooldown_seconds
        self._clock = clock

        self._lock = asyncio.Lock()
        self._state: CircuitState = CircuitState.CLOSED
        self._generation: int = 0
        self._consecutive_failures: int = 0
        self._open_count: int = 0
        self._opened_until: float = 0.0
        self._open_reason: str | None = None
        self._probe_in_flight: bool = False

    async def acquire_permission(self) -> tuple[bool, bool, int, dict[str, Any]]:
        """Check whether a generation attempt is permitted.

        Returns ``(allowed, is_half_open_probe, generation, snapshot)``.
        Lock is never held during network I/O.
        """
        async with self._lock:
            now = self._clock()
            if self._state == CircuitState.CLOSED:
                return True, False, self._generation, self._snapshot_locked(now)

            if self._state == CircuitState.OPEN:
                if now < self._opened_until:
                    return False, False, self._generation, self._snapshot_locked(now)
                self._state = CircuitState.HALF_OPEN
                self._generation += 1
                self._probe_in_flight = True
                return True, True, self._generation, self._snapshot_locked(now)

            # HALF_OPEN
            if self._probe_in_flight:
                return False, False, self._generation, self._snapshot_locked(now)
            self._probe_in_flight = True
            return True, True, self._generation, self._snapshot_locked(now)

    async def record_success(self, generation: int, is_probe: bool) -> None:
        """Record a successful provider generation."""
        async with self._lock:
            if generation != self._generation:
                return
            if is_probe:
                self._probe_in_flight = False
            self._state = CircuitState.CLOSED
            self._consecutive_failures = 0
            self._open_count = 0
            self._opened_until = 0.0
            self._open_reason = None
            if is_probe:
                self._generation += 1

    async def release_probe(self, generation: int) -> None:
        """Release half-open probe ownership on cancellation without mutating counters."""
        async with self._lock:
            if generation == self._generation and self._probe_in_flight:
                self._probe_in_flight = False

    async def record_failure(
        self,
        generation: int,
        is_probe: bool,
        exc: BaseException,
    ) -> None:
        """Record a failed provider attempt and update circuit state if availability-related."""
        async with self._lock:
            if generation != self._generation:
                return
            if is_probe:
                self._probe_in_flight = False

            if not self._is_availability_failure(exc):
                return

            now = self._clock()
            reason = classify_error_category(exc)

            if isinstance(exc, LLMRateLimitError):
                cooldown = self._compute_rate_limit_cooldown(exc)
                self._open_locked(now=now, cooldown=cooldown, reason=reason)
                return

            self._consecutive_failures += 1
            if is_probe or self._consecutive_failures >= self.failure_threshold:
                self._open_count += 1
                cooldown = min(
                    self.initial_cooldown_seconds * (2 ** max(0, self._open_count - 1)),
                    self.max_cooldown_seconds,
                )
                self._open_locked(now=now, cooldown=cooldown, reason=reason, increment_open=False)

    def _open_locked(
        self,
        *,
        now: float,
        cooldown: float,
        reason: str,
        increment_open: bool = True,
    ) -> None:
        if increment_open:
            self._open_count += 1
        self._state = CircuitState.OPEN
        self._generation += 1
        self._opened_until = now + max(1.0, cooldown)
        self._open_reason = reason
        self._probe_in_flight = False

    def _compute_rate_limit_cooldown(self, exc: LLMRateLimitError) -> float:
        meta = getattr(exc, "rate_limit_metadata", {}) or {}
        retry_after = getattr(exc, "retry_after_seconds", None)

        # Documented daily quota exhaustion takes precedence over short transient caps.
        if meta.get("remaining_requests_rpd") == 0 or meta.get("daily_exhausted"):
            reset_rpd = parse_duration_seconds(meta.get("reset_requests_rpd"))
            if reset_rpd is not None:
                return reset_rpd
            if isinstance(retry_after, (int, float)) and retry_after > 0:
                return float(retry_after)
            return self.max_cooldown_seconds

        if isinstance(retry_after, (int, float)) and retry_after > 0:
            return float(retry_after)

        reset_tpm = parse_duration_seconds(meta.get("reset_tokens_tpm"))
        if reset_tpm is not None:
            return reset_tpm

        return self.unknown_rate_limit_cooldown_seconds

    @staticmethod
    def _is_availability_failure(exc: BaseException) -> bool:
        return isinstance(
            exc,
            (
                LLMRateLimitError,
                LLMProviderOverloadError,
                LLMProviderUnavailableError,
                LLMTimeoutError,
                LLMModelUnavailableError,
            ),
        )

    def _snapshot_locked(self, now: float) -> dict[str, Any]:
        remaining = max(0.0, self._opened_until - now) if self._state == CircuitState.OPEN else 0.0
        return {
            "provider": self.provider_name,
            "model": self.model_name,
            "circuit_state": self._state.value,
            "consecutive_failures": self._consecutive_failures,
            "open_reason": self._open_reason,
            "cooldown_remaining_seconds": round(remaining, 1),
        }

    async def snapshot(self) -> dict[str, Any]:
        """Return a thread-safe diagnostic snapshot of current breaker state."""
        async with self._lock:
            return self._snapshot_locked(self._clock())
