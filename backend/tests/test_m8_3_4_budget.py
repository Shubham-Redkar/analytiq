"""M8.3.4 Persistent Global Provider Budgets, Concurrency, Reconciliation & Failover Tests."""

import asyncio
import json
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import duckdb
import pytest
from app.api.v1.analysis import get_llm_provider
from app.core.config import Settings, get_settings
from app.core.security import generate_session_token, hash_session_token
from app.llm import (
    ChatMessage,
    CircuitBreaker,
    CircuitState,
    FailoverLLMRouter,
    LLMHealthStatus,
    LLMProvider,
    LLMProviderUnavailableError,
    LLMRequest,
    LLMResponse,
    MessageRole,
)
from app.llm.budgets.contracts import (
    DailyResetMode,
    ProviderBudgetExhaustedError,
    ProviderBudgetUnavailableError,
    ProviderRequestTooLargeError,
    TokenAccountingMode,
)
from app.llm.budgets.estimation import estimate_request_tokens
from app.llm.budgets.policy import build_provider_budget_policy, compute_window_boundaries
from app.llm.budgets.service import ProviderBudgetService
from app.llm.routing.contracts import RoutingContext, routing_context_scope
from app.main import app
from app.models.dataset import Dataset
from app.models.provider_budget import (
    ProviderAttemptStatus,
    ProviderBudgetScope,
    ProviderUsageAttempt,
)
from app.models.session import Session as AuthSession
from app.models.user import User
from app.services.storage import storage_service
from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

from tests.conftest import get_test_session_factory


class _ScriptedLLM(LLMProvider):
    """Deterministic scripted LLM provider for budget & failover tests."""

    def __init__(self, name: str, model: str, handler: Any) -> None:
        self.name = name
        self.model = model
        self._handler = handler
        self.calls = 0

    async def generate(self, request: LLMRequest) -> LLMResponse:
        self.calls += 1
        res = self._handler(request)
        if asyncio.iscoroutine(res):
            return await res
        return res

    async def health_check(self) -> LLMHealthStatus:
        return LLMHealthStatus(
            available=True,
            provider=self.name,
            model=self.model,
            status="ready",
            metadata={"processing_mode": "cloud" if self.name in ("gemini", "groq") else "local"},
        )

    async def close(self) -> None:
        return None


def _base_prod_kwargs(**overrides: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "_env_file": None,
        "environment": "production",
        "postgres_password": "prod_pg_password_123",
        "cookie_secure": True,
        "secret_key": "a-very-strong-production-secret-key-at-least-32-chars",
        "cors_origins": ["https://app.analytiq.example"],
        "llm_provider": "groq",
        "llm_model": "openai/gpt-oss-20b",
        "groq_api_key": "test-groq-placeholder",
        "gemini_api_key": "test-gemini-placeholder",
        "llm_failover_enabled": False,
        "llm_global_budget_enabled": True,
        "groq_budget_rpm": 24,
        "groq_budget_rpd": 800,
        "groq_budget_tpm": 6400,
        "groq_budget_tpd": 160000,
        "groq_budget_account_rpm": 30,
        "groq_budget_account_rpd": 1000,
        "groq_budget_account_tpm": 8000,
        "groq_budget_account_tpd": 200000,
    }
    data.update(overrides)
    return data


def _dev_groq_settings(**overrides: Any) -> Settings:
    data: dict[str, Any] = {
        "_env_file": None,
        "environment": "development",
        "llm_provider": "groq",
        "llm_model": "openai/gpt-oss-20b",
        "groq_api_key": "test-groq-placeholder",
        "llm_failover_enabled": False,
        "llm_global_budget_enabled": True,
        "groq_budget_rpm": 24,
        "groq_budget_rpd": 800,
        "groq_budget_tpm": 6400,
        "groq_budget_tpd": 160000,
        "groq_budget_account_rpm": 30,
        "groq_budget_account_rpd": 1000,
        "groq_budget_account_tpm": 8000,
        "groq_budget_account_tpd": 200000,
    }
    data.update(overrides)
    return Settings(**data)


def _make_request(prompt: str = "Total revenue by region?", max_tokens: int = 256) -> LLMRequest:
    return LLMRequest(
        messages=[
            ChatMessage(role=MessageRole.SYSTEM, content="Plan read-only DuckDB SQL."),
            ChatMessage(role=MessageRole.USER, content=prompt),
        ],
        model="openai/gpt-oss-20b",
        max_tokens=max_tokens,
        temperature=0.0,
    )


