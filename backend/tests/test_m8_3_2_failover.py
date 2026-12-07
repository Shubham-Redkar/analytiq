"""M8.3.2 Automatic Provider Failover, Circuit Breaker, Provenance & Accounting Tests."""

import asyncio
import json
import uuid
from pathlib import Path
from typing import Any

import duckdb
import pytest
from app.analysis.contracts import ColumnContext, DatasetAnalyticalContext
from app.analysis.planner import AnalyticalPlanner
from app.analysis.query_executor import RestrictedQueryExecutor
from app.analysis.sql_validator import SQLSecurityValidator
from app.core.config import Settings
from app.llm import (
    ChatMessage,
    CircuitBreaker,
    CircuitState,
    FailoverLLMRouter,
    LLMAuthenticationError,
    LLMContextLimitExceededError,
    LLMHealthStatus,
    LLMProvider,
    LLMProviderOverloadError,
    LLMProviderUnavailableError,
    LLMRateLimitError,
    LLMRequest,
    LLMResponse,
    LLMStructuredOutputError,
    LLMTimeoutError,
    MessageRole,
    create_llm_provider,
)
from app.llm.providers.groq import adapt_schema_for_groq
from app.llm.routing import RoutingContext, routing_context_scope
from app.models.dataset import Dataset
from app.orchestration.agents.clarification import ClarificationAgent
from app.orchestration.agents.interpreter import ResultInterpreterAgent
from app.orchestration.agents.supervisor import SupervisorAgent
from app.orchestration.budgets import WorkflowBudgetTracker
from app.orchestration.contracts import OrchestrationStatus
from app.orchestration.graph import build_analytical_workflow_graph
from app.orchestration.tracing import WorkflowTracer
from app.verification.service import EvidenceVerificationService
from httpx import AsyncClient


class _FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class _ScriptedProvider(LLMProvider):
    def __init__(self, name: str, model: str, handler: Any, *, healthy: bool = True) -> None:
        self.name = name
        self.model = model
        self._handler = handler
        self._healthy = healthy
        self.calls: list[LLMRequest] = []
        self.closed = False

    async def generate(self, request: LLMRequest) -> LLMResponse:
        self.calls.append(request)
        return await self._handler(request)

    async def health_check(self) -> LLMHealthStatus:
        return LLMHealthStatus(
            available=self._healthy,
            provider=self.name,
            model=self.model,
            status="ready" if self._healthy else "unavailable",
            metadata={"processing_mode": "cloud", "generation_status": "verified"},
        )

    async def close(self) -> None:
        self.closed = True


def _make_req(prompt: str = "Count rows") -> LLMRequest:
    return LLMRequest(
        messages=[ChatMessage(role=MessageRole.USER, content=prompt)],
        model="gemini-3.5-flash-lite",
        timeout_seconds=30.0,
    )


def _make_resp(provider: str, model: str, content: str = '{"ok": true}') -> LLMResponse:
    return LLMResponse(
        content=content,
        provider=provider,
        model=model,
        input_tokens=100,
        output_tokens=40,
        finish_reason="STOP",
        structured_data=json.loads(content),
        metadata={"processing_mode": "cloud", "total_tokens": 140, "reasoning_tokens": 10},
    )


# ---------------------------------------------------------------------------
# L.1 Configuration & Factory Tests
# ---------------------------------------------------------------------------


