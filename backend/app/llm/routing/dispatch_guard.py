"""Dispatch-guard wrapper ensuring single-provider calls honor RoutingContext dispatch hooks."""

from app.llm.contracts import LLMHealthStatus, LLMProvider, LLMRequest, LLMResponse
from app.llm.routing.contracts import get_current_routing_context


class DispatchGuardLLMProvider(LLMProvider):
    """Thin wrapper around a single LLMProvider invoking RoutingContext.notify_before_dispatch."""

    def __init__(self, inner: LLMProvider) -> None:
        self.inner = inner

    async def generate(self, request: LLMRequest) -> LLMResponse:
        ctx = get_current_routing_context()
        if ctx is not None:
            await ctx.notify_before_dispatch()
        return await self.inner.generate(request)

    async def health_check(self) -> LLMHealthStatus:
        return await self.inner.health_check()

    async def close(self) -> None:
        await self.inner.close()