async def _create_user_and_dataset(
    db: AsyncSession,
    tmp_path: Path,
    *,
    email: str,
) -> tuple[User, Dataset, Path]:
    user = User(
        email=email,
        password_hash="hashed-pw",
        display_name="Budget Tester",
    )
    db.add(user)
    await db.flush()
    ds_id = uuid.uuid4()
    parquet_path = tmp_path / f"{ds_id}.parquet"
    conn = duckdb.connect()
    conn.sql(
        "SELECT * FROM (VALUES ('North', 100.0), ('South', 200.0)) AS t(region, revenue)"
    ).to_parquet(str(parquet_path))
    conn.close()
    dataset = Dataset(
        id=ds_id,
        owner_id=user.id,
        name="budget_sales.csv",
        original_filename="budget_sales.csv",
        file_format="csv",
        file_size_bytes=256,
        row_count=2,
        column_count=2,
        status="ready",
        storage_key=f"datasets/{ds_id}.parquet",
        schema_json={
            "columns": [
                {"name": "region", "dtype": "object", "semantic_type": "dimension"},
                {"name": "revenue", "dtype": "float64", "semantic_type": "measure"},
            ]
        },
        profile_json={"columns": {}},
    )
    db.add(dataset)
    await db.commit()
    return user, dataset, parquet_path


def test_budget_config_validation_and_provider_policies() -> None:
    """Validate production guardrails, account ceiling caps, and Ollama exclusion."""
    assert Settings(**_base_prod_kwargs()).llm_global_budget_enabled is True

    with pytest.raises(ValueError, match="LLM_GLOBAL_BUDGET_ENABLED"):
        Settings(**_base_prod_kwargs(llm_global_budget_enabled=False))

    with pytest.raises(ValueError, match="GROQ_BUDGET_\\*"):
        Settings(**_base_prod_kwargs(groq_budget_rpm=None))

    with pytest.raises(ValueError, match="GEMINI_BUDGET_RPM"):
        Settings(
            **_base_prod_kwargs(
                llm_provider="gemini",
                llm_model="gemini-3.5-flash-lite",
                gemini_budget_rpm=None,
                gemini_budget_rpd=None,
                gemini_budget_tpm=None,
            )
        )

    # Unverified Gemini cannot hide behind active failover fallback in production either
    with pytest.raises(ValueError, match="GEMINI_BUDGET_RPM"):
        Settings(
            **_base_prod_kwargs(
                llm_provider="groq",
                llm_model="openai/gpt-oss-20b",
                llm_failover_enabled=True,
                llm_fallback_provider="gemini",
                llm_fallback_model="gemini-3.5-flash-lite",
                gemini_budget_rpm=None,
            )
        )

    with pytest.raises(ValueError, match="cannot exceed verified account ceiling"):
        Settings(**_base_prod_kwargs(groq_budget_rpm=35, groq_budget_account_rpm=30))

    ollama_policy = build_provider_budget_policy(
        provider_name="ollama",
        model_name="qwen2.5:7b",
        settings=_dev_groq_settings(),
    )
    assert ollama_policy.applies is False
    assert ollama_policy.enforced is False

    unverified_gemini = build_provider_budget_policy(
        provider_name="gemini",
        model_name="gemini-3.5-flash-lite",
        settings=_dev_groq_settings(),
    )
    assert unverified_gemini.verification_status == "unverified"
    assert unverified_gemini.enforced is False


def test_window_boundaries_utc_and_pacific_dst() -> None:
    """Verify UTC midnight and Pacific midnight boundaries across PST and PDT."""
    # UTC midnight boundary
    utc_late = datetime(2026, 12, 8, 23, 59, 59, tzinfo=UTC)
    _, _, d_start, d_next = compute_window_boundaries(utc_late, DailyResetMode.UTC_MIDNIGHT)
    assert d_start == datetime(2026, 12, 8, 0, 0, 0, tzinfo=UTC)
    assert d_next == datetime(2026, 12, 9, 0, 0, 0, tzinfo=UTC)

    # Pacific Standard Time (UTC-8 in December): midnight PT is 08:00 UTC
    pst_before = datetime(2026, 12, 8, 7, 59, 59, tzinfo=UTC)
    _, _, p_start, p_next = compute_window_boundaries(pst_before, DailyResetMode.PACIFIC_MIDNIGHT)
    assert p_start == datetime(2026, 12, 7, 8, 0, 0, tzinfo=UTC)
    assert p_next == datetime(2026, 12, 8, 8, 0, 0, tzinfo=UTC)

    pst_after = datetime(2026, 12, 8, 8, 0, 0, tzinfo=UTC)
    _, _, p2_start, p2_next = compute_window_boundaries(pst_after, DailyResetMode.PACIFIC_MIDNIGHT)
    assert p2_start == datetime(2026, 12, 8, 8, 0, 0, tzinfo=UTC)
    assert p2_next == datetime(2026, 12, 9, 8, 0, 0, tzinfo=UTC)

    # Pacific Daylight Time (UTC-7 in July): midnight PT is 07:00 UTC
    pdt_before = datetime(2026, 7, 8, 6, 59, 59, tzinfo=UTC)
    _, _, pdt_start, pdt_next = compute_window_boundaries(
        pdt_before, DailyResetMode.PACIFIC_MIDNIGHT
    )
    assert pdt_start == datetime(2026, 7, 7, 7, 0, 0, tzinfo=UTC)
    assert pdt_next == datetime(2026, 7, 8, 7, 0, 0, tzinfo=UTC)