def test_failover_configuration_validation() -> None:
    # Disabled failover does not require fallback key
    s_disabled = Settings(
        _env_file=None,  # type: ignore[call-arg]
        llm_provider="gemini",
        llm_model="gemini-3.5-flash-lite",
        gemini_api_key="gm-key",
        llm_failover_enabled=False,
    )
    assert s_disabled.llm_failover_enabled is False

    # Valid Gemini -> Groq configuration
    s_valid = Settings(
        _env_file=None,  # type: ignore[call-arg]
        llm_provider="gemini",
        llm_model="gemini-3.5-flash-lite",
        gemini_api_key="gm-key",
        llm_failover_enabled=True,
        llm_fallback_provider="groq",
        llm_fallback_model="openai/gpt-oss-20b",
        groq_api_key="gsk-key",
    )
    assert s_valid.llm_failover_enabled is True
    router = create_llm_provider(s_valid)
    assert isinstance(router, FailoverLLMRouter)
    assert router.primary._client is not None  # type: ignore[attr-defined]
    assert router.fallback._client.max_retries == 0  # type: ignore[attr-defined]

    # Missing fallback key
    with pytest.raises(ValueError, match="GROQ_API_KEY is required"):
        Settings(
            _env_file=None,  # type: ignore[call-arg]
            llm_provider="gemini",
            llm_model="gemini-3.5-flash-lite",
            gemini_api_key="gm-key",
            llm_failover_enabled=True,
            llm_fallback_provider="groq",
            llm_fallback_model="openai/gpt-oss-20b",
        )

    # Identical primary and fallback (cyclic)
    with pytest.raises(ValueError, match="must differ"):
        Settings(
            _env_file=None,  # type: ignore[call-arg]
            llm_provider="gemini",
            llm_model="gemini-3.5-flash-lite",
            gemini_api_key="gm-key",
            llm_failover_enabled=True,
            llm_fallback_provider="gemini",
            llm_fallback_model="gemini-3.5-flash-lite",
        )

    # Local Ollama cannot enable cloud failover
    with pytest.raises(ValueError, match="ollama"):
        Settings(
            _env_file=None,  # type: ignore[call-arg]
            llm_provider="ollama",
            llm_model="qwen2.5:7b",
            llm_failover_enabled=True,
            llm_fallback_provider="groq",
            llm_fallback_model="openai/gpt-oss-20b",
            groq_api_key="gsk-key",
        )

    # Production rejects mock fallback
    with pytest.raises(ValueError, match="cannot be 'mock' in production"):
        Settings(
            _env_file=None,  # type: ignore[call-arg]
            environment="production",
            debug=False,
            postgres_password="pw",
            cookie_secure=True,
            llm_provider="gemini",
            llm_model="gemini-3.5-flash-lite",
            gemini_api_key="gm-key",
            llm_failover_enabled=True,
            llm_fallback_provider="mock",
            llm_fallback_model="mock-model",
        )


# ---------------------------------------------------------------------------
# L.2 Routing & Error Eligibility Tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_router_failover_eligible_vs_non_eligible_errors() -> None:
    async def ok_groq(_req: LLMRequest) -> LLMResponse:
        return _make_resp("groq", "openai/gpt-oss-20b")

    # 1. Quota exhaustion on Gemini -> fails over to Groq
    async def quota_gemini(_req: LLMRequest) -> LLMResponse:
        raise LLMRateLimitError(
            "daily quota",
            provider="gemini",
            fallback_eligible=True,
            rate_limit_metadata={"daily_exhausted": True},
        )

    p = _ScriptedProvider("gemini", "gemini-3.5-flash-lite", quota_gemini)
    f = _ScriptedProvider("groq", "openai/gpt-oss-20b", ok_groq)
    pb = CircuitBreaker(provider_name="gemini", model_name="gemini-3.5-flash-lite")
    fb = CircuitBreaker(provider_name="groq", model_name="openai/gpt-oss-20b")
    router = FailoverLLMRouter(
        primary_provider=p,
        fallback_provider=f,
        primary_name="gemini",
        primary_model="gemini-3.5-flash-lite",
        fallback_name="groq",
        fallback_model="openai/gpt-oss-20b",
        primary_breaker=pb,
        fallback_breaker=fb,
    )

    resp = await router.generate(_make_req())
    assert resp.provider == "groq"
    assert resp.metadata["failover_occurred"] is True
    assert len(p.calls) == 1
    assert len(f.calls) == 1
    assert (await pb.snapshot())["circuit_state"] == CircuitState.OPEN.value

    # 2. Subsequent call bypasses OPEN Gemini circuit with 0 Gemini attempts
    resp2 = await router.generate(_make_req())
    assert resp2.provider == "groq"
    assert len(p.calls) == 1  # Still 1!
    assert len(f.calls) == 2

    # 3. Non-eligible errors (auth, context limit, structured output) do NOT trigger failover
    for err in (
        LLMAuthenticationError("bad key", provider="gemini", fallback_eligible=False),
        LLMContextLimitExceededError("too long", provider="gemini", fallback_eligible=False),
        LLMStructuredOutputError("bad json", provider="gemini", fallback_eligible=False),
    ):
        p_ne = _ScriptedProvider(
            "gemini",
            "gemini-3.5-flash-lite",
            lambda _r, e=err: (_ for _ in ()).throw(e),
        )
        f_ne = _ScriptedProvider("groq", "openai/gpt-oss-20b", ok_groq)
        r_ne = FailoverLLMRouter(
            primary_provider=p_ne,
            fallback_provider=f_ne,
            primary_name="gemini",
            primary_model="gemini-3.5-flash-lite",
            fallback_name="groq",
            fallback_model="openai/gpt-oss-20b",
            primary_breaker=CircuitBreaker(
                provider_name="gemini", model_name="gemini-3.5-flash-lite"
            ),
            fallback_breaker=CircuitBreaker(provider_name="groq", model_name="openai/gpt-oss-20b"),
        )
        with pytest.raises(type(err)):
            await r_ne.generate(_make_req())
        assert len(f_ne.calls) == 0


