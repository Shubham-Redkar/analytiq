"""M8.2 Gemini provider, factory, structured output, reliability, and security tests."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from app.analysis.contracts import (
    ColumnContext,
    DatasetAnalyticalContext,
    StructuredAnalyticalPlan,
)
from app.analysis.planner import AnalyticalPlanner
from app.analysis.prompts import PLAN_JSON_SCHEMA
from app.analysis.query_executor import RestrictedQueryExecutor
from app.analysis.sql_validator import SQLSecurityValidator
from app.core.config import Settings
from app.llm import (
    ChatMessage,
    GeminiProvider,
    LLMAuthenticationError,
    LLMContextLimitExceededError,
    LLMInvalidResponseError,
    LLMModelUnavailableError,
    LLMProviderUnavailableError,
    LLMRateLimitError,
    LLMRequest,
    LLMSafetyBlockedError,
    LLMStructuredOutputError,
    LLMTimeoutError,
    MessageRole,
    OllamaProvider,
    create_llm_provider,
)
from app.llm.providers.gemini import adapt_schema_for_gemini
from app.orchestration.agents.clarification import ClarificationAgent
from app.orchestration.agents.interpreter import ResultInterpreterAgent
from app.orchestration.agents.supervisor import SupervisorAgent
from app.orchestration.budgets import WorkflowBudgetTracker
from app.orchestration.contracts import OrchestrationStatus
from app.orchestration.graph import build_analytical_workflow_graph
from app.orchestration.tracing import WorkflowTracer
from app.verification.service import EvidenceVerificationService
from google.genai import errors
from httpx import AsyncClient


def _make_fake_response(
    *,
    text: str | None = None,
    finish_reason: str = "STOP",
    prompt_tokens: int | None = 120,
    output_tokens: int | None = 45,
    total_tokens: int | None = 165,
    thoughts_tokens: int | None = None,
    cached_tokens: int | None = None,
) -> SimpleNamespace:
    usage = (
        SimpleNamespace(
            prompt_token_count=prompt_tokens,
            candidates_token_count=output_tokens,
            total_token_count=total_tokens,
            thoughts_token_count=thoughts_tokens,
            cached_content_token_count=cached_tokens,
        )
        if any(v is not None for v in (prompt_tokens, output_tokens, total_tokens))
        else None
    )
    return SimpleNamespace(
        text=text,
        candidates=[SimpleNamespace(finish_reason=finish_reason)],
        usage_metadata=usage,
    )


class _FakeAsyncModels:
    def __init__(self, handler: Any, health_handler: Any | None = None) -> None:
        self._handler = handler
        self._health_handler = health_handler
        self.calls: list[dict[str, Any]] = []

    async def generate_content(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        return await self._handler(**kwargs)

    async def get(self, **kwargs: Any) -> Any:
        if self._health_handler is not None:
            return await self._health_handler(**kwargs)
        return SimpleNamespace(name=kwargs.get("model", "gemini-3.5-flash-lite"))


class _FakeGeminiClient:
    def __init__(self, handler: Any, health_handler: Any | None = None) -> None:
        self.models = _FakeAsyncModels(handler, health_handler)
        self.closed = False

        async def _aclose() -> None:
            self.closed = True

        self.aio = SimpleNamespace(models=self.models, aclose=_aclose)


def test_gemini_config_and_factory_validation() -> None:
    """Validate Gemini settings, secret redaction, model compatibility, and factory selection."""
    with pytest.raises(ValueError, match="GEMINI_API_KEY"):
        Settings(
            _env_file=None,  # type: ignore[call-arg]
            llm_provider="gemini",
            llm_model="gemini-3.5-flash-lite",
            gemini_api_key="",
        )

    with pytest.raises(ValueError, match="not a valid Gemini model"):
        Settings(
            _env_file=None,  # type: ignore[call-arg]
            llm_provider="gemini",
            llm_model="qwen2.5:7b",
            gemini_api_key="AIzaFakeKeyForUnitTestOnly",
        )

    with pytest.raises(ValueError, match="Unsupported LLM provider"):
        Settings(
            _env_file=None,  # type: ignore[call-arg]
            llm_provider="anthropic",
        )

    cfg = Settings(
        _env_file=None,  # type: ignore[call-arg]
        llm_provider="gemini",
        llm_model="gemini-2.5-flash",
        gemini_api_key="AIzaSuperSecretUnitTestKey",
    )
    assert "AIzaSuperSecretUnitTestKey" not in repr(cfg)
    assert "AIzaSuperSecretUnitTestKey" not in str(cfg)

    fake_client = _FakeGeminiClient(handler=lambda **_: None)
    provider = create_llm_provider(cfg, client=fake_client)
    assert isinstance(provider, GeminiProvider)

    ollama_cfg = Settings(
        _env_file=None,  # type: ignore[call-arg]
        llm_provider="ollama",
        llm_model="qwen2.5:7b",
        gemini_api_key="",
    )
    assert isinstance(create_llm_provider(ollama_cfg), OllamaProvider)

    # Ollama selected with a Gemini API key present still selects Ollama
    ollama_with_key = Settings(
        _env_file=None,  # type: ignore[call-arg]
        llm_provider="ollama",
        llm_model="qwen2.5:7b",
        gemini_api_key="AIzaUnusedByOllama",
    )
    assert isinstance(create_llm_provider(ollama_with_key), OllamaProvider)


def test_env_var_precedence_overrides_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    """Exported environment variables override Settings defaults."""
    monkeypatch.setenv("LLM_PROVIDER", "gemini")
    monkeypatch.setenv("LLM_MODEL", "gemini-3.5-flash-lite")
    monkeypatch.setenv("GEMINI_API_KEY", "AIzaEnvPrecedenceTestKey")
    cfg = Settings(_env_file=None)  # type: ignore[call-arg]
    assert cfg.llm_provider == "gemini"
    assert cfg.llm_model == "gemini-3.5-flash-lite"
    assert cfg.gemini_api_key.get_secret_value() == "AIzaEnvPrecedenceTestKey"


async def test_status_endpoint_accuracy_and_no_silent_fallback(client: AsyncClient) -> None:
    """Status endpoint reflects Gemini cloud mode and never falls back to Ollama on error."""
    from app.api.v1.analysis import get_llm_provider
    from app.main import app

    async def ok_get(**kwargs: Any) -> Any:
        return SimpleNamespace(name="gemini-3.5-flash-lite")

    healthy_provider = GeminiProvider(
        api_key="AIzaSecretKeyNeverExposed",
        model="gemini-3.5-flash-lite",
        client=_FakeGeminiClient(handler=lambda **_: None, health_handler=ok_get),
    )
    app.dependency_overrides[get_llm_provider] = lambda: healthy_provider
    try:
        resp = await client.get("/api/v1/analysis/status")
        assert resp.status_code == 200
        body = resp.json()
        assert body["analysis_available"] is True
        assert body["provider"] == "gemini"
        assert body["model"] == "gemini-3.5-flash-lite"
        assert body["processing_mode"] == "cloud"
        assert body["status"] == "ready"
        assert "AIzaSecretKeyNeverExposed" not in resp.text

        async def auth_fail(**kwargs: Any) -> Any:
            raise errors.ClientError(401, {"error": {"message": "API key invalid"}})

        unhealthy_provider = GeminiProvider(
            api_key="AIzaSecretKeyNeverExposed",
            model="gemini-2.5-flash",
            client=_FakeGeminiClient(handler=lambda **_: None, health_handler=auth_fail),
        )
        app.dependency_overrides[get_llm_provider] = lambda: unhealthy_provider
        err_resp = await client.get("/api/v1/analysis/status")
        assert err_resp.status_code == 200
        err_body = err_resp.json()
        assert err_body["analysis_available"] is False
        assert err_body["provider"] == "gemini"
        assert err_body["processing_mode"] == "cloud"
        assert err_body["status"] == "auth_error"
        assert "AIzaSecretKeyNeverExposed" not in err_resp.text
    finally:
        app.dependency_overrides.pop(get_llm_provider, None)


def test_adapt_schema_for_gemini_strips_unsupported_keywords() -> None:
    """Schema adapter removes $schema/$id/additionalProperties while preserving structure."""
    raw = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "status": {"type": "string", "enum": ["ready", "unsupported"]},
            "nested": {
                "type": "object",
                "additionalProperties": False,
                "properties": {"x": {"type": "integer"}},
            },
        },
        "required": ["status"],
    }
    adapted = adapt_schema_for_gemini(raw)
    assert "$schema" not in adapted
    assert "additionalProperties" not in adapted
    assert "additionalProperties" not in adapted["properties"]["nested"]
    assert adapted["properties"]["status"]["enum"] == ["ready", "unsupported"]

    # Canonical PLAN_JSON_SCHEMA converts cleanly
    plan_adapted = adapt_schema_for_gemini(PLAN_JSON_SCHEMA)
    assert plan_adapted["required"] == ["status", "intent"]


async def test_gemini_provider_generation_usage_and_lifecycle() -> None:
    """Verify message conversion, structured output, token accounting, and cleanup."""
    plan_payload = {
        "status": "ready",
        "intent": "Count total records",
        "operation": "aggregation",
        "referenced_columns": ["PassengerId"],
        "sql": "SELECT COUNT(*) AS total_rows FROM dataset",
        "assumptions": [],
    }

    async def handler(**kwargs: Any) -> Any:
        return _make_fake_response(
            text=json.dumps(plan_payload),
            prompt_tokens=150,
            output_tokens=42,
            total_tokens=210,
            thoughts_tokens=18,
        )

    fake_client = _FakeGeminiClient(handler=handler)
    provider = GeminiProvider(
        api_key="AIzaTestKey",
        model="gemini-3.5-flash-lite",
        client=fake_client,
    )
    req = LLMRequest(
        messages=[
            ChatMessage(role=MessageRole.SYSTEM, content="System instructions."),
            ChatMessage(role=MessageRole.USER, content="How many rows?"),
        ],
        model="gemini-3.5-flash-lite",
        temperature=0.0,
        max_tokens=1024,
        response_schema=PLAN_JSON_SCHEMA,
    )
    resp = await provider.generate(req)

    assert resp.provider == "gemini"
    assert resp.model == "gemini-3.5-flash-lite"
    assert resp.input_tokens == 150
    assert resp.output_tokens == 42
    assert resp.metadata["total_tokens"] == 210
    assert resp.metadata["thinking_tokens"] == 18
    assert resp.metadata["processing_mode"] == "cloud"
    assert resp.structured_data == plan_payload

    # Validate against canonical Pydantic schema
    validated = StructuredAnalyticalPlan.model_validate(resp.structured_data)
    assert validated.sql == "SELECT COUNT(*) AS total_rows FROM dataset"

    # Missing usage_metadata must remain None (never fabricated)
    async def no_usage_handler(**kwargs: Any) -> Any:
        return _make_fake_response(
            text=json.dumps(plan_payload),
            prompt_tokens=None,
            output_tokens=None,
            total_tokens=None,
        )

    provider_no_usage = GeminiProvider(
        api_key="AIzaTestKey",
        client=_FakeGeminiClient(handler=no_usage_handler),
    )
    resp2 = await provider_no_usage.generate(req)
    assert resp2.input_tokens is None
    assert resp2.output_tokens is None

    # Health check uses models.get (no generation call)
    health = await provider.health_check()
    assert health.available is True
    assert health.provider == "gemini"
    assert health.metadata["processing_mode"] == "cloud"

    # Owned client close calls aclose
    owned_fake = _FakeGeminiClient(handler=handler)
    owned_provider = GeminiProvider(api_key="AIzaTestKey", client=owned_fake)
    owned_provider._own_client = True
    await owned_provider.close()
    assert owned_fake.closed is True


async def test_gemini_provider_error_classification_retries_and_cancellation() -> None:
    """Verify non-retryable auth/safety errors, bounded retries, and cancellation."""
    req = LLMRequest(
        messages=[ChatMessage(role=MessageRole.USER, content="Count rows")],
        model="gemini-2.5-flash",
        timeout_seconds=5.0,
    )

    # 1. Authentication failure (401) -> no retry, no secret leak
    auth_calls = 0

    async def auth_err(**kwargs: Any) -> Any:
        nonlocal auth_calls
        auth_calls += 1
        raise errors.ClientError(401, {"error": {"message": "API key invalid"}})

    p_auth = GeminiProvider(
        api_key="AIzaSecretNeverLeak",
        max_retries=2,
        client=_FakeGeminiClient(handler=auth_err),
    )
    with pytest.raises(LLMAuthenticationError) as exc_info:
        await p_auth.generate(req)
    assert auth_calls == 1
    assert "AIzaSecretNeverLeak" not in str(exc_info.value)

    # 2. Model not found (404)
    async def not_found(**kwargs: Any) -> Any:
        raise errors.ClientError(404, {"error": {"message": "Model not found"}})

    p_404 = GeminiProvider(api_key="k", client=_FakeGeminiClient(handler=not_found))
    with pytest.raises(LLMModelUnavailableError):
        await p_404.generate(req)

    # 3. Context limit (400 token limit)
    async def ctx_limit(**kwargs: Any) -> Any:
        raise errors.ClientError(400, {"error": {"message": "Input token count exceeds limit"}})

    p_ctx = GeminiProvider(api_key="k", client=_FakeGeminiClient(handler=ctx_limit))
    with pytest.raises(LLMContextLimitExceededError):
        await p_ctx.generate(req)

    # 4. Safety blocked -> no retry
    async def safety(**kwargs: Any) -> Any:
        return _make_fake_response(text="", finish_reason="SAFETY")

    p_safety = GeminiProvider(api_key="k", client=_FakeGeminiClient(handler=safety))
    with pytest.raises(LLMSafetyBlockedError):
        await p_safety.generate(req)

    # 5. Truncated JSON at MAX_TOKENS & invalid JSON
    async def truncated(**kwargs: Any) -> Any:
        return _make_fake_response(text='{"status": "ready"', finish_reason="MAX_TOKENS")

    p_trunc = GeminiProvider(api_key="k", client=_FakeGeminiClient(handler=truncated))
    with pytest.raises(LLMStructuredOutputError, match="truncated"):
        await p_trunc.generate(req)

    async def empty(**kwargs: Any) -> Any:
        return _make_fake_response(text="   ", finish_reason="STOP")

    p_empty = GeminiProvider(api_key="k", client=_FakeGeminiClient(handler=empty))
    with pytest.raises(LLMInvalidResponseError):
        await p_empty.generate(req)

    # 6. Transient 503 retries once then succeeds
    attempts = 0

    async def transient_then_ok(**kwargs: Any) -> Any:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise errors.ServerError(503, {"error": {"message": "Service unavailable"}})
        return _make_fake_response(text='{"status": "ready", "intent": "ok"}')

    p_retry = GeminiProvider(
        api_key="k",
        max_retries=1,
        client=_FakeGeminiClient(handler=transient_then_ok),
    )
    ok_resp = await p_retry.generate(req)
    assert attempts == 2
    assert ok_resp.metadata["retries"] == 1

    # 7. Rate limit (429) exhausted -> LLMRateLimitError
    async def rate_limited(**kwargs: Any) -> Any:
        raise errors.ClientError(429, {"error": {"message": "RESOURCE_EXHAUSTED"}})

    p_429 = GeminiProvider(
        api_key="k",
        max_retries=0,
        client=_FakeGeminiClient(handler=rate_limited),
    )
    with pytest.raises(LLMRateLimitError):
        await p_429.generate(req)

    # 8. Network error -> LLMProviderUnavailableError
    async def net_err(**kwargs: Any) -> Any:
        raise httpx.ConnectError("connection reset")

    p_net = GeminiProvider(api_key="k", max_retries=0, client=_FakeGeminiClient(handler=net_err))
    with pytest.raises(LLMProviderUnavailableError):
        await p_net.generate(req)

    # 9. Timeout -> LLMTimeoutError
    async def slow(**kwargs: Any) -> Any:
        await asyncio.sleep(2.0)
        return _make_fake_response(text="{}")

    p_timeout = GeminiProvider(api_key="k", max_retries=0, client=_FakeGeminiClient(handler=slow))
    with pytest.raises(LLMTimeoutError):
        await p_timeout.generate(
            LLMRequest(
                messages=[ChatMessage(role=MessageRole.USER, content="hi")],
                model="gemini-2.5-flash",
                timeout_seconds=0.15,
            )
        )

    # 10. Cancellation propagates immediately without retry
    cancel_calls = 0

    async def cancellable(**kwargs: Any) -> Any:
        nonlocal cancel_calls
        cancel_calls += 1
        await asyncio.sleep(5.0)
        return _make_fake_response(text="{}")

    p_cancel = GeminiProvider(
        api_key="k",
        max_retries=2,
        client=_FakeGeminiClient(handler=cancellable),
    )
    task = asyncio.create_task(p_cancel.generate(req))
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert cancel_calls == 1


async def test_gemini_planner_and_langgraph_orchestration_integration(tmp_path: Any) -> None:
    """Verify Gemini works end-to-end with LangGraph, DuckDB, and Evidence Verification."""
    parquet_path = tmp_path / "sales.parquet"
    import duckdb

    duckdb.sql(
        f"COPY (SELECT 1 AS id, 'East' AS region, 100.0 AS revenue "
        f"UNION ALL SELECT 2, 'West', 250.0 "
        f"UNION ALL SELECT 3, 'East', 150.0) TO '{parquet_path}' (FORMAT PARQUET)"
    )

    ctx = DatasetAnalyticalContext(
        dataset_name="synthetic_sales",
        row_count=3,
        column_count=3,
        columns=[
            ColumnContext(name="id", physical_type="BIGINT", logical_type="numeric"),
            ColumnContext(
                name="region",
                physical_type="VARCHAR",
                logical_type="categorical",
                sample_values=["East", "West"],
            ),
            ColumnContext(name="revenue", physical_type="DOUBLE", logical_type="numeric"),
        ],
    )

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
            "summary": "East and West each generated 250 in total revenue.",
            "key_findings": ["East total_revenue is 250", "West total_revenue is 250"],
            "data_points": {"East": 250, "West": 250},
            "claims": [],
        }
    )
    responses = [plan_json, interp_json]

    async def seq_handler(**kwargs: Any) -> Any:
        txt = responses.pop(0) if responses else interp_json
        return _make_fake_response(text=txt, prompt_tokens=100, output_tokens=30, total_tokens=130)

    fake_client = _FakeGeminiClient(handler=seq_handler)
    cfg = Settings(
        _env_file=None,  # type: ignore[call-arg]
        llm_provider="gemini",
        llm_model="gemini-3.5-flash-lite",
        gemini_api_key="AIzaTestOrchestrationKey",
    )
    provider = create_llm_provider(cfg, client=fake_client)

    planner = AnalyticalPlanner(provider=provider, model=cfg.llm_model)
    plan, meta = await planner.plan("What is total revenue by region?", ctx)
    assert plan.sql is not None
    assert meta["provider"] == "gemini"
    assert meta["input_tokens"] == 100

    # Reset responses for LangGraph workflow
    def _make_graph(p: Any) -> tuple[Any, WorkflowTracer]:
        tracer_inst = WorkflowTracer()
        budget_inst = WorkflowBudgetTracker(settings=cfg)
        wf = build_analytical_workflow_graph(
            llm_provider=p,
            settings=cfg,
            supervisor=SupervisorAgent(provider=p, model=cfg.llm_model),
            clarification_agent=ClarificationAgent(),
            planner=AnalyticalPlanner(provider=p, model=cfg.llm_model),
            validator=SQLSecurityValidator(),
            executor=RestrictedQueryExecutor(),
            interpreter=ResultInterpreterAgent(provider=p, model=cfg.llm_model),
            verifier=EvidenceVerificationService(),
            tracer=tracer_inst,
            budget=budget_inst,
        )
        return wf, tracer_inst

    responses.clear()
    responses.extend([plan_json, interp_json])
    graph, tracer = _make_graph(provider)
    result = await graph.ainvoke(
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
    assert result["status"] == OrchestrationStatus.COMPLETED
    assert result["evidence"].provider == "gemini"
    assert result["evidence"].model == "gemini-3.5-flash-lite"
    assert len(result["query_rows"]) == 2
    assert any(ev.node == "planner" and ev.tokens_used == 130 for ev in tracer.get_events())

    # Rate limit in LangGraph surfaces safe user-friendly message
    async def err_429(**kwargs: Any) -> Any:
        raise errors.ClientError(429, {"error": {"message": "RESOURCE_EXHAUSTED"}})

    p_429 = GeminiProvider(api_key="k", max_retries=0, client=_FakeGeminiClient(handler=err_429))
    g_err, _ = _make_graph(p_429)
    err_res = await g_err.ainvoke(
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
    assert err_res["status"] == OrchestrationStatus.FAILED
    assert "rate limit" in (err_res["error_message"] or "").lower()


async def test_gemini_daily_quota_no_retry_and_backoff_cancellation() -> None:
    """Confirmed daily quota is not retried; cancellation during backoff stops cleanly."""
    req = LLMRequest(
        messages=[
            ChatMessage(role=MessageRole.SYSTEM, content="Sys"),
            ChatMessage(role=MessageRole.USER, content="Q1"),
            ChatMessage(role=MessageRole.ASSISTANT, content="A1"),
            ChatMessage(role=MessageRole.USER, content="Q2"),
        ],
        model="gemini-2.5-flash",
        temperature=0.2,
        max_tokens=512,
        timeout_seconds=10.0,
    )

    daily_calls = 0

    async def daily_quota(**kwargs: Any) -> Any:
        nonlocal daily_calls
        daily_calls += 1
        # Verify message role conversion (system extracted, assistant -> model)
        assert len(kwargs["contents"]) == 3
        assert kwargs["contents"][1].role == "model"
        assert kwargs["config"].temperature == 0.2
        assert kwargs["config"].max_output_tokens == 512
        raise errors.ClientError(
            429, {"error": {"message": "RESOURCE_EXHAUSTED: Requests per day (RPD) limit reached"}}
        )

    p_daily = GeminiProvider(
        api_key="k",
        max_retries=2,
        client=_FakeGeminiClient(handler=daily_quota),
    )
    with pytest.raises(LLMRateLimitError):
        await p_daily.generate(req)
    assert daily_calls == 1

    # Cancellation during retry backoff after a transient 503
    backoff_calls = 0

    async def server_503(**kwargs: Any) -> Any:
        nonlocal backoff_calls
        backoff_calls += 1
        raise errors.ServerError(503, {"error": {"message": "Temporarily unavailable"}})

    p_backoff = GeminiProvider(
        api_key="k",
        max_retries=2,
        client=_FakeGeminiClient(handler=server_503),
    )
    task = asyncio.create_task(p_backoff.generate(req))
    await asyncio.sleep(0.15)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert backoff_calls == 1


async def test_metadata_readiness_vs_generation_restriction_health_check() -> None:
    """Reproduce models.get succeeding while generate_content returns 404 model restriction."""
    gen_calls = 0

    async def restricted_gen(**kwargs: Any) -> Any:
        nonlocal gen_calls
        gen_calls += 1
        raise errors.ClientError(
            404,
            {
                "error": {
                    "code": 404,
                    "message": (
                        "This model models/gemini-2.5-flash is no longer available to new users."
                    ),
                }
            },
        )

    async def ok_meta(**kwargs: Any) -> Any:
        return SimpleNamespace(name="models/gemini-2.5-flash")

    provider = GeminiProvider(
        api_key="AIzaSecretNeverLeaked",
        model="gemini-2.5-flash",
        max_retries=2,
        client=_FakeGeminiClient(handler=restricted_gen, health_handler=ok_meta),
    )

    # Before generation: metadata ok, generation unverified
    h_before = await provider.health_check()
    assert h_before.available is True
    assert h_before.metadata["metadata_available"] is True
    assert h_before.metadata["generation_status"] == "unverified"

    # Generation fails with 404 -> no retry, no silent fallback, no secret leak
    req = LLMRequest(
        messages=[ChatMessage(role=MessageRole.USER, content="Count rows")],
        model="gemini-2.5-flash",
    )
    with pytest.raises(LLMModelUnavailableError) as exc_info:
        await provider.generate(req)
    assert gen_calls == 1
    assert "AIzaSecretNeverLeaked" not in str(exc_info.value)

    # Subsequent health check reflects model_restricted even though models.get succeeds
    h_after = await provider.health_check()
    assert h_after.available is False
    assert h_after.status == "model_restricted"
    assert h_after.metadata["metadata_available"] is True
    assert h_after.metadata["generation_status"] == "model_restricted"