def test_conservative_token_estimation_and_oversized_check() -> None:
    """Verify estimation scaling with prompt/schema/output ceiling and INPUT_ONLY mode."""
    short_req = _make_request("Sum sales", max_tokens=128)
    long_req = LLMRequest(
        messages=[
            ChatMessage(
                role=MessageRole.SYSTEM,
                content="Column schema: " + ", ".join(f"col_{i}" for i in range(120)),
            ),
            ChatMessage(role=MessageRole.USER, content="Analyze quarterly cohort retention " * 25),
        ],
        model="openai/gpt-oss-20b",
        response_schema={"type": "object", "properties": {"sql": {"type": "string"}}},
        max_tokens=1024,
    )

    short_est = estimate_request_tokens(
        short_req,
        provider_name="groq",
        accounting_mode=TokenAccountingMode.TOTAL,
        safety_margin_ratio=1.15,
    )
    long_est = estimate_request_tokens(
        long_req,
        provider_name="groq",
        accounting_mode=TokenAccountingMode.TOTAL,
        safety_margin_ratio=1.15,
    )
    long_est_no_margin = estimate_request_tokens(
        long_req,
        provider_name="groq",
        accounting_mode=TokenAccountingMode.TOTAL,
        safety_margin_ratio=1.0,
    )
    assert long_est.estimated_input_tokens > short_est.estimated_input_tokens
    assert long_est.estimated_input_tokens > long_est_no_margin.estimated_input_tokens
    assert long_est.reserved_output_tokens == 1024
    assert long_est.reserved_token_units == long_est.estimated_input_tokens + 1024

    input_only_est = estimate_request_tokens(
        short_req,
        provider_name="gemini",
        accounting_mode=TokenAccountingMode.INPUT_ONLY,
        safety_margin_ratio=1.15,
    )
    assert input_only_est.reserved_token_units < short_est.reserved_token_units