# ---------------------------------------------------------------------------
# L.3 Circuit Breaker Concurrency, Half-Open & Cooldown Tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_circuit_breaker_lifecycle_half_open_and_stale_generation() -> None:
    clock = _FakeClock(1000.0)
    cb = CircuitBreaker(
        provider_name="gemini",
        model_name="gemini-3.5-flash-lite",
        failure_threshold=2,
        initial_cooldown_seconds=30.0,
        max_cooldown_seconds=300.0,
        clock=clock,
    )

    # First transient failure stays CLOSED
    allowed1, probe1, gen1, _ = await cb.acquire_permission()
    assert allowed1 and not probe1
    await cb.record_failure(gen1, probe1, LLMProviderOverloadError("503", provider="gemini"))
    assert (await cb.snapshot())["circuit_state"] == CircuitState.CLOSED.value

    # Second transient failure opens circuit for 30s
    allowed2, probe2, gen2, _ = await cb.acquire_permission()
    assert allowed2 and not probe2
    await cb.record_failure(gen2, probe2, LLMProviderUnavailableError("net", provider="gemini"))
    snap = await cb.snapshot()
    assert snap["circuit_state"] == CircuitState.OPEN.value
    assert snap["cooldown_remaining_seconds"] == 30.0

    # Stale completion from gen1 cannot close the OPEN circuit
    await cb.record_success(gen1, False)
    assert (await cb.snapshot())["circuit_state"] == CircuitState.OPEN.value

    # Advance clock past cooldown -> HALF_OPEN allows exactly ONE concurrent probe
    clock.advance(31.0)
    a_p1, is_p1, p_gen1, _ = await cb.acquire_permission()
    a_p2, is_p2, _, _ = await cb.acquire_permission()
    assert a_p1 is True and is_p1 is True
    assert a_p2 is False and is_p2 is False

    # Cancelling probe releases ownership cleanly without opening circuit
    await cb.release_probe(p_gen1)
    a_p3, is_p3, p_gen3, _ = await cb.acquire_permission()
    assert a_p3 is True and is_p3 is True

    # Successful probe closes circuit
    await cb.record_success(p_gen3, is_p3)
    assert (await cb.snapshot())["circuit_state"] == CircuitState.CLOSED.value

    # Daily quota reset duration takes precedence over max_cooldown_seconds (300s)
    _a_q, p_q, g_q, _ = await cb.acquire_permission()
    await cb.record_failure(
        g_q,
        p_q,
        LLMRateLimitError(
            "daily limit",
            provider="groq",
            rate_limit_metadata={"remaining_requests_rpd": 0, "reset_requests_rpd": "12h0m0s"},
        ),
    )
    snap_daily = await cb.snapshot()
    assert snap_daily["circuit_state"] == CircuitState.OPEN.value
    assert snap_daily["cooldown_remaining_seconds"] == 43200.0


