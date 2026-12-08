"""Automatic primary-to-fallback LLM provider router."""

import asyncio
import logging
import time
from dataclasses import replace
from datetime import UTC, datetime

from app.llm.contracts import LLMHealthStatus, LLMProvider, LLMRequest, LLMResponse
from app.llm.exceptions import (
    LLMProviderUnavailableError,
    LLMTimeoutError,
)
from app.llm.routing.circuit_breaker import CircuitBreaker
from app.llm.routing.contracts import (
    CircuitState,
    ProviderAttemptRecord,
    RoutingContext,
    get_current_routing_context,
    new_attempt_id,
)
from app.llm.routing.policy import (
    classify_error_category,
    is_fallback_eligible,
    sanitize_failover_reason,
)

logger = logging.getLogger(__name__)


class FailoverLLMRouter(LLMProvider):
    """Routes analytical LLM requests from a primary cloud provider to a fallback provider."""

    def __init__(
        self,
        *,
        primary_provider: LLMProvider,
        fallback_provider: LLMProvider,
        primary_name: str,
        primary_model: str,
        fallback_name: str,
        fallback_model: str,
        primary_breaker: CircuitBreaker,
        fallback_breaker: CircuitBreaker,
    ) -> None:
        self.primary = primary_provider
        self.fallback = fallback_provider
        self.primary_name = primary_name
        self.primary_model = primary_model
        self.fallback_name = fallback_name
        self.fallback_model = fallback_model
        self.primary_breaker = primary_breaker
        self.fallback_breaker = fallback_breaker

    async def generate(self, request: LLMRequest) -> LLMResponse:
        """Execute generation with circuit checking, bounded failover, and attempt accounting."""
        ctx = get_current_routing_context()
        local_ctx = ctx is None
        if ctx is None:
            ctx = RoutingContext(
                request_id=request.correlation_id or new_attempt_id(),
            )

        op_id = ctx.next_operation_id()
        op_attempts = 0

        if len(ctx.attempts) >= ctx.max_workflow_attempts:
            raise LLMProviderUnavailableError(
                "Maximum workflow provider attempts exceeded.",
                provider=self.primary_name,
                fallback_eligible=False,
            )

        req_timeout = request.timeout_seconds or 120.0
        remaining = ctx.remaining_seconds(req_timeout)
        if remaining <= 0.5:
            raise LLMTimeoutError(
                "Insufficient remaining workflow deadline before LLM dispatch.",
                provider=self.primary_name,
                fallback_eligible=False,
            )

        # Workflow affinity: once switched to fallback, stay on fallback for this workflow.
        use_primary = ctx.preferred_provider != self.fallback_name

        if use_primary:
            allowed, is_probe, gen, snap = await self.primary_breaker.acquire_permission()
            if not allowed:
                ctx.circuit_bypasses += 1
                ctx.failover_occurred = True
                ctx.fallback_reason = snap.get("open_reason") or "circuit_open"
                ctx.preferred_provider = self.fallback_name
                await self._emit_failover_event(ctx)
            else:
                op_attempts += 1
                primary_req = replace(
                    request,
                    model=self.primary_model,
                    timeout_seconds=min(req_timeout, remaining),
                )
                try:
                    await ctx.notify_before_dispatch()
                    resp = await self._execute_single_attempt(
                        provider=self.primary,
                        provider_name=self.primary_name,
                        model_name=self.primary_model,
                        request=primary_req,
                        ctx=ctx,
                        op_id=op_id,
                    )
                    await self.primary_breaker.record_success(gen, is_probe)
                    return resp
                except asyncio.CancelledError:
                    await self.primary_breaker.release_probe(gen)
                    raise
                except Exception as exc:
                    await self.primary_breaker.record_failure(gen, is_probe, exc)
                    if not is_fallback_eligible(exc):
                        raise
                    if op_attempts >= ctx.max_attempts_per_operation:
                        raise
                    if len(ctx.attempts) >= ctx.max_workflow_attempts:
                        raise
                    rem_after = ctx.remaining_seconds(req_timeout)
                    if rem_after <= 1.0:
                        raise
                    ctx.failover_occurred = True
                    ctx.fallback_reason = sanitize_failover_reason(exc)
                    ctx.preferred_provider = self.fallback_name
                    await self._emit_failover_event(ctx)

        # Dispatch to fallback provider (no cyclic return to primary).
        if len(ctx.attempts) >= ctx.max_workflow_attempts:
            raise LLMProviderUnavailableError(
                "Maximum workflow provider attempts exceeded before fallback.",
                provider=self.fallback_name,
                fallback_eligible=False,
            )

        rem_fb = ctx.remaining_seconds(req_timeout)
        if rem_fb <= 0.5:
            raise LLMTimeoutError(
                "Insufficient remaining workflow deadline for backup provider.",
                provider=self.fallback_name,
                fallback_eligible=False,
            )

        fb_allowed, fb_probe, fb_gen, _ = await self.fallback_breaker.acquire_permission()
        if not fb_allowed:
            ctx.circuit_bypasses += 1
            raise LLMProviderUnavailableError(
                "All configured AI providers are temporarily unavailable.",
                provider=self.fallback_name,
                fallback_eligible=False,
            )

        fb_req = replace(
            request,
            model=self.fallback_model,
            timeout_seconds=min(req_timeout, rem_fb),
        )
        try:
            await ctx.notify_before_dispatch()
            resp = await self._execute_single_attempt(
                provider=self.fallback,
                provider_name=self.fallback_name,
                model_name=self.fallback_model,
                request=fb_req,
                ctx=ctx,
                op_id=op_id,
            )
            await self.fallback_breaker.record_success(fb_gen, fb_probe)
            ctx.preferred_provider = self.fallback_name
            meta = dict(resp.metadata)
            meta["failover_occurred"] = ctx.failover_occurred
            if ctx.fallback_reason:
                meta["fallback_reason"] = ctx.fallback_reason
            if local_ctx:
                meta["attempts"] = len(ctx.attempts)
            return replace(resp, metadata=meta)
        except asyncio.CancelledError:
            await self.fallback_breaker.release_probe(fb_gen)
            raise
        except Exception as fb_exc:
            await self.fallback_breaker.record_failure(fb_gen, fb_probe, fb_exc)
            raise

    async def _execute_single_attempt(
        self,
        *,
        provider: LLMProvider,
        provider_name: str,
        model_name: str,
        request: LLMRequest,
        ctx: RoutingContext,
        op_id: str,
    ) -> LLMResponse:
        seq = ctx.next_attempt_sequence()
        att_id = new_attempt_id()
        started_at = datetime.now(UTC)
        t0 = time.perf_counter()
        try:
            resp = await provider.generate(request)
            dur = (time.perf_counter() - t0) * 1000.0
            in_tok = resp.input_tokens
            out_tok = resp.output_tokens
            reas_tok = resp.metadata.get("reasoning_tokens")
            if not isinstance(reas_tok, int):
                reas_tok = resp.metadata.get("thinking_tokens")
            tot_tok = resp.metadata.get("total_tokens")
            if not isinstance(tot_tok, int) and (
                isinstance(in_tok, int) or isinstance(out_tok, int)
            ):
                tot_tok = (in_tok or 0) + (out_tok or 0)

            ctx.record_attempt(
                ProviderAttemptRecord(
                    request_id=ctx.request_id,
                    workflow_id=ctx.workflow_id,
                    operation_id=op_id,
                    attempt_id=att_id,
                    stage=ctx.stage,
                    provider=provider_name,
                    model=model_name,
                    sequence_number=seq,
                    started_at=started_at,
                    duration_ms=round(dur, 2),
                    outcome="success",
                    input_tokens=in_tok,
                    output_tokens=out_tok,
                    reasoning_tokens=reas_tok if isinstance(reas_tok, int) else None,
                    total_tokens=tot_tok if isinstance(tot_tok, int) else None,
                    usage_available=(in_tok is not None or out_tok is not None),
                )
            )
            return resp
        except asyncio.CancelledError:
            dur = (time.perf_counter() - t0) * 1000.0
            ctx.record_attempt(
                ProviderAttemptRecord(
                    request_id=ctx.request_id,
                    workflow_id=ctx.workflow_id,
                    operation_id=op_id,
                    attempt_id=att_id,
                    stage=ctx.stage,
                    provider=provider_name,
                    model=model_name,
                    sequence_number=seq,
                    started_at=started_at,
                    duration_ms=round(dur, 2),
                    outcome="cancelled",
                    error_category="cancelled",
                    fallback_eligible=False,
                    cancelled=True,
                )
            )
            raise
        except Exception as exc:
            dur = (time.perf_counter() - t0) * 1000.0
            eligible = is_fallback_eligible(exc)
            ctx.record_attempt(
                ProviderAttemptRecord(
                    request_id=ctx.request_id,
                    workflow_id=ctx.workflow_id,
                    operation_id=op_id,
                    attempt_id=att_id,
                    stage=ctx.stage,
                    provider=provider_name,
                    model=model_name,
                    sequence_number=seq,
                    started_at=started_at,
                    duration_ms=round(dur, 2),
                    outcome="failed",
                    error_category=classify_error_category(exc),
                    fallback_eligible=eligible,
                    fallback_reason=sanitize_failover_reason(exc) if eligible else None,
                    retry_after_seconds=getattr(exc, "retry_after_seconds", None),
                )
            )
            raise

    async def _emit_failover_event(self, ctx: RoutingContext) -> None:
        cb = ctx.on_failover_event
        if cb is None:
            return
        payload = {
            "stage": "routing",
            "stage_name": "Switching to backup AI provider",
            "message": (
                "The primary AI provider is temporarily unavailable. "
                "Continuing with the backup provider."
            ),
            "fallback_provider": self.fallback_name,
            "fallback_reason": ctx.fallback_reason,
        }
        try:
            res = cb(payload)
            if asyncio.iscoroutine(res):
                await res
        except Exception:
            logger.debug("Failover event callback failed", exc_info=True)

    async def health_check(self) -> LLMHealthStatus:
        """Probe primary and fallback metadata + circuit states without sending generation calls."""
        p_health, f_health, p_snap, f_snap = await asyncio.gather(
            self.primary.health_check(),
            self.fallback.health_check(),
            self.primary_breaker.snapshot(),
            self.fallback_breaker.snapshot(),
        )

        p_open = p_snap["circuit_state"] == CircuitState.OPEN.value
        f_open = f_snap["circuit_state"] == CircuitState.OPEN.value
        p_usable = p_health.available and not p_open
        f_usable = f_health.available and not f_open

        if p_usable:
            availability = "available"
            overall_status = "ready"
            available = True
            err = None
        elif f_usable:
            availability = "degraded"
            overall_status = "degraded"
            available = True
            err = None
        else:
            availability = "unavailable"
            overall_status = "unavailable"
            available = False
            err = "All configured AI providers are temporarily unavailable."

        primary_info = {
            "provider": self.primary_name,
            "model": self.primary_model,
            "available": p_health.available,
            "status": p_health.status,
            "circuit_state": p_snap["circuit_state"],
            "generation_status": p_health.metadata.get("generation_status", "unverified"),
        }
        fallback_info = {
            "provider": self.fallback_name,
            "model": self.fallback_model,
            "available": f_health.available,
            "status": f_health.status,
            "circuit_state": f_snap["circuit_state"],
            "generation_status": f_health.metadata.get("generation_status", "unverified"),
        }

        return LLMHealthStatus(
            available=available,
            provider=self.primary_name,
            model=self.primary_model,
            status=overall_status,
            error=err,
            metadata={
                "processing_mode": "cloud",
                "routing_mode": "automatic",
                "availability": availability,
                "primary": primary_info,
                "fallback": fallback_info,
            },
        )

    async def close(self) -> None:
        """Close both primary and fallback provider clients."""
        try:
            await self.primary.close()
        finally:
            await self.fallback.close()
