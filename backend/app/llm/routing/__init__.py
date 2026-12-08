"""Automatic cloud provider routing, circuit breakers, and attempt accounting."""

from app.llm.routing.circuit_breaker import CircuitBreaker
from app.llm.routing.contracts import (
    CircuitState,
    ProviderAttemptRecord,
    ProviderProvenance,
    RoutingContext,
    get_current_routing_context,
    routing_context_scope,
)
from app.llm.routing.dispatch_guard import DispatchGuardLLMProvider
from app.llm.routing.policy import (
    classify_error_category,
    is_fallback_eligible,
    parse_duration_seconds,
    sanitize_failover_reason,
)
from app.llm.routing.router import FailoverLLMRouter

__all__ = [
    "CircuitBreaker",
    "CircuitState",
    "DispatchGuardLLMProvider",
    "FailoverLLMRouter",
    "ProviderAttemptRecord",
    "ProviderProvenance",
    "RoutingContext",
    "classify_error_category",
    "get_current_routing_context",
    "is_fallback_eligible",
    "parse_duration_seconds",
    "routing_context_scope",
    "sanitize_failover_reason",
]