# ---------------------------------------------------------------------------
# L.4 Cancellation & Deadline Tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cancellation_never_triggers_failover_and_deadline_is_shared() -> None:
    async def slow_primary(_req: LLMRequest) -> LLMResponse:
        await asyncio.sleep(5.0)
        return _make_resp("gemini", "gemini-3.5-flash-lite")

    async def ok_fallback(_req: LLMRequest) -> LLMResponse:
        return _make_resp("groq", "openai/gpt-oss-20b")

    p = _ScriptedProvider("gemini", "gemini-3.5-flash-lite", slow_primary)
    f = _ScriptedProvider("groq", "openai/gpt-oss-20b", ok_fallback)
    router = FailoverLLMRouter(
        primary_provider=p,
        fallback_provider=f,
        primary_name="gemini",
        primary_model="gemini-3.5-flash-lite",
        fallback_name="groq",
        fallback_model="openai/gpt-oss-20b",
        primary_breaker=CircuitBreaker(provider_name="gemini", model_name="gemini-3.5-flash-lite"),
        fallback_breaker=CircuitBreaker(provider_name="groq", model_name="openai/gpt-oss-20b"),
    )

    task = asyncio.create_task(router.generate(_make_req()))
    await asyncio.sleep(0.03)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert len(f.calls) == 0

    # Insufficient remaining deadline aborts before dispatch
    ctx = RoutingContext(request_id="req-dl", remaining_deadline_fn=lambda: 0.2)
    with routing_context_scope(ctx):
        with pytest.raises(LLMTimeoutError):
            await router.generate(_make_req())


