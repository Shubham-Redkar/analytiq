"""M8.3.1 Groq provider, configuration, error classification, and orchestration tests."""

from __future__ import annotations

import asyncio
import copy
import json
from types import SimpleNamespace
from typing import Any

import duckdb
import groq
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
    GroqProvider,
    LLMAuthenticationError,
    LLMContextLimitExceededError,
    LLMInvalidResponseError,
    LLMModelUnavailableError,
    LLMProviderOverloadError,
    LLMProviderUnavailableError,
    LLMRateLimitError,
    LLMRequest,
    LLMSafetyBlockedError,
    LLMStructuredOutputError,
    LLMTimeoutError,
    MessageRole,
    create_llm_provider,
)
from app.llm.providers.groq import adapt_schema_for_groq
from app.orchestration.agents.clarification import ClarificationAgent
from app.orchestration.agents.interpreter import ResultInterpreterAgent
from app.orchestration.agents.supervisor import SupervisorAgent
from app.orchestration.budgets import WorkflowBudgetTracker
from app.orchestration.contracts import OrchestrationStatus
from app.orchestration.graph import build_analytical_workflow_graph
from app.orchestration.tracing import WorkflowTracer
from app.verification.service import EvidenceVerificationService
from httpx import AsyncClient


def _make_fake_groq_response(
    *,
    content: str | None = None,
    finish_reason: str = "stop",
    prompt_tokens: int | None = 110,
    completion_tokens: int | None = 48,
    total_tokens: int | None = 158,
    reasoning_tokens: int | None = 18,
    response_id: str = "chatcmpl-test-123",
) -> SimpleNamespace:
    if any(v is not None for v in (prompt_tokens, completion_tokens, total_tokens)):
        details = (
            SimpleNamespace(reasoning_tokens=reasoning_tokens)
            if reasoning_tokens is not None
            else None
        )
        usage = SimpleNamespace(
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=total_tokens,
            completion_tokens_details=details,
        )
    else:
        usage = None

    return SimpleNamespace(
        id=response_id,
        choices=[
            SimpleNamespace(
                finish_reason=finish_reason,
                message=SimpleNamespace(content=content),
            )
        ],
        usage=usage,
    )


def _make_httpx_response(status_code: int, headers: dict[str, str] | None = None) -> httpx.Response:
    req = httpx.Request("POST", "https://api.groq.com/openai/v1/chat/completions")
    return httpx.Response(status_code=status_code, headers=headers or {}, request=req)