async def test_oversized_and_multidimensional_limits_and_recovery(
    db_session: AsyncSession,
) -> None:
    """Test oversized rejection, RPM/TPM/RPD/TPD blocking, and recovery retry_at."""
    sf = get_test_session_factory()
    svc = ProviderBudgetService()

    # 1. Single oversized request blocked immediately before dispatch
    tiny_tpm = _dev_groq_settings(groq_budget_tpm=200, groq_budget_tpd=50000)
    with pytest.raises(ProviderRequestTooLargeError) as exc_info:
        await svc.reserve_attempt(
            sf,
            provider_name="groq",
            model_name="openai/gpt-oss-20b",
            request=_make_request("Very long analytical prompt " * 20, max_tokens=512),
            workflow_request_id="wf-big",
            operation_id="op-big",
            attempt_id="att-big",
            attempt_number=1,
            stage="planner",
            settings=tiny_tpm,
        )
    assert exc_info.value.dimension == "tpm"

    # 2. Check RPM exhaustion specifically
    rpm_cfg = _dev_groq_settings(
        groq_budget_rpm=2, groq_budget_rpd=100, groq_budget_tpm=6400, groq_budget_tpd=100000
    )
    for i in range(2):
        res = await svc.reserve_attempt(
            sf,
            provider_name="groq",
            model_name="openai/gpt-oss-20b",
            request=_make_request("Count rows", max_tokens=64),
            workflow_request_id=f"wf-rpm-{i}",
            operation_id=f"op-rpm-{i}",
            attempt_id=f"att-rpm-{i}",
            attempt_number=1,
            stage="planner",
            settings=rpm_cfg,
        )
        assert res is not None
        await svc.authorize_dispatch_and_charge_user(sf, provider_reservation=res)
        await svc.reconcile_attempt(
            sf,
            reservation=res,
            outcome="success",
            response=LLMResponse(
                content="ok",
                provider="groq",
                model="openai/gpt-oss-20b",
                input_tokens=20,
                output_tokens=10,
                metadata={"total_tokens": 30},
            ),
            settings=rpm_cfg,
        )

    with pytest.raises(ProviderBudgetExhaustedError) as rpm_err:
        await svc.reserve_attempt(
            sf,
            provider_name="groq",
            model_name="openai/gpt-oss-20b",
            request=_make_request("Count rows", max_tokens=64),
            workflow_request_id="wf-rpm-blocked",
            operation_id="op-rpm-blocked",
            attempt_id="att-rpm-blocked",
            attempt_number=1,
            stage="planner",
            settings=rpm_cfg,
        )
    assert "rpm" in rpm_err.value.limiting_dimensions
    assert rpm_err.value.retry_at is not None
    assert (rpm_err.value.retry_after_seconds or 0) >= 1

    # 3. Check TPD exhaustion specifically (fresh high-RPM/RPD/TPM, tight TPD)
    tpd_cfg = _dev_groq_settings(
        groq_budget_scope_key="groq:tpd_test",
        groq_budget_rpm=24,
        groq_budget_rpd=100,
        groq_budget_tpm=500,
        groq_budget_tpd=600,
    )
    res_tpd = await svc.reserve_attempt(
        sf,
        provider_name="groq",
        model_name="openai/gpt-oss-20b",
        request=_make_request("Sum revenue", max_tokens=128),
        workflow_request_id="wf-tpd-1",
        operation_id="op-tpd-1",
        attempt_id="att-tpd-1",
        attempt_number=1,
        stage="planner",
        settings=tpd_cfg,
    )
    assert res_tpd is not None
    await svc.authorize_dispatch_and_charge_user(sf, provider_reservation=res_tpd)
    await svc.reconcile_attempt(
        sf,
        reservation=res_tpd,
        outcome="success",
        response=LLMResponse(
            content="ok",
            provider="groq",
            model="openai/gpt-oss-20b",
            input_tokens=300,
            output_tokens=200,
            metadata={"total_tokens": 500},
        ),
        settings=tpd_cfg,
    )

    with pytest.raises(ProviderBudgetExhaustedError) as tpd_err:
        await svc.reserve_attempt(
            sf,
            provider_name="groq",
            model_name="openai/gpt-oss-20b",
            request=_make_request("Sum revenue again", max_tokens=128),
            workflow_request_id="wf-tpd-2",
            operation_id="op-tpd-2",
            attempt_id="att-tpd-2",
            attempt_number=1,
            stage="planner",
            settings=tpd_cfg,
        )
    assert "tpd" in tpd_err.value.limiting_dimensions

    # 4. Check RPD exhaustion specifically (fresh scope with tight RPD)
    rpd_cfg = _dev_groq_settings(
        groq_budget_scope_key="groq:rpd_test",
        groq_budget_rpm=24,
        groq_budget_rpd=1,
        groq_budget_tpm=6400,
        groq_budget_tpd=100000,
    )
    res_rpd = await svc.reserve_attempt(
        sf,
        provider_name="groq",
        model_name="openai/gpt-oss-20b",
        request=_make_request("Row count?", max_tokens=64),
        workflow_request_id="wf-rpd-1",
        operation_id="op-rpd-1",
        attempt_id="att-rpd-1",
        attempt_number=1,
        stage="planner",
        settings=rpd_cfg,
    )
    assert res_rpd is not None
    await svc.authorize_dispatch_and_charge_user(sf, provider_reservation=res_rpd)
    await svc.reconcile_attempt(sf, reservation=res_rpd, outcome="success", settings=rpd_cfg)
    with pytest.raises(ProviderBudgetExhaustedError) as rpd_err:
        await svc.reserve_attempt(
            sf,
            provider_name="groq",
            model_name="openai/gpt-oss-20b",
            request=_make_request("Row count 2?", max_tokens=64),
            workflow_request_id="wf-rpd-2",
            operation_id="op-rpd-2",
            attempt_id="att-rpd-2",
            attempt_number=1,
            stage="planner",
            settings=rpd_cfg,
        )
    assert "rpd" in rpd_err.value.limiting_dimensions