# ---------------------------------------------------------------------------
# L.5–L.6 Workflow Preservation, Mixed Provenance & Status Endpoint Tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_interpretation_stage_failover_preserves_sql_and_mixed_provenance(
    tmp_path: Any,
) -> None:
    parquet_path = tmp_path / "orders.parquet"
    conn = duckdb.connect()
    conn.execute(
        "CREATE TABLE orders AS SELECT * FROM "
        "(VALUES ('North', 100), ('South', 250)) AS t(region, revenue)"
    )
    conn.execute(f"COPY orders TO '{parquet_path}' (FORMAT PARQUET)")
    conn.close()

    plan_json = json.dumps(
        {
            "status": "ready",
            "intent": "Total revenue by region",
            "operation": "grouped_aggregation",
            "referenced_columns": ["region", "revenue"],
            "sql": (
                'SELECT "region", SUM("revenue") AS total_revenue '
                'FROM dataset GROUP BY "region" ORDER BY total_revenue DESC'
            ),
            "assumptions": [],
        }
    )
    interp_json = json.dumps(
        {
            "summary": "South leads with 250 total revenue, followed by North with 100.",
            "key_findings": ["South total_revenue is 250", "North total_revenue is 100"],
            "data_points": {"South": 250, "North": 100},
            "claims": [],
        }
    )

    gemini_calls = 0

    async def gemini_handler(_req: LLMRequest) -> LLMResponse:
        nonlocal gemini_calls
        gemini_calls += 1
        if gemini_calls == 1:
            return _make_resp("gemini", "gemini-3.5-flash-lite", plan_json)
        raise LLMRateLimitError("Gemini quota exhausted", provider="gemini", fallback_eligible=True)

    async def groq_handler(_req: LLMRequest) -> LLMResponse:
        return _make_resp("groq", "openai/gpt-oss-20b", interp_json)

    p = _ScriptedProvider("gemini", "gemini-3.5-flash-lite", gemini_handler)
    f = _ScriptedProvider("groq", "openai/gpt-oss-20b", groq_handler)
    router = FailoverLLMRouter(
        primary_provider=p,
        fallback_provider=f,
        primary_name="gemini",
        primary_model="gemini-3.5-flash-lite",
        fallback_name="groq",
        fallback_model="openai/gpt-oss-20b",
        primary_breaker=CircuitBreaker(provider_name="gemini", model_name="gemini-3.5-flash-lite"),
        fallback_breaker=CircuitBreaker(provider_name="groq", model_name="openai/gpt-oss-20b"),
    )

    cfg = Settings(
        _env_file=None,  # type: ignore[call-arg]
        llm_provider="gemini",
        llm_model="gemini-3.5-flash-lite",
        gemini_api_key="gm-key",
    )
    ctx = DatasetAnalyticalContext(
        dataset_name="Orders",
        row_count=2,
        column_count=2,
        columns=[
            ColumnContext(name="region", logical_type="categorical", physical_type="VARCHAR"),
            ColumnContext(name="revenue", logical_type="numeric", physical_type="BIGINT"),
        ],
    )
    executor = RestrictedQueryExecutor()
    budget = WorkflowBudgetTracker(settings=cfg)
    tracer = WorkflowTracer()
    graph = build_analytical_workflow_graph(
        llm_provider=router,
        settings=cfg,
        supervisor=SupervisorAgent(provider=router, model="gemini-3.5-flash-lite"),
        clarification_agent=ClarificationAgent(),
        planner=AnalyticalPlanner(provider=router, model="gemini-3.5-flash-lite"),
        validator=SQLSecurityValidator(),
        executor=executor,
        interpreter=ResultInterpreterAgent(provider=router, model="gemini-3.5-flash-lite"),
        verifier=EvidenceVerificationService(),
        tracer=tracer,
        budget=budget,
    )

    rc = RoutingContext(
        request_id="req-mixed-1",
        workflow_id="req-mixed-1",
        remaining_deadline_fn=lambda: budget.remaining_seconds,
    )
    with routing_context_scope(rc):
        res = await graph.ainvoke(
            {
                "question": "What is total revenue by region?",
                "dataset_id": "00000000-0000-0000-0000-000000000001",
                "dataset_parquet_path": str(parquet_path),
                "dataset_context": ctx,
                "step_count": 0,
                "llm_call_count": 0,
                "correction_count": 0,
                "trace_events": [],
            }
        )

    assert res["status"] == OrchestrationStatus.COMPLETED
    executor_events = [e for e in res["trace_events"] if e.node == "executor"]
    assert len(executor_events) == 1  # SQL was executed ONCE, not re-run after failover!
    assert len(p.calls) == 2
    assert len(f.calls) == 1
    prov = rc.build_provenance(
        configured_primary_provider="gemini",
        configured_primary_model="gemini-3.5-flash-lite",
        interpretation_deterministic=bool(res["interpretation"].is_fallback),
    )
    assert prov.planning_provider == "gemini"
    assert prov.interpretation_provider == "groq"
    assert prov.failover_occurred is True
    assert prov.actual_attempts == 3
    assert prov.logical_calls == 2


@pytest.mark.asyncio
async def test_status_endpoint_automatic_routing_and_schema_ref_regression(
    client: AsyncClient,
) -> None:
    p = _ScriptedProvider(
        "gemini",
        "gemini-3.5-flash-lite",
        lambda _r: _make_resp("gemini", "gemini-3.5-flash-lite"),
        healthy=False,
    )
    f = _ScriptedProvider(
        "groq",
        "openai/gpt-oss-20b",
        lambda _r: _make_resp("groq", "openai/gpt-oss-20b"),
        healthy=True,
    )
    router = FailoverLLMRouter(
        primary_provider=p,
        fallback_provider=f,
        primary_name="gemini",
        primary_model="gemini-3.5-flash-lite",
        fallback_name="groq",
        fallback_model="openai/gpt-oss-20b",
        primary_breaker=CircuitBreaker(provider_name="gemini", model_name="gemini-3.5-flash-lite"),
        fallback_breaker=CircuitBreaker(provider_name="groq", model_name="openai/gpt-oss-20b"),
    )

    from app.api.v1.analysis import get_llm_provider
    from app.main import app

    app.dependency_overrides[get_llm_provider] = lambda: router
    try:
        resp = await client.get("/api/v1/analysis/status")
        assert resp.status_code == 200
        body = resp.json()
        assert body["routing_mode"] == "automatic"
        assert body["availability"] == "degraded"
        assert body["analysis_available"] is True
        assert body["primary"]["provider"] == "gemini"
        assert body["fallback"]["provider"] == "groq"
    finally:
        app.dependency_overrides.pop(get_llm_provider, None)

    # M8.3.1 schema $ref regression: sibling keys stripped cleanly
    nested_schema = {
        "type": "object",
        "$defs": {
            "Item": {
                "type": "object",
                "properties": {"label": {"type": "string"}},
                "required": ["label"],
            }
        },
        "properties": {
            "item": {"$ref": "#/$defs/Item", "description": "sibling should be stripped"},
        },
        "required": ["item"],
    }
    adapted = adapt_schema_for_groq(nested_schema)
    assert adapted["properties"]["item"] == {"$ref": "#/$defs/Item"}
    assert adapted["$defs"]["Item"]["additionalProperties"] is False