class _FakeCompletions:
    def __init__(self, handler: Any) -> None:
        self._handler = handler
        self.calls: list[dict[str, Any]] = []

    async def create(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        return await self._handler(**kwargs)


class _FakeModels:
    def __init__(self, handler: Any | None = None) -> None:
        self._handler = handler
        self.calls: list[dict[str, Any]] = []

    async def list(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        if self._handler is not None:
            return await self._handler(**kwargs)
        return SimpleNamespace(data=[SimpleNamespace(id="openai/gpt-oss-20b")])


class _FakeGroqClient:
    def __init__(self, handler: Any, health_handler: Any | None = None) -> None:
        self.completions = _FakeCompletions(handler)
        self.chat = SimpleNamespace(completions=self.completions)
        self.models = _FakeModels(health_handler)
        self.closed = False

    async def close(self) -> None:
        self.closed = True


# ---------------------------------------------------------------------------
# Configuration & Factory Tests
# ---------------------------------------------------------------------------


def test_groq_config_validation_and_secret_redaction() -> None:
    secret_val = "gsk_test_super_secret_value_12345"
    cfg = Settings(
        _env_file=None,  # type: ignore[call-arg]
        llm_provider="groq",
        llm_model="openai/gpt-oss-20b",
        groq_api_key=secret_val,
    )
    assert cfg.llm_provider == "groq"
    assert cfg.llm_model == "openai/gpt-oss-20b"
    assert secret_val not in repr(cfg)
    assert secret_val not in str(cfg)

    with pytest.raises(ValueError, match="GROQ_API_KEY is required"):
        Settings(_env_file=None, llm_provider="groq", llm_model="openai/gpt-oss-20b")  # type: ignore[call-arg]

    with pytest.raises(ValueError, match="not a valid Groq model identifier"):
        Settings(
            _env_file=None,  # type: ignore[call-arg]
            llm_provider="groq",
            llm_model="qwen2.5:7b",
            groq_api_key=secret_val,
        )

    # Groq key is not required when using ollama or gemini
    ollama_cfg = Settings(_env_file=None, llm_provider="ollama", llm_model="qwen2.5:7b")  # type: ignore[call-arg]
    assert ollama_cfg.llm_provider == "ollama"

    gemini_cfg = Settings(
        _env_file=None,  # type: ignore[call-arg]
        llm_provider="gemini",
        llm_model="gemini-3.5-flash-lite",
        gemini_api_key="gm-test-key",
    )
    assert gemini_cfg.llm_provider == "gemini"


def test_groq_factory_registration_and_no_hidden_sdk_retries() -> None:
    cfg = Settings(
        _env_file=None,  # type: ignore[call-arg]
        llm_provider="groq",
        llm_model="openai/gpt-oss-20b",
        groq_api_key="gsk_test_factory_key",
    )
    provider = create_llm_provider(cfg)
    assert isinstance(provider, GroqProvider)
    assert provider.model == "openai/gpt-oss-20b"
    assert provider._client.max_retries == 0

    with pytest.raises(ValueError, match="Unsupported LLM provider"):
        Settings(_env_file=None, llm_provider="unsupported_cloud")  # type: ignore[call-arg]


# ---------------------------------------------------------------------------
# Schema Adaptation & Structured Generation Tests
# ---------------------------------------------------------------------------


def test_adapt_schema_for_groq_preserves_original_and_enforces_strict_mode() -> None:
    snapshot = copy.deepcopy(PLAN_JSON_SCHEMA)
    adapted = adapt_schema_for_groq(PLAN_JSON_SCHEMA)

    # Original schema is completely untouched
    assert PLAN_JSON_SCHEMA == snapshot
    assert adapted["additionalProperties"] is False
    assert set(adapted["required"]) == set(PLAN_JSON_SCHEMA["properties"].keys())
    # Originally optional enum property becomes nullable
    assert "anyOf" in adapted["properties"]["operation"]
    assert {"type": "null"} in adapted["properties"]["operation"]["anyOf"]
    # Originally required property remains non-nullable
    assert adapted["properties"]["status"]["type"] == "string"


@pytest.mark.asyncio
async def test_groq_provider_structured_generation_and_usage_normalization() -> None:
    plan_payload = {
        "status": "ready",
        "intent": "Count total records",
        "operation": "aggregation",
        "referenced_columns": [],
        "sql": "SELECT COUNT(*) AS total_rows FROM dataset",
        "assumptions": [],
        "clarification_question": None,
        "unsupported_reason": None,
    }

    async def handler(**kwargs: Any) -> Any:
        return _make_fake_groq_response(
            content=json.dumps(plan_payload),
            finish_reason="stop",
            prompt_tokens=150,
            completion_tokens=60,
            total_tokens=210,
            reasoning_tokens=20,
            response_id="chatcmpl-999",
        )

    fake_client = _FakeGroqClient(handler)
    provider = GroqProvider(
        api_key="gsk_test",
        model="openai/gpt-oss-20b",
        client=fake_client,
    )
    req = LLMRequest(
        messages=[
            ChatMessage(role=MessageRole.SYSTEM, content="You are an analyst."),
            ChatMessage(role=MessageRole.USER, content="Count rows"),
        ],
        model="openai/gpt-oss-20b",
        temperature=0.0,
        max_tokens=1024,
        response_schema=PLAN_JSON_SCHEMA,
    )

    resp = await provider.generate(req)
    assert resp.provider == "groq"
    assert resp.model == "openai/gpt-oss-20b"
    assert resp.structured_data is not None
    # Non-required null fields are omitted so Pydantic defaults (e.g. list) apply cleanly
    assert "clarification_question" not in resp.structured_data
    assert resp.structured_data["status"] == "ready"
    assert resp.structured_data["sql"] == "SELECT COUNT(*) AS total_rows FROM dataset"
    assert resp.input_tokens == 150
    assert resp.output_tokens == 60
    assert resp.finish_reason == "STOP"
    assert resp.metadata["processing_mode"] == "cloud"
    assert resp.metadata["attempts"] == 1
    assert resp.metadata["retries"] == 0
    assert resp.metadata["reasoning_tokens"] == 20
    assert resp.metadata["total_tokens"] == 210
    assert resp.metadata["provider_request_id"] == "chatcmpl-999"

    sent_kwargs = fake_client.completions.calls[0]
    assert sent_kwargs["reasoning_effort"] == "low"
    assert sent_kwargs["include_reasoning"] is False
    assert sent_kwargs["max_completion_tokens"] == 1024
    assert sent_kwargs["response_format"]["type"] == "json_schema"
    assert sent_kwargs["response_format"]["json_schema"]["strict"] is True


@pytest.mark.asyncio
async def test_groq_provider_missing_usage_and_invalid_outputs() -> None:
    async def missing_usage_handler(**_kwargs: Any) -> Any:
        return _make_fake_groq_response(
            content='{"ok": true}',
            prompt_tokens=None,
            completion_tokens=None,
            total_tokens=None,
            reasoning_tokens=None,
        )

    provider = GroqProvider(api_key="gsk_test", client=_FakeGroqClient(missing_usage_handler))
    resp = await provider.generate(
        LLMRequest(
            messages=[ChatMessage(role=MessageRole.USER, content="hello")],
            model="openai/gpt-oss-20b",
        )
    )
    assert resp.input_tokens is None
    assert resp.output_tokens is None
    assert "total_tokens" not in resp.metadata

    # Truncated JSON
    async def truncated_handler(**_kwargs: Any) -> Any:
        return _make_fake_groq_response(content='{"status": "rea', finish_reason="length")

    trunc_provider = GroqProvider(api_key="gsk_test", client=_FakeGroqClient(truncated_handler))
    with pytest.raises(LLMStructuredOutputError, match="truncated"):
        await trunc_provider.generate(
            LLMRequest(
                messages=[ChatMessage(role=MessageRole.USER, content="hello")],
                model="openai/gpt-oss-20b",
            )
        )

    # Content filter
    async def filtered_handler(**_kwargs: Any) -> Any:
        return _make_fake_groq_response(content="", finish_reason="content_filter")

    filtered_provider = GroqProvider(api_key="gsk_test", client=_FakeGroqClient(filtered_handler))
    with pytest.raises(LLMSafetyBlockedError):
        await filtered_provider.generate(
            LLMRequest(
                messages=[ChatMessage(role=MessageRole.USER, content="hello")],
                model="openai/gpt-oss-20b",
            )
        )

    # Empty response
    async def empty_handler(**_kwargs: Any) -> Any:
        return _make_fake_groq_response(content="   ", finish_reason="stop")

    empty_provider = GroqProvider(api_key="gsk_test", client=_FakeGroqClient(empty_handler))
    with pytest.raises(LLMInvalidResponseError):
        await empty_provider.generate(
            LLMRequest(
                messages=[ChatMessage(role=MessageRole.USER, content="hello")],
                model="openai/gpt-oss-20b",
            )
        )


# ---------------------------------------------------------------------------
# Error Classification, Retry & Cancellation Tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_groq_error_classification_and_retry_behavior() -> None:
    req = LLMRequest(
        messages=[ChatMessage(role=MessageRole.USER, content="test")],
        model="openai/gpt-oss-20b",
    )

    # 401 AuthenticationError -> non-retryable LLMAuthenticationError
    auth_client = _FakeGroqClient(
        lambda **_kw: (_ for _ in ()).throw(
            groq.AuthenticationError("invalid api key", response=_make_httpx_response(401), body={})
        )
    )
    with pytest.raises(LLMAuthenticationError):
        await GroqProvider(api_key="gsk_bad", max_retries=2, client=auth_client).generate(req)
    assert len(auth_client.completions.calls) == 1

    # 404 NotFoundError -> non-retryable LLMModelUnavailableError
    not_found_client = _FakeGroqClient(
        lambda **_kw: (_ for _ in ()).throw(
            groq.NotFoundError("model not found", response=_make_httpx_response(404), body={})
        )
    )
    with pytest.raises(LLMModelUnavailableError):
        await GroqProvider(api_key="gsk_test", max_retries=2, client=not_found_client).generate(req)
    assert len(not_found_client.completions.calls) == 1

    # 400 Context limit -> non-retryable LLMContextLimitExceededError
    ctx_client = _FakeGroqClient(
        lambda **_kw: (_ for _ in ()).throw(
            groq.BadRequestError(
                "maximum context length exceeded",
                response=_make_httpx_response(400),
                body={},
            )
        )
    )
    with pytest.raises(LLMContextLimitExceededError):
        await GroqProvider(api_key="gsk_test", max_retries=2, client=ctx_client).generate(req)
    assert len(ctx_client.completions.calls) == 1

    # 429 Daily quota exhausted via header -> non-retryable LLMRateLimitError with metadata
    daily_client = _FakeGroqClient(
        lambda **_kw: (_ for _ in ()).throw(
            groq.RateLimitError(
                "rate limit reached",
                response=_make_httpx_response(
                    429,
                    {
                        "x-ratelimit-limit-requests": "1000",
                        "x-ratelimit-remaining-requests": "0",
                        "x-ratelimit-reset-requests": "12h0m0s",
                        "x-ratelimit-limit-tokens": "8000",
                        "x-ratelimit-remaining-tokens": "6500",
                    },
                ),
                body={},
            )
        )
    )
    with pytest.raises(LLMRateLimitError) as rl_exc:
        await GroqProvider(api_key="gsk_test", max_retries=2, client=daily_client).generate(req)
    assert len(daily_client.completions.calls) == 1
    assert rl_exc.value.fallback_eligible is True
    assert rl_exc.value.rate_limit_metadata["remaining_requests_rpd"] == 0
    assert rl_exc.value.rate_limit_metadata["limit_tokens_tpm"] == 8000

    # 429 Transient RPM with short Retry-After -> retries once and succeeds
    attempt_counter = 0

    async def transient_429_then_ok(**_kw: Any) -> Any:
        nonlocal attempt_counter
        attempt_counter += 1
        if attempt_counter == 1:
            raise groq.RateLimitError(
                "RPM limit reached",
                response=_make_httpx_response(
                    429,
                    {"x-ratelimit-remaining-requests": "50", "retry-after": "0.05"},
                ),
                body={},
            )
        return _make_fake_groq_response(content='{"ok": true}')

    rpm_client = _FakeGroqClient(transient_429_then_ok)
    resp = await GroqProvider(api_key="gsk_test", max_retries=1, client=rpm_client).generate(req)
    assert resp.metadata["attempts"] == 2
    assert resp.metadata["retries"] == 1

    # 503 Overload -> retryable LLMProviderOverloadError
    overload_client = _FakeGroqClient(
        lambda **_kw: (_ for _ in ()).throw(
            groq.InternalServerError("overloaded", response=_make_httpx_response(503), body={})
        )
    )
    with pytest.raises(LLMProviderOverloadError):
        await GroqProvider(api_key="gsk_test", max_retries=0, client=overload_client).generate(req)

    # Connection error -> LLMProviderUnavailableError
    conn_client = _FakeGroqClient(
        lambda **_kw: (_ for _ in ()).throw(
            groq.APIConnectionError(request=httpx.Request("POST", "https://api.groq.com"))
        )
    )
    with pytest.raises(LLMProviderUnavailableError):
        await GroqProvider(api_key="gsk_test", max_retries=0, client=conn_client).generate(req)


@pytest.mark.asyncio
async def test_groq_cancellation_timeout_and_close() -> None:
    async def slow_handler(**_kw: Any) -> Any:
        await asyncio.sleep(5.0)
        return _make_fake_groq_response(content='{"ok": true}')

    client = _FakeGroqClient(slow_handler)
    provider = GroqProvider(
        api_key="gsk_test",
        request_timeout=0.15,
        max_retries=0,
        client=client,
    )
    req = LLMRequest(
        messages=[ChatMessage(role=MessageRole.USER, content="slow")],
        model="openai/gpt-oss-20b",
    )

    with pytest.raises(LLMTimeoutError):
        await provider.generate(req)

    # Cancellation during active await propagates immediately without retry
    task = asyncio.create_task(provider.generate(req))
    await asyncio.sleep(0.03)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    # Owned client close
    owned = GroqProvider(api_key="gsk_test")
    await owned.close()


# ---------------------------------------------------------------------------
# Health Check, Status Endpoint & Orchestration Integration Tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_groq_health_check_and_status_endpoint(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def ok_gen(**_kw: Any) -> Any:
        return _make_fake_groq_response(content='{"status": "ready"}')

    fake_client = _FakeGroqClient(ok_gen)
    provider = GroqProvider(api_key="gsk_secret_do_not_leak", client=fake_client)

    # Before generation: metadata ready, generation unverified, zero completions calls
    h1 = await provider.health_check()
    assert h1.available is True
    assert h1.provider == "groq"
    assert h1.status == "ready"
    assert h1.metadata["generation_status"] == "unverified"
    assert len(fake_client.completions.calls) == 0

    await provider.generate(
        LLMRequest(
            messages=[ChatMessage(role=MessageRole.USER, content="hi")],
            model="openai/gpt-oss-20b",
        )
    )
    h2 = await provider.health_check()
    assert h2.metadata["generation_status"] == "verified"

    # Override dependency to verify /api/v1/analysis/status reports cloud + no key leak
    from app.api.v1.analysis import get_llm_provider
    from app.main import app

    app.dependency_overrides[get_llm_provider] = lambda: provider
    try:
        resp = await client.get("/api/v1/analysis/status")
        assert resp.status_code == 200
        body = resp.json()
        assert body["analysis_available"] is True
        assert body["provider"] == "groq"
        assert body["model"] == "openai/gpt-oss-20b"
        assert body["processing_mode"] == "cloud"
        assert "gsk_secret_do_not_leak" not in resp.text
    finally:
        app.dependency_overrides.pop(get_llm_provider, None)


@pytest.mark.asyncio
async def test_groq_orchestration_integration_with_mocked_sdk(tmp_path: Any) -> None:
    parquet_path = tmp_path / "sales.parquet"
    conn = duckdb.connect()
    conn.execute(
        "CREATE TABLE sales AS SELECT * FROM "
        "(VALUES ('North', 100), ('South', 250), ('North', 50)) AS t(region, amount)"
    )
    conn.execute(f"COPY sales TO '{parquet_path}' (FORMAT PARQUET)")
    conn.close()

    plan_json = json.dumps(
        {
            "status": "ready",
            "intent": "Sum sales amount by region",
            "operation": "grouped_aggregation",
            "referenced_columns": ["region", "amount"],
            "sql": (
                'SELECT "region", SUM("amount") AS total_amount '
                'FROM dataset GROUP BY "region" ORDER BY total_amount DESC'
            ),
            "assumptions": [],
            "clarification_question": None,
            "unsupported_reason": None,
        }
    )
    summary_json = json.dumps(
        {
            "summary": "South leads with 250 total amount, followed by North with 150.",
            "key_findings": ["South total_amount is 250", "North total_amount is 150"],
            "data_points": {"South": 250, "North": 150},
            "claims": [],
        }
    )

    responses = [plan_json, summary_json]

    async def orchestration_handler(**_kw: Any) -> Any:
        txt = responses.pop(0) if responses else summary_json
        return _make_fake_groq_response(content=txt)

    cfg = Settings(
        _env_file=None,  # type: ignore[call-arg]
        llm_provider="groq",
        llm_model="openai/gpt-oss-20b",
        groq_api_key="gsk_test",
    )
    provider = create_llm_provider(cfg, client=_FakeGroqClient(orchestration_handler))

    ctx = DatasetAnalyticalContext(
        dataset_name="Sales",
        row_count=3,
        column_count=2,
        columns=[
            ColumnContext(name="region", logical_type="categorical", physical_type="VARCHAR"),
            ColumnContext(name="amount", logical_type="numeric", physical_type="BIGINT"),
        ],
    )

    planner = AnalyticalPlanner(provider=provider, model=cfg.llm_model)
    plan, meta = await planner.plan("What is total amount by region?", ctx)
    assert isinstance(plan, StructuredAnalyticalPlan)
    assert plan.status == "ready"
    assert meta["provider"] == "groq"

    responses.clear()
    responses.extend([plan_json, summary_json])
    tracer = WorkflowTracer()
    budget = WorkflowBudgetTracker(settings=cfg)
    graph = build_analytical_workflow_graph(
        llm_provider=provider,
        settings=cfg,
        supervisor=SupervisorAgent(provider=provider, model=cfg.llm_model),
        clarification_agent=ClarificationAgent(),
        planner=AnalyticalPlanner(provider=provider, model=cfg.llm_model),
        validator=SQLSecurityValidator(),
        executor=RestrictedQueryExecutor(),
        interpreter=ResultInterpreterAgent(provider=provider, model=cfg.llm_model),
        verifier=EvidenceVerificationService(),
        tracer=tracer,
        budget=budget,
    )
    result = await graph.ainvoke(
        {
            "question": "What is total amount by region?",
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
    assert result["evidence"].provider == "groq"
    assert result["evidence"].model == "openai/gpt-oss-20b"
    assert result["query_rows"] == [["South", 250], ["North", 150]]
