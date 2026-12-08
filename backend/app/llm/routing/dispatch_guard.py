"""Dispatch-guard wrapper ensuring single-provider calls honor budget & quota hooks."""

import asyncio
from typing import Any

from app.llm.contracts import LLMHealthStatus, LLMProvider, LLMRequest, LLMResponse
from app.llm.routing.contracts import get_current_routing_context, new_attempt_id
from app.llm.routing.policy import classify_error_category


class DispatchGuardLLMProvider(LLMProvider):
    """Thin wrapper around a single LLMProvider coordinating budgets & user quota dispatch."""

    def __init__(self, inner: LLMProvider, provider_name: str | None = None) -> None:
        self.inner = inner
        self.provider_name = provider_name or inner.__class__.__name__.lower().replace(
            "provider", ""
        )

    async def generate(self, request: LLMRequest) -> LLMResponse:
        ctx = get_current_routing_context()
        if ctx is None:
            return await self.inner.generate(request)

        op_id = ctx.next_operation_id()
        attempt_id = new_attempt_id()
        attempt_number = ctx.next_attempt_sequence()
        p_res: Any | None = None

        if ctx.budget_service is not None and ctx.budget_session_factory is not None:
            p_res = await ctx.budget_service.reserve_attempt(
                ctx.budget_session_factory,
                provider_name=self.provider_name,
                model_name=request.model,
                request=request,
                workflow_request_id=ctx.request_id,
                operation_id=op_id,
                attempt_id=attempt_id,
                attempt_number=attempt_number,
                stage=ctx.stage,
                settings=ctx.budget_settings,
            )

        try:
            await ctx.authorize_and_charge_dispatch(provider_reservation=p_res)
        except BaseException:
            if ctx.budget_service is not None and ctx.budget_session_factory is not None:
                await ctx.budget_service.release_reservation_if_unspent(
                    ctx.budget_session_factory,
                    reservation=p_res,
                    reason="dispatch_blocked",
                )
            raise

        try:
            resp = await self.inner.generate(request)
            if ctx.budget_service is not None and ctx.budget_session_factory is not None:
                await ctx.budget_service.reconcile_attempt(
                    ctx.budget_session_factory,
                    reservation=p_res,
                    outcome="success",
                    response=resp,
                    settings=ctx.budget_settings,
                )
            return resp
        except asyncio.CancelledError:
            if ctx.budget_service is not None and ctx.budget_session_factory is not None:
                await ctx.budget_service.reconcile_attempt(
                    ctx.budget_session_factory,
                    reservation=p_res,
                    outcome="cancelled",
                    error_category="cancelled",
                    settings=ctx.budget_settings,
                )
            raise
        except Exception as exc:
            if ctx.budget_service is not None and ctx.budget_session_factory is not None:
                await ctx.budget_service.reconcile_attempt(
                    ctx.budget_session_factory,
                    reservation=p_res,
                    outcome="failed",
                    error_category=classify_error_category(exc),
                    settings=ctx.budget_settings,
                )
            raise

    async def health_check(self) -> LLMHealthStatus:
        return await self.inner.health_check()

    async def close(self) -> None:
        await self.inner.close()