@pytest.mark.asyncio
async def test_direct_query_failover_accounting_and_unknown_tokens(
    tmp_path: Path,
) -> None:
    """Verify Direct Query failover, RoutingContext isolation, unknown tokens, and close()."""
    from app.analysis.service import AnalysisService
    from app.llm.routing import get_current_routing_context
    from app.services.storage import storage_service

    ds_id = uuid.uuid4()
    parquet_path = tmp_path / f"{ds_id}.parquet"
    conn = duckdb.connect()
    conn.sql(
        "SELECT * FROM (VALUES ('North', 100.0), ('South', 200.0)) AS t(region, revenue)"
    ).to_parquet(str(parquet_path))
    conn.close()

    dataset = Dataset(
        id=ds_id,
        owner_id=uuid.uuid4(),
        name="direct_query_test.csv",
        original_filename="direct_query_test.csv",
        file_format="csv",
        file_size_bytes=128,
        row_count=2,
        column_count=2,
        status="ready",
        schema_json={
            "columns": [
                {"name": "region", "dtype": "object", "semantic_type": "dimension"},
                {"name": "revenue", "dtype": "float64", "semantic_type": "measure"},
            ]
        },
        profile_json={"columns": {}},
    )

    closed_providers: list[str] = []

    class _ClosingProvider(_ScriptedProvider):
        async def close(self) -> None:
            closed_providers.append(self.name)

    async def _fail_gemini(_req: LLMRequest) -> LLMResponse:
        raise LLMProviderUnavailableError("503", provider="gemini", fallback_eligible=True)

    async def _ok_groq_unknown_tokens(_req: LLMRequest) -> LLMResponse:
        return LLMResponse(
            content=json.dumps(
                {
                    "status": "ready",
                    "intent": "Total revenue",
                    "sql": "SELECT SUM(revenue) AS total_rev FROM dataset",
                }
            ),
            provider="groq",
            model="openai/gpt-oss-20b",
            input_tokens=None,
            output_tokens=None,
            metadata={},
        )

    p = _ClosingProvider("gemini", "gemini-3.5-flash-lite", _fail_gemini)
    f = _ClosingProvider("groq", "openai/gpt-oss-20b", _ok_groq_unknown_tokens)
    router = FailoverLLMRouter(
        primary_provider=p,
        fallback_provider=f,
        primary_name="gemini",
        primary_model="gemini-3.5-flash-lite",
        fallback_name="groq",
        fallback_model="openai/gpt-oss-20b",
        primary_breaker=CircuitBreaker(provider_name="gemini", model_name="gemini-3.5-flash-lite"),
        fallback_breaker=CircuitBreaker(provider_name="groq", model_name="openai/gpt-oss-20b"),
    )

    orig_get_path = storage_service.get_parquet_file_path
    storage_service.get_parquet_file_path = lambda _id: parquet_path  # type: ignore[method-assign]
    try:
        svc = AnalysisService(
            llm_provider=router,
            settings=Settings(_env_file=None),  # type: ignore[call-arg]
        )
        assert get_current_routing_context() is None
        res = await svc.run_analysis(dataset=dataset, question="What is total revenue?")
        assert get_current_routing_context() is None
        assert res.status == "completed"
        assert res.rows == [[300.0]]
        assert res.evidence is not None
        assert res.evidence.provider == "groq"
        prov = res.evidence.provenance
        assert prov is not None
        assert prov.failover_occurred is True
        assert prov.actual_attempts == 2
        assert prov.logical_calls == 1
        assert prov.total_tokens is None
        assert prov.attempts[0].outcome == "failed"
        assert prov.attempts[1].outcome == "success"
        assert prov.attempts[1].usage_available is False
    finally:
        storage_service.get_parquet_file_path = orig_get_path  # type: ignore[method-assign]
        await router.close()

    assert closed_providers == ["gemini", "groq"]