async def test_reconciliation_reasoning_unknown_overrun_and_idempotency(
    db_session: AsyncSession,
) -> None:
    """Verify reasoning-safe accounting, unknown-usage fallback, overrun, and idempotency."""
    sf = get_test_session_factory()
    svc = ProviderBudgetService()
    cfg = _dev_groq_settings(groq_budget_tpm=6400, groq_budget_tpd=100000)

    # A. Groq with reasoning tokens: total_tokens is authoritative (do not add reasoning twice)
    r_groq = await svc.reserve_attempt(
        sf,
        provider_name="groq",
        model_name="openai/gpt-oss-20b",
        request=_make_request("Test reasoning", max_tokens=256),
        workflow_request_id="wf-rec-1",
        operation_id="op-rec-1",
        attempt_id="att-rec-1",
        attempt_number=1,
        stage="planner",
        settings=cfg,
    )
    assert r_groq is not None
    await svc.authorize_dispatch_and_charge_user(sf, provider_reservation=r_groq)
    await svc.reconcile_attempt(
        sf,
        reservation=r_groq,
        outcome="success",
        response=LLMResponse(
            content="ok",
            provider="groq",
            model="openai/gpt-oss-20b",
            input_tokens=50,
            output_tokens=100,
            metadata={"reasoning_tokens": 40, "total_tokens": 150},
        ),
        settings=cfg,
    )
    # Repeat reconcile must be idempotent no-op
    await svc.reconcile_attempt(
        sf,
        reservation=r_groq,
        outcome="success",
        response=LLMResponse(
            content="ok",
            provider="groq",
            model="openai/gpt-oss-20b",
            input_tokens=999,
            output_tokens=999,
            metadata={"total_tokens": 1998},
        ),
        settings=cfg,
    )

    # B. Unknown provider usage retains conservative estimate, never 0
    r_unk = await svc.reserve_attempt(
        sf,
        provider_name="groq",
        model_name="openai/gpt-oss-20b",
        request=_make_request("Test unknown", max_tokens=128),
        workflow_request_id="wf-rec-2",
        operation_id="op-rec-2",
        attempt_id="att-rec-2",
        attempt_number=1,
        stage="interpreter",
        settings=cfg,
    )
    assert r_unk is not None
    await svc.authorize_dispatch_and_charge_user(sf, provider_reservation=r_unk)
    await svc.reconcile_attempt(
        sf,
        reservation=r_unk,
        outcome="error",
        response=None,
        error_category="timeout",
        settings=cfg,
    )

    # C. Actual overrun flagged cleanly
    r_over = await svc.reserve_attempt(
        sf,
        provider_name="groq",
        model_name="openai/gpt-oss-20b",
        request=_make_request("Test overrun", max_tokens=64),
        workflow_request_id="wf-rec-3",
        operation_id="op-rec-3",
        attempt_id="att-rec-3",
        attempt_number=1,
        stage="planner",
        settings=cfg,
    )
    assert r_over is not None
    await svc.authorize_dispatch_and_charge_user(sf, provider_reservation=r_over)
    await svc.reconcile_attempt(
        sf,
        reservation=r_over,
        outcome="success",
        response=LLMResponse(
            content="ok",
            provider="groq",
            model="openai/gpt-oss-20b",
            input_tokens=1500,
            output_tokens=500,
            metadata={"total_tokens": 2000},
        ),
        settings=cfg,
    )

    rows = (
        (
            await db_session.execute(
                select(ProviderUsageAttempt).order_by(ProviderUsageAttempt.attempt_id)
            )
        )
        .scalars()
        .all()
    )
    by_id = {row.attempt_id: row for row in rows}
    assert by_id["att-rec-1"].accounted_token_units == 150
    assert by_id["att-rec-1"].estimation_overrun is False
    assert by_id["att-rec-2"].usage_available is False
    assert by_id["att-rec-2"].accounted_token_units == r_unk.reserved_token_units
    assert by_id["att-rec-2"].accounted_token_units > 0
    assert by_id["att-rec-3"].estimation_overrun is True
    assert by_id["att-rec-3"].accounted_token_units == 2000

    diag = await svc.get_diagnostics(
        db_session,
        provider_name="groq",
        model_name="openai/gpt-oss-20b",
        settings=cfg,
    )
    assert diag.unknown_usage_attempts == 1
    assert diag.estimation_overruns == 1
    assert diag.daily_accounted_requests == 3


async def test_postgresql_concurrency_cross_user_isolation_and_retention(
    db_session: AsyncSession,
    tmp_path: Path,
) -> None:
    """Verify 20-task PostgreSQL lock serialization, deletion independence, and retention."""
    sf = get_test_session_factory()
    svc = ProviderBudgetService()
    cfg = _dev_groq_settings(
        groq_budget_rpm=5,
        groq_budget_rpd=100,
        groq_budget_tpm=6400,
        groq_budget_tpd=100000,
    )

    # Create 5 real users
    users: list[User] = []
    for idx in range(5):
        u = User(
            email=f"pool_user_{idx}@example.com",
            password_hash="pw",
            display_name=f"Pool User {idx}",
        )
        db_session.add(u)
        users.append(u)
    await db_session.commit()

    barrier = asyncio.Barrier(20)

    async def _attempt(i: int) -> str:
        await barrier.wait()
        try:
            res = await svc.reserve_attempt(
                sf,
                provider_name="groq",
                model_name="openai/gpt-oss-20b",
                request=_make_request(f"Concurrent query {i}", max_tokens=64),
                workflow_request_id=f"wf-conc-{i}",
                operation_id=f"op-conc-{i}",
                attempt_id=f"att-conc-{i}",
                attempt_number=1,
                stage="planner",
                settings=cfg,
            )
            assert res is not None
            await svc.authorize_dispatch_and_charge_user(sf, provider_reservation=res)
            await svc.reconcile_attempt(
                sf,
                reservation=res,
                outcome="success",
                response=LLMResponse(
                    content="ok",
                    provider="groq",
                    model="openai/gpt-oss-20b",
                    input_tokens=20,
                    output_tokens=10,
                    metadata={"total_tokens": 30},
                ),
                settings=cfg,
            )
            return "admitted"
        except ProviderBudgetExhaustedError:
            return "exhausted"

    outcomes = await asyncio.gather(*(_attempt(i) for i in range(20)))
    assert outcomes.count("admitted") == 5
    assert outcomes.count("exhausted") == 15

    # Delete user 0 — global provider attempts & counts must remain completely intact
    await db_session.delete(users[0])
    await db_session.commit()

    remaining_attempts = (
        await db_session.execute(select(func.count()).select_from(ProviderUsageAttempt))
    ).scalar_one()
    assert remaining_attempts == 5

    # Insert one expired historical row and verify purge_expired_records removes only it
    scope = (
        await db_session.execute(
            select(ProviderBudgetScope).where(ProviderBudgetScope.scope_key == "groq:default_org")
        )
    ).scalar_one()
    old_ts = datetime.now(UTC) - timedelta(days=30)
    db_session.add(
        ProviderUsageAttempt(
            budget_scope_id=scope.id,
            provider="groq",
            model="openai/gpt-oss-20b",
            workflow_request_id="wf-expired",
            operation_id="op-expired",
            attempt_id="att-expired",
            attempt_number=1,
            stage="planner",
            status=ProviderAttemptStatus.RECONCILED.value,
            reserved_request_units=1,
            reserved_input_tokens=10,
            reserved_output_tokens=10,
            reserved_token_units=20,
            accounted_request_units=1,
            accounted_token_units=20,
            dispatched_at=old_ts,
            reconciled_at=old_ts,
            reservation_expires_at=old_ts,
            created_at=old_ts,
            updated_at=old_ts,
        )
    )
    await db_session.commit()

    purged = await svc.purge_expired_records(db_session, settings=cfg, batch_size=100)
    await db_session.commit()
    assert purged == 1
    still_there = (
        await db_session.execute(select(func.count()).select_from(ProviderUsageAttempt))
    ).scalar_one()
    assert still_there == 5


