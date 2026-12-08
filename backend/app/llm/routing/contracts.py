"""Contracts for provider routing, circuit state, attempt accounting, and provenance."""

import asyncio
import uuid
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field


class CircuitState(StrEnum):
    """In-process provider circuit breaker state."""

    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


class ProviderAttemptRecord(BaseModel):
    """Structured accounting record for a single actual provider generation attempt."""

    request_id: str
    workflow_id: str
    operation_id: str
    attempt_id: str
    stage: str
    provider: str
    model: str
    sequence_number: int
    started_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    duration_ms: float = 0.0
    outcome: str  # "success" | "failed" | "cancelled"
    error_category: str | None = None
    fallback_eligible: bool | None = None
    fallback_reason: str | None = None
    retry_after_seconds: float | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    reasoning_tokens: int | None = None
    total_tokens: int | None = None
    usage_available: bool = False
    cancelled: bool = False


class ProviderProvenance(BaseModel):
    """End-to-end provider provenance for single-provider or mixed-provider workflows."""

    configured_primary_provider: str
    configured_primary_model: str
    planning_provider: str | None = None
    planning_model: str | None = None
    interpretation_provider: str | None = None
    interpretation_model: str | None = None
    interpretation_deterministic: bool = False
    failover_occurred: bool = False
    fallback_reason: str | None = None
    actual_attempts: int = 0
    logical_calls: int = 0
    circuit_bypasses: int = 0
    total_input_tokens: int | None = None
    total_output_tokens: int | None = None
    total_reasoning_tokens: int | None = None
    total_tokens: int | None = None
    attempts: list[ProviderAttemptRecord] = Field(default_factory=list)


class RoutingContext:
    """Request-local routing, affinity, deadline, and attempt accounting state."""

    def __init__(
        self,
        *,
        request_id: str,
        workflow_id: str | None = None,
        remaining_deadline_fn: Callable[[], float] | None = None,
        max_attempts_per_operation: int = 2,
        max_workflow_attempts: int = 8,
        on_failover_event: Callable[[dict[str, Any]], Any] | None = None,
        on_before_dispatch: Callable[[], Awaitable[None]] | None = None,
        user_id: uuid.UUID | None = None,
        user_quota_reservation_id: uuid.UUID | None = None,
        budget_service: Any | None = None,
        budget_session_factory: Any | None = None,
        budget_settings: Any | None = None,
    ) -> None:
        self.request_id = request_id
        self.workflow_id = workflow_id or request_id
        self.stage: str = "general"
        self.preferred_provider: str | None = None
        self.remaining_deadline_fn = remaining_deadline_fn
        self.max_attempts_per_operation = max_attempts_per_operation
        self.max_workflow_attempts = max_workflow_attempts
        self.on_failover_event = on_failover_event
        self.on_before_dispatch = on_before_dispatch
        self.user_id = user_id
        self.user_quota_reservation_id = user_quota_reservation_id
        self.budget_service = budget_service
        self.budget_session_factory = budget_session_factory
        self.budget_settings = budget_settings
        self.dispatch_charged: bool = False
        self._dispatch_lock = asyncio.Lock()
        self.attempts: list[ProviderAttemptRecord] = []
        self.budget_denials: list[dict[str, Any]] = []
        self.logical_calls: int = 0
        self.circuit_bypasses: int = 0
        self.failover_occurred: bool = False
        self.fallback_reason: str | None = None

    def next_operation_id(self) -> str:
        self.logical_calls += 1
        return f"{self.workflow_id}:op-{self.logical_calls}"

    def next_attempt_sequence(self) -> int:
        return len(self.attempts) + 1

    def remaining_seconds(self, fallback_timeout: float) -> float:
        if self.remaining_deadline_fn is None:
            return fallback_timeout
        return max(0.0, self.remaining_deadline_fn())

    def record_attempt(self, record: ProviderAttemptRecord) -> None:
        self.attempts.append(record)

    async def notify_before_dispatch(self) -> None:
        """Invoke first-dispatch quota charge callback at most once per workflow."""
        await self.authorize_and_charge_dispatch(provider_reservation=None)

    async def authorize_and_charge_dispatch(
        self,
        *,
        provider_reservation: Any | None,
    ) -> None:
        """Coordinate global provider dispatch authorization and first-dispatch user charge."""
        async with self._dispatch_lock:
            needs_user_charge = not self.dispatch_charged
            if self.budget_service is not None and self.budget_session_factory is not None:
                if provider_reservation is not None or (
                    needs_user_charge and self.user_quota_reservation_id is not None
                ):
                    await self.budget_service.authorize_dispatch_and_charge_user(
                        self.budget_session_factory,
                        provider_reservation=provider_reservation,
                        user_id=self.user_id,
                        user_quota_reservation_id=(
                            self.user_quota_reservation_id if needs_user_charge else None
                        ),
                    )
                    self.dispatch_charged = True
                    return
            if needs_user_charge:
                if self.on_before_dispatch is not None:
                    await self.on_before_dispatch()
                self.dispatch_charged = True

    def build_provenance(
        self,
        *,
        configured_primary_provider: str,
        configured_primary_model: str,
        interpretation_deterministic: bool = False,
    ) -> ProviderProvenance:
        planning_provider: str | None = None
        planning_model: str | None = None
        interpretation_provider: str | None = None
        interpretation_model: str | None = None

        for att in self.attempts:
            if att.outcome != "success":
                continue
            if att.stage in ("planning", "correction"):
                planning_provider = att.provider
                planning_model = att.model
            elif att.stage == "interpretation":
                interpretation_provider = att.provider
                interpretation_model = att.model

        in_vals = [a.input_tokens for a in self.attempts if isinstance(a.input_tokens, int)]
        out_vals = [a.output_tokens for a in self.attempts if isinstance(a.output_tokens, int)]
        reas_vals = [
            a.reasoning_tokens for a in self.attempts if isinstance(a.reasoning_tokens, int)
        ]
        tot_vals = [a.total_tokens for a in self.attempts if isinstance(a.total_tokens, int)]

        return ProviderProvenance(
            configured_primary_provider=configured_primary_provider,
            configured_primary_model=configured_primary_model,
            planning_provider=planning_provider,
            planning_model=planning_model,
            interpretation_provider=interpretation_provider,
            interpretation_model=interpretation_model,
            interpretation_deterministic=interpretation_deterministic,
            failover_occurred=self.failover_occurred,
            fallback_reason=self.fallback_reason,
            actual_attempts=len(self.attempts),
            logical_calls=self.logical_calls,
            circuit_bypasses=self.circuit_bypasses,
            total_input_tokens=sum(in_vals) if in_vals else None,
            total_output_tokens=sum(out_vals) if out_vals else None,
            total_reasoning_tokens=sum(reas_vals) if reas_vals else None,
            total_tokens=sum(tot_vals) if tot_vals else None,
            attempts=list(self.attempts),
        )


_routing_context_var: ContextVar[RoutingContext | None] = ContextVar(
    "analytiq_routing_context", default=None
)


def get_current_routing_context() -> RoutingContext | None:
    """Return the active request-local RoutingContext, if any."""
    return _routing_context_var.get()


@contextmanager
def routing_context_scope(ctx: RoutingContext) -> Iterator[RoutingContext]:
    """Bind a request-local RoutingContext for the duration of a workflow."""
    token = _routing_context_var.set(ctx)
    try:
        yield ctx
    finally:
        _routing_context_var.reset(token)


def new_attempt_id() -> str:
    """Generate a unique identifier for a single provider attempt."""
    return str(uuid.uuid4())