@pytest.mark.asyncio
async def test_both_providers_unavailable_and_factory_sdk_retries() -> None:
    """Verify both-circuits-open zero-dispatch error and max_retries=0 on wrapped providers."""
    from app.llm.factory import create_llm_provider
    from app.llm.routing import RoutingContext, routing_context_scope

    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        llm_provider="gemini",
        llm_model="gemini-3.5-flash-lite",
        gemini_api_key="test-gemini-key",
        groq_api_key="test-groq-key",
        llm_failover_enabled=True,
        llm_fallback_provider="groq",
        llm_fallback_model="openai/gpt-oss-20b",
    )
    router_from_factory = create_llm_provider(settings)
    assert isinstance(router_from_factory, FailoverLLMRouter)
    assert getattr(router_from_factory.primary, "max_retries", None) == 0
    assert getattr(router_from_factory.fallback, "max_retries", None) == 0
    await router_from_factory.close()

    clock = [100.0]
    p_calls = 0
    f_calls = 0

    def _p(_r: LLMRequest) -> LLMResponse:
        nonlocal p_calls
        p_calls += 1
        raise LLMRateLimitError("429", provider="gemini", fallback_eligible=True)

    def _f(_r: LLMRequest) -> LLMResponse:
        nonlocal f_calls
        f_calls += 1
        raise LLMRateLimitError("429", provider="groq", fallback_eligible=False)

    pb = CircuitBreaker(
        provider_name="gemini",
        model_name="gemini-3.5-flash-lite",
        failure_threshold=1,
        clock=lambda: clock[0],
    )
    fb = CircuitBreaker(
        provider_name="groq",
        model_name="openai/gpt-oss-20b",
        failure_threshold=1,
        clock=lambda: clock[0],
    )
    router = FailoverLLMRouter(
        primary_provider=_ScriptedProvider("gemini", "gemini-3.5-flash-lite", _p),
        fallback_provider=_ScriptedProvider("groq", "openai/gpt-oss-20b", _f),
        primary_name="gemini",
        primary_model="gemini-3.5-flash-lite",
        fallback_name="groq",
        fallback_model="openai/gpt-oss-20b",
        primary_breaker=pb,
        fallback_breaker=fb,
    )

    # First call opens both circuits
    with pytest.raises(LLMRateLimitError):
        await router.generate(
            LLMRequest(
                messages=[ChatMessage(role=MessageRole.USER, content="q1")],
                model="gemini-3.5-flash-lite",
            )
        )
    assert p_calls == 1 and f_calls == 1

    # Second call sees both circuits OPEN -> zero provider dispatches, circuit_bypasses == 2
    ctx = RoutingContext(request_id="both-open-req")
    with routing_context_scope(ctx):
        with pytest.raises(LLMProviderUnavailableError):
            await router.generate(
                LLMRequest(
                    messages=[ChatMessage(role=MessageRole.USER, content="q2")],
                    model="gemini-3.5-flash-lite",
                )
            )
    assert p_calls == 1 and f_calls == 1
    assert ctx.circuit_bypasses == 2
    assert len(ctx.attempts) == 0