async def test_failover_circuit_isolation_and_endpoint_budget_coordination(
    client: AsyncClient,
    db_session: AsyncSession,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify failover, half-open probe release, HTTP 503/SSE denial, and interp fallback."""
    sf = get_test_session_factory()
    user_a, ds_a, pq_a = await _create_user_and_dataset(
        db_session, tmp_path, email="budget_user_a@example.com"
    )
    user_b, ds_b, pq_b = await _create_user_and_dataset(
        db_session, tmp_path, email="budget_user_b@example.com"
    )

    token_a = generate_session_token()
    token_b = generate_session_token()
    db_session.add_all(
        [
            AuthSession(
                user_id=user_a.id,
                token_hash=hash_session_token(token_a),
                expires_at=datetime.now(UTC) + timedelta(hours=1),
            ),
            AuthSession(
                user_id=user_b.id,
                token_hash=hash_session_token(token_b),
                expires_at=datetime.now(UTC) + timedelta(hours=1),
            ),
        ]
    )
    await db_session.commit()

    def _ok_handler(provider_name: str, model_name: str) -> Any:
        def _inner(req: LLMRequest) -> LLMResponse:
            prompt_text = " ".join(m.content for m in req.messages).lower()
            if "summary" in prompt_text or "key_findings" in prompt_text:
                return LLMResponse(
                    content=json.dumps(
                        {
                            "summary": "Total revenue is 300.",
                            "key_findings": ["Total revenue is 300."],
                            "follow_up_questions": [],
                        }
                    ),
                    provider=provider_name,
                    model=model_name,
                    input_tokens=40,
                    output_tokens=20,
                    metadata={"total_tokens": 60},
                )
            return LLMResponse(
                content=json.dumps(
                    {
                        "status": "ready",
                        "intent": "Total revenue",
                        "sql": "SELECT SUM(revenue) AS total_rev FROM dataset",
                    }
                ),
                provider=provider_name,
                model=model_name,
                input_tokens=40,
                output_tokens=20,
                metadata={"total_tokens": 60},
            )

        return _inner

    # 1. Primary (Gemini) has RPM=1, Fallback (Groq) has RPM=3; half-open probe releases if denied
    tight_settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        environment="development",
        llm_provider="gemini",
        llm_model="gemini-3.5-flash-lite",
        gemini_api_key="test-gemini-placeholder",
        llm_failover_enabled=True,
        llm_fallback_provider="groq",
        llm_fallback_model="openai/gpt-oss-20b",
        groq_api_key="test-groq-placeholder",
        llm_global_budget_enabled=True,
        gemini_budget_rpm=1,
        gemini_budget_rpd=10,
        gemini_budget_tpm=50000,
        gemini_budget_tpd=100000,
        groq_budget_rpm=3,
        groq_budget_rpd=10,
        groq_budget_tpm=6400,
        groq_budget_tpd=100000,
        analysis_user_quota_enabled=True,
        analysis_user_quota_limit=10,
    )
    app.dependency_overrides[get_settings] = lambda: tight_settings

    primary = _ScriptedLLM(
        "gemini", "gemini-3.5-flash-lite", _ok_handler("gemini", "gemini-3.5-flash-lite")
    )
    fallback = _ScriptedLLM("groq", "openai/gpt-oss-20b", _ok_handler("groq", "openai/gpt-oss-20b"))
    cb = CircuitBreaker(
        provider_name="gemini",
        model_name="gemini-3.5-flash-lite",
        failure_threshold=2,
        initial_cooldown_seconds=30.0,
    )
    fb_cb = CircuitBreaker(
        provider_name="groq",
        model_name="openai/gpt-oss-20b",
        failure_threshold=2,
        initial_cooldown_seconds=30.0,
    )
    router = FailoverLLMRouter(
        primary_provider=primary,
        fallback_provider=fallback,
        primary_name="gemini",
        primary_model="gemini-3.5-flash-lite",
        fallback_name="groq",
        fallback_model="openai/gpt-oss-20b",
        primary_breaker=cb,
        fallback_breaker=fb_cb,
    )

    monkeypatch.setattr(
        storage_service,
        "get_parquet_file_path",
        lambda ds_id: pq_a if str(ds_id) == str(ds_a.id) else pq_b,
    )
    app.dependency_overrides[get_llm_provider] = lambda: router

    try:
        # Router-level check: exhaust primary RPM (1), then second call routes to fallback WITHOUT
        # incrementing primary failure_streak or tripping circuit breaker
        svc = ProviderBudgetService()
        ctx1 = RoutingContext(
            request_id="wf-fo-1",
            budget_service=svc,
            budget_session_factory=sf,
            budget_settings=tight_settings,
        )
        ctx1.stage = "planner"
        with routing_context_scope(ctx1):
            await router.generate(_make_request("First router call", max_tokens=64))
        assert primary.calls == 1
        assert fallback.calls == 0

        ctx2 = RoutingContext(
            request_id="wf-fo-2",
            budget_service=svc,
            budget_session_factory=sf,
            budget_settings=tight_settings,
        )
        ctx2.stage = "planner"
        with routing_context_scope(ctx2):
            resp2 = await router.generate(
                _make_request("Second router call routes to fallback", max_tokens=64)
            )
        assert fallback.calls == 1
        assert resp2.metadata["fallback_reason"] == "primary_budget_exhausted"
        cb_snap = await cb.snapshot()
        assert cb_snap["circuit_state"] == CircuitState.CLOSED.value
        assert cb_snap["consecutive_failures"] == 0

        # Half-open probe release check when primary budget is exhausted:
        # trip transient circuit locally, advance clock past cooldown, verify probe slot releases
        fake_now = 1000.0
        probe_cb = CircuitBreaker(
            provider_name="gemini",
            model_name="gemini-3.5-flash-lite",
            failure_threshold=1,
            initial_cooldown_seconds=1.0,
            clock=lambda: fake_now,
        )
        await probe_cb.record_failure(
            0, False, LLMProviderUnavailableError("transient", provider="gemini")
        )
        fake_now += 5.0
        probe_router = FailoverLLMRouter(
            primary_provider=primary,
            fallback_provider=fallback,
            primary_name="gemini",
            primary_model="gemini-3.5-flash-lite",
            fallback_name="groq",
            fallback_model="openai/gpt-oss-20b",
            primary_breaker=probe_cb,
            fallback_breaker=fb_cb,
        )
        ctx3 = RoutingContext(
            request_id="wf-fo-probe",
            budget_service=svc,
            budget_session_factory=sf,
            budget_settings=tight_settings,
        )
        ctx3.stage = "planner"
        with routing_context_scope(ctx3):
            resp_probe = await probe_router.generate(
                _make_request("Half-open denied routes cleanly", max_tokens=64)
            )
        assert resp_probe.metadata["fallback_reason"] == "primary_budget_exhausted"
        snap_after = await probe_cb.snapshot()
        assert snap_after["circuit_state"] == CircuitState.HALF_OPEN.value
        assert probe_cb._probe_in_flight is False
        assert snap_after["consecutive_failures"] == 1

        # Now both Gemini (1/1 RPM) and Groq still has 1 remaining -> User A runs /analysis:
        # Gemini denied -> Groq runs planner (1/2 -> 2/2) -> DuckDB executes -> Interpreter budget
        # on Gemini & Groq is NOW exhausted -> Interpreter deterministically falls back and
        # preserves SQL evidence while charging User A 1 query!
        client.cookies.set("analytiq_session", token_a)
        r_a = await client.post(
            f"/api/v1/datasets/{ds_a.id}/analysis",
            json={"question": "What is the total revenue?"},
            headers={"X-Idempotency-Key": "user-a-1"},
        )
        assert r_a.status_code == 200
        body_a = r_a.json()
        assert body_a["status"] == "completed"
        assert body_a["executed_sql"] is not None
        assert body_a["interpretation"]["summary"]
        assert body_a["evidence"]["provenance"]["interpretation_deterministic"] is True
        q_a = (await client.get("/api/v1/analysis/quota")).json()
        assert q_a["used"] == 1

        # Now BOTH providers are at RPM ceiling. Check /status shows capacity_limited & unavailable
        status_resp = (await client.get("/api/v1/analysis/status")).json()
        assert status_resp["analysis_available"] is False
        assert status_resp["availability"] == "capacity_limited"

        # User B still has 10/10 personal quota, submits /analysis -> 503 AI_CAPACITY_UNAVAILABLE
        # with user_quota_charged=False and User B quota remains 10/10!
        client.cookies.set("analytiq_session", token_b)
        calls_before_b = primary.calls + fallback.calls
        r_b_http = await client.post(
            f"/api/v1/datasets/{ds_b.id}/analysis",
            json={"question": "What is total revenue?"},
            headers={"X-Idempotency-Key": "user-b-http-1"},
        )
        assert r_b_http.status_code == 503
        detail_b = r_b_http.json()["detail"]
        assert detail_b["code"] == "AI_CAPACITY_UNAVAILABLE"
        assert detail_b["user_quota_charged"] is False
        assert detail_b["retry_at"] is not None
        assert primary.calls + fallback.calls == calls_before_b
        q_b = (await client.get("/api/v1/analysis/quota")).json()
        assert q_b["used"] == 0
        assert q_b["remaining"] == 10

        # Deterministic preflight stays unblocked & uncharged under capacity exhaustion
        r_b_prohibited = await client.post(
            f"/api/v1/datasets/{ds_b.id}/analysis",
            json={"question": "DROP TABLE dataset"},
            headers={"X-Idempotency-Key": "user-b-prohibited"},
        )
        assert r_b_prohibited.status_code == 200
        assert r_b_prohibited.json()["status"] == "prohibited"
        assert (await client.get("/api/v1/analysis/quota")).json()["used"] == 0

        # Pre-stream SSE rejection fails closed with 503 & 0 user quota charged
        r_b_sse_pre = await client.post(
            f"/api/v1/datasets/{ds_b.id}/analysis/stream",
            json={"question": "Revenue by region?"},
            headers={"X-Idempotency-Key": "user-b-sse-pre"},
        )
        assert r_b_sse_pre.status_code == 503
        assert r_b_sse_pre.json()["detail"]["code"] == "AI_CAPACITY_UNAVAILABLE"
        assert r_b_sse_pre.json()["detail"]["user_quota_charged"] is False
        assert (await client.get("/api/v1/analysis/quota")).json()["used"] == 0

        # Mid-stream SSE rejection (if budget exhausts right after stream opens)
        async def _no_precheck(*_args: Any, **_kwargs: Any) -> None:
            return None

        monkeypatch.setattr(
            "app.api.v1.analysis._check_prestream_shared_capacity",
            _no_precheck,
        )
        r_b_sse_mid = await client.post(
            f"/api/v1/datasets/{ds_b.id}/analysis/stream",
            json={"question": "Revenue by region?"},
            headers={"X-Idempotency-Key": "user-b-sse-mid"},
        )
        assert r_b_sse_mid.status_code == 200
        sse_events = [
            json.loads(line.removeprefix("data: "))
            for line in r_b_sse_mid.text.split("\n\n")
            if line.strip().startswith("data:")
        ]
        err_evts = [ev for ev in sse_events if ev.get("event_type") == "error"]
        assert len(err_evts) == 1
        assert err_evts[0]["status"] == "capacity_limited"
        assert err_evts[0]["payload"]["code"] == "AI_CAPACITY_UNAVAILABLE"
        assert err_evts[0]["payload"]["user_quota_charged"] is False
        assert (await client.get("/api/v1/analysis/quota")).json()["used"] == 0
    finally:
        app.dependency_overrides.pop(get_settings, None)
        app.dependency_overrides.pop(get_llm_provider, None)


async def test_fail_closed_on_budget_db_storage_failure(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify PostgreSQL error fails closed with ProviderBudgetUnavailableError and 0 dispatches."""
    sf = get_test_session_factory()
    svc = ProviderBudgetService()
    cfg = _dev_groq_settings()

    async def _broken_ensure(self: Any, tx_db: Any, *, scope_key: str, provider: str) -> Any:
        raise OperationalError("SELECT 1", {}, Exception("db connection dropped"))

    monkeypatch.setattr(ProviderBudgetService, "_ensure_and_lock_scope", _broken_ensure)
    provider = _ScriptedLLM("groq", "openai/gpt-oss-20b", lambda _r: None)

    with pytest.raises(ProviderBudgetUnavailableError):
        await svc.reserve_attempt(
            sf,
            provider_name="groq",
            model_name="openai/gpt-oss-20b",
            request=_make_request("Check storage failure", max_tokens=64),
            workflow_request_id="wf-dbfail",
            operation_id="op-dbfail",
            attempt_id="att-dbfail",
            attempt_number=1,
            stage="planner",
            settings=cfg,
        )
    assert provider.calls == 0
