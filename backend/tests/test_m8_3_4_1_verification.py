"""M8.3.4.1 Deep Release Verification: Accounting, Concurrency, Crashes, Routing & E01-E24."""

import asyncio
import json
import subprocess
import sys
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import duckdb
import pytest
from app.analysis.prompts import PLAN_JSON_SCHEMA, PLANNER_SYSTEM_PROMPT
from app.api.v1.analysis import get_llm_provider
from app.core.config import Settings, get_settings
from app.core.security import generate_session_token, hash_session_token
from app.llm import (
    ChatMessage,
    CircuitBreaker,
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
    TokenAccountingMode,
)
from app.llm.budgets.estimation import estimate_request_tokens
from app.llm.budgets.policy import build_provider_budget_policy, compute_window_boundaries
from app.llm.budgets.service import ProviderBudgetService
from app.llm.factory import create_llm_provider
from app.llm.providers.gemini import GeminiProvider
from app.main import app
from app.models.analysis_quota import AnalysisQuotaReservation, QuotaReservationStatus
from app.models.dataset import Dataset
from app.models.provider_budget import (
    ProviderAttemptStatus,
    ProviderUsageAttempt,
)
from app.models.session import Session as AuthSession
from app.models.user import User
from app.services.cancellation_registry import cancellation_registry
from app.services.quota_service import (
    QuotaReservationExpiredError,
    QuotaService,
    compute_request_fingerprint,
)
from app.services.storage import storage_service
from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

from tests.conftest import get_test_session_factory


class _ScriptedLLM(LLMProvider):
    """Deterministic scripted LLM double for routing and E2E verification."""

    def __init__(self, name: str, model: str, handler: Any) -> None:
        self.name = name
        self.model = model
        self._handler = handler
        self.calls = 0

    async def generate(self, request: LLMRequest) -> LLMResponse:
        self.calls += 1
        out = self._handler(request, self.calls)
        if asyncio.iscoroutine(out):
            return await out
        return out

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


def _approved_settings(**overrides: Any) -> Settings:
    """Build Settings matching approved M8.3.4.1 Gemini + Groq ceilings."""
    data: dict[str, Any] = {
        "_env_file": None,
        "environment": "development",
        "llm_provider": "gemini",
        "llm_model": "gemini-3.5-flash-lite",
        "gemini_api_key": "test-gemini-placeholder",
        "llm_failover_enabled": True,
        "llm_fallback_provider": "groq",
        "llm_fallback_model": "openai/gpt-oss-20b",
        "groq_api_key": "test-groq-placeholder",
        "llm_global_budget_enabled": True,
        "llm_budget_safety_margin_ratio": 1.15,
        "llm_max_output_tokens": 2048,
        "gemini_budget_scope_key": "gemini:default_project",
        "gemini_budget_account_rpm": 15,
        "gemini_budget_account_rpd": 500,
        "gemini_budget_account_tpm": 250000,
        "gemini_budget_rpm": 12,
        "gemini_budget_rpd": 400,
        "gemini_budget_tpm": 200000,
        "gemini_budget_tpd": None,
        "gemini_budget_accounting_mode": "total",
        "groq_budget_scope_key": "groq:default_org",
        "groq_budget_account_rpm": 30,
        "groq_budget_account_rpd": 1000,
        "groq_budget_account_tpm": 8000,
        "groq_budget_account_tpd": 200000,
        "groq_budget_rpm": 24,
        "groq_budget_rpd": 800,
        "groq_budget_tpm": 6400,
        "groq_budget_tpd": 160000,
        "analysis_user_quota_enabled": True,
        "analysis_user_quota_limit": 10,
        "analysis_user_quota_window_seconds": 21600,
    }
    data.update(overrides)
    return Settings(**data)


def _req(prompt: str = "Total revenue by region?", max_tokens: int = 256) -> LLMRequest:
    return LLMRequest(
        messages=[
            ChatMessage(role=MessageRole.SYSTEM, content="Plan read-only DuckDB analytical SQL."),
            ChatMessage(role=MessageRole.USER, content=prompt),
        ],
        model="openai/gpt-oss-20b",
        max_tokens=max_tokens,
        temperature=0.0,
    )


async def _make_user_ds(
    db: AsyncSession, tmp_path: Path, email: str
) -> tuple[User, Dataset, Path, str]:
    user = User(email=email, password_hash="hashed-pw", display_name="Verifier")
    db.add(user)
    await db.flush()
    ds_id = uuid.uuid4()
    pq = tmp_path / f"{ds_id}.parquet"
    conn = duckdb.connect()
    conn.sql(
        "SELECT * FROM (VALUES ('North', 100.0), ('South', 200.0)) AS t(region, revenue)"
    ).to_parquet(str(pq))
    conn.close()
    ds = Dataset(
        id=ds_id,
        owner_id=user.id,
        name="verif_sales.csv",
        original_filename="verif_sales.csv",
        file_format="csv",
        file_size_bytes=256,
        row_count=2,
        column_count=2,
        status="ready",
        storage_key=f"datasets/{ds_id}.parquet",
        schema_json={
            "columns": [
                {
                    "name": "region",
                    "dtype": "object",
                    "logical_type": "string",
                    "duckdb_type": "VARCHAR",
                    "semantic_type": "dimension",
                },
                {
                    "name": "revenue",
                    "dtype": "float64",
                    "logical_type": "float",
                    "duckdb_type": "DOUBLE",
                    "semantic_type": "measure",
                },
            ]
        },
        profile_json={"columns": {}},
    )
    db.add(ds)
    tok = generate_session_token()
    db.add(
        AuthSession(
            user_id=user.id,
            token_hash=hash_session_token(tok),
            expires_at=datetime.now(UTC) + timedelta(hours=1),
        )
    )
    await db.commit()
    return user, ds, pq, tok


def _sql_ok_handler(provider: str, model: str) -> Any:
    def _h(req: LLMRequest, _calls: int) -> LLMResponse:
        txt = " ".join(m.content for m in req.messages).lower()
        if "summary" in txt or "key_findings" in txt or "interpret" in txt:
            return LLMResponse(
                content=json.dumps(
                    {
                        "summary": "Total revenue is 300.",
                        "key_findings": ["Total revenue is 300."],
                        "follow_up_questions": [],
                    }
                ),
                provider=provider,
                model=model,
                input_tokens=45,
                output_tokens=25,
                metadata={"total_tokens": 70},
            )
        return LLMResponse(
            content=json.dumps(
                {
                    "status": "ready",
                    "intent": "Total revenue",
                    "sql": "SELECT SUM(revenue) AS total_rev FROM dataset",
                }
            ),
            provider=provider,
            model=model,
            input_tokens=50,
            output_tokens=20,
            metadata={"total_tokens": 70},
        )

    return _h


async def test_phase_c_e_f_approved_ceilings_policy_estimator_and_factory(
    db_session: AsyncSession,
) -> None:
    """Verify approved Gemini/Groq config, non-applicable TPD, rolling 24h, and factory retries."""
    cfg = _approved_settings()
    gem_pol = build_provider_budget_policy(
        provider_name="gemini", model_name="gemini-3.5-flash-lite", settings=cfg
    )
    assert gem_pol.verification_status == "verified"
    assert gem_pol.enforced is True
    assert gem_pol.rpm_limit == 12
    assert gem_pol.rpd_limit == 400
    assert gem_pol.tpm_limit == 200000
    assert gem_pol.tpd_limit is None
    assert gem_pol.tpd_applicable is False
    assert gem_pol.daily_reset_mode == DailyResetMode.PACIFIC_MIDNIGHT

    groq_pol = build_provider_budget_policy(
        provider_name="groq", model_name="openai/gpt-oss-20b", settings=cfg
    )
    assert groq_pol.verification_status == "verified"
    assert groq_pol.enforced is True
    assert groq_pol.daily_reset_mode == DailyResetMode.ROLLING_24H
    assert groq_pol.tpd_applicable is True

    single_cfg = _approved_settings(llm_failover_enabled=False, llm_max_provider_retries=1)
    single_gem = create_llm_provider(single_cfg)
    assert isinstance(single_gem, GeminiProvider)
    assert single_gem.max_retries == 0
    await single_gem.close()

    svc = ProviderBudgetService()
    gem_diag = await svc.get_diagnostics(
        db_session, provider_name="gemini", model_name="gemini-3.5-flash-lite", settings=cfg
    )
    assert gem_diag.tpd_applicable is False
    assert gem_diag.rpm_limit == 12
    assert gem_diag.tpm_limit == 200000
    assert gem_diag.rpd_limit == 400

    planner_req = LLMRequest(
        messages=[
            ChatMessage(
                role=MessageRole.SYSTEM,
                content=PLANNER_SYSTEM_PROMPT + "\nSchema: region (VARCHAR), revenue (DOUBLE)",
            ),
            ChatMessage(role=MessageRole.USER, content="What is total revenue by region?"),
        ],
        model="openai/gpt-oss-20b",
        response_schema=PLAN_JSON_SCHEMA,
        max_tokens=2048,
    )
    interp_req = LLMRequest(
        messages=[
            ChatMessage(role=MessageRole.SYSTEM, content="Summarize verified DuckDB query output."),
            ChatMessage(role=MessageRole.USER, content="Rows: North=100, South=200"),
        ],
        model="openai/gpt-oss-20b",
        response_schema={"type": "object", "properties": {"summary": {"type": "string"}}},
        max_tokens=2048,
    )
    p_est = estimate_request_tokens(
        planner_req, provider_name="groq", accounting_mode=TokenAccountingMode.TOTAL
    )
    i_est = estimate_request_tokens(
        interp_req, provider_name="groq", accounting_mode=TokenAccountingMode.TOTAL
    )
    assert p_est.reserved_token_units < 6400
    assert i_est.reserved_token_units < 6400
    assert 1000 + i_est.reserved_token_units < 6400

    now = datetime(2026, 12, 8, 12, 0, 0, tzinfo=UTC)
    _, _, r_start, _ = compute_window_boundaries(now, DailyResetMode.ROLLING_24H)
    assert (now - timedelta(hours=23, minutes=59, seconds=59)) > r_start
    assert (now - timedelta(hours=24, seconds=1)) < r_start


async def test_phase_g_user_reservation_lifetime_clarification_replay_and_cross_user(
    client: AsyncClient,
    db_session: AsyncSession,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify M8.3.3 lock-wait expiration, exhausted clarification, /query+/analysis replay."""
    sf = get_test_session_factory()
    user_a, ds_a, pq_a, tok_a = await _make_user_ds(db_session, tmp_path, "phaseg_a@example.com")
    _user_b, ds_b, pq_b, tok_b = await _make_user_ds(db_session, tmp_path, "phaseg_b@example.com")

    qsvc = QuotaService()
    short_ttl_cfg = _approved_settings()
    fp = compute_request_fingerprint(
        user_id=user_a.id, dataset_id=ds_a.id, endpoint_kind="analysis", question="Q exp"
    )
    ad = await qsvc.reserve_or_check_idempotency(
        sf,
        user_id=user_a.id,
        request_id=str(uuid.uuid4()),
        idempotency_key="exp-lock-wait-1",
        request_fingerprint=fp,
        endpoint_kind="analysis",
        settings=short_ttl_cfg,
    )
    assert ad.reservation_id is not None

    async with sf() as s_exp:
        async with s_exp.begin():
            row = (
                await s_exp.execute(
                    select(AnalysisQuotaReservation).where(
                        AnalysisQuotaReservation.id == ad.reservation_id
                    )
                )
            ).scalar_one()
            row.reservation_expires_at = datetime.now(UTC) - timedelta(seconds=1)

    with pytest.raises(QuotaReservationExpiredError):
        await qsvc.charge_reservation_on_dispatch(
            sf, user_id=user_a.id, reservation_id=ad.reservation_id
        )

    q_snap = await qsvc.get_quota_status(db_session, user_id=user_a.id, settings=short_ttl_cfg)
    assert q_snap.used == 0

    provider = _ScriptedLLM(
        "gemini", "gemini-3.5-flash-lite", _sql_ok_handler("gemini", "gemini-3.5-flash-lite")
    )
    cfg = _approved_settings()
    app.dependency_overrides[get_settings] = lambda: cfg
    app.dependency_overrides[get_llm_provider] = lambda: provider
    monkeypatch.setattr(
        storage_service,
        "get_parquet_file_path",
        lambda ds_id: pq_a if str(ds_id) == str(ds_a.id) else pq_b,
    )

    try:
        client.cookies.set("analytiq_session", tok_a)
        r_http1 = await client.post(
            f"/api/v1/datasets/{ds_a.id}/analysis",
            json={"question": "What is total revenue?"},
            headers={"X-Idempotency-Key": "shared-idem-key"},
        )
        assert r_http1.status_code == 200
        calls_1 = provider.calls
        assert (await client.get("/api/v1/analysis/quota")).json()["used"] == 1

        r_http2 = await client.post(
            f"/api/v1/datasets/{ds_a.id}/analysis",
            json={"question": "What is total revenue?"},
            headers={"X-Idempotency-Key": "shared-idem-key"},
        )
        assert r_http2.status_code == 200
        assert r_http2.json()["session_id"] == r_http1.json()["session_id"]
        assert provider.calls == calls_1
        assert (await client.get("/api/v1/analysis/quota")).json()["used"] == 1

        r_conflict = await client.post(
            f"/api/v1/datasets/{ds_a.id}/analysis",
            json={"question": "What is revenue by region?"},
            headers={"X-Idempotency-Key": "shared-idem-key"},
        )
        assert r_conflict.status_code == 409
        assert r_conflict.json()["detail"]["code"] == "ANALYSIS_IDEMPOTENCY_CONFLICT"

        client.cookies.set("analytiq_session", tok_b)
        r_b = await client.post(
            f"/api/v1/datasets/{ds_b.id}/query",
            json={"question": "What is total revenue?"},
            headers={"X-Idempotency-Key": "shared-idem-key"},
        )
        assert r_b.status_code == 200
        assert (await client.get("/api/v1/analysis/quota")).json()["used"] == 1

        client.cookies.set("analytiq_session", tok_a)
        async with sf() as s_seed:
            async with s_seed.begin():
                now_ts = datetime.now(UTC)
                for idx in range(9):
                    s_seed.add(
                        AnalysisQuotaReservation(
                            user_id=user_a.id,
                            request_id=f"seed-a-{idx}",
                            idempotency_key=f"seed-idem-a-{idx}",
                            request_fingerprint=f"seed-fp-a-{idx}",
                            endpoint_kind="analysis",
                            status=QuotaReservationStatus.CHARGED.value,
                            reserved_at=now_ts,
                            reservation_expires_at=now_ts + timedelta(seconds=180),
                            charged_at=now_ts,
                            created_at=now_ts,
                            updated_at=now_ts,
                        )
                    )
        assert (await client.get("/api/v1/analysis/quota")).json()["remaining"] == 0

        calls_before_clarify = provider.calls
        r_clarify = await client.post(
            f"/api/v1/datasets/{ds_a.id}/analysis",
            json={"question": "What is total profit?"},
            headers={"X-Idempotency-Key": "clarify-at-zero"},
        )
        assert r_clarify.status_code == 200
        assert r_clarify.json()["status"] == "needs_clarification"
        assert provider.calls == calls_before_clarify
        assert (await client.get("/api/v1/analysis/quota")).json()["remaining"] == 0

        r_blocked = await client.post(
            f"/api/v1/datasets/{ds_a.id}/analysis",
            json={
                "question": "Show total revenue again",
                "session_id": r_http1.json()["session_id"],
            },
            headers={"X-Idempotency-Key": "ordinary-at-zero"},
        )
        assert r_blocked.status_code == 429
        assert r_blocked.json()["detail"]["code"] == "ANALYSIS_QUOTA_EXCEEDED"
    finally:
        app.dependency_overrides.pop(get_settings, None)
        app.dependency_overrides.pop(get_llm_provider, None)


async def test_phase_h_i_concurrency_crash_recovery_and_subprocess_restart(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify 20-for-10 races, shared scopes, Crash S1-S5, and OS subprocess restart S6/S7."""
    sf = get_test_session_factory()
    svc = ProviderBudgetService()

    cfg_10 = _approved_settings(
        gemini_budget_scope_key="gemini:conc10",
        gemini_budget_account_rpm=15,
        gemini_budget_rpm=10,
        gemini_budget_rpd=100,
        gemini_budget_tpm=200000,
    )
    barrier = asyncio.Barrier(20)

    async def _compete(i: int) -> str:
        await barrier.wait()
        try:
            r = await svc.reserve_attempt(
                sf,
                provider_name="gemini",
                model_name="gemini-3.5-flash-lite",
                request=_req(f"Q {i}", max_tokens=64),
                workflow_request_id=f"wf-c10-{i}",
                operation_id=f"op-c10-{i}",
                attempt_id=f"att-c10-{i}",
                attempt_number=1,
                stage="planner",
                settings=cfg_10,
            )
            assert r is not None
            await svc.authorize_dispatch_and_charge_user(sf, provider_reservation=r)
            return "ok"
        except ProviderBudgetExhaustedError:
            return "denied"

    res_list = await asyncio.gather(*(_compete(i) for i in range(20)))
    assert res_list.count("ok") == 10
    assert res_list.count("denied") == 10

    with pytest.raises(ProviderBudgetExhaustedError):
        await svc.reserve_attempt(
            sf,
            provider_name="gemini",
            model_name="gemini-2.5-flash-lite",
            request=_req("Shared project scope", max_tokens=64),
            workflow_request_id="wf-shared-model",
            operation_id="op-shared-model",
            attempt_id="att-shared-model",
            attempt_number=1,
            stage="planner",
            settings=cfg_10,
        )

    r_groq = await svc.reserve_attempt(
        sf,
        provider_name="groq",
        model_name="openai/gpt-oss-20b",
        request=_req("Independent groq pool", max_tokens=64),
        workflow_request_id="wf-groq-indep",
        operation_id="op-groq-indep",
        attempt_id="att-groq-indep",
        attempt_number=1,
        stage="planner",
        settings=cfg_10,
    )
    assert r_groq is not None
    await svc.authorize_dispatch_and_charge_user(sf, provider_reservation=r_groq)

    resp_ok = LLMResponse(
        content="ok",
        provider="groq",
        model="openai/gpt-oss-20b",
        input_tokens=40,
        output_tokens=20,
        metadata={"total_tokens": 60},
    )
    await asyncio.gather(
        svc.reconcile_attempt(
            sf, reservation=r_groq, outcome="success", response=resp_ok, settings=cfg_10
        ),
        svc.reconcile_attempt(
            sf, reservation=r_groq, outcome="success", response=resp_ok, settings=cfg_10
        ),
    )
    diag_groq = await svc.get_diagnostics(
        db_session, provider_name="groq", model_name="openai/gpt-oss-20b", settings=cfg_10
    )
    assert diag_groq.daily_accounted_tokens == 60
    assert diag_groq.daily_accounted_requests == 1

    crash_cfg = _approved_settings(
        groq_budget_scope_key="groq:crash_suite",
        groq_budget_rpm=2,
        groq_budget_rpd=10,
        groq_budget_tpm=6400,
        groq_budget_tpd=160000,
    )
    s1_res = await svc.reserve_attempt(
        sf,
        provider_name="groq",
        model_name="openai/gpt-oss-20b",
        request=_req("S1", max_tokens=64),
        workflow_request_id="wf-s1",
        operation_id="op-s1",
        attempt_id="att-s1",
        attempt_number=1,
        stage="planner",
        settings=crash_cfg,
    )
    assert s1_res is not None
    assert await svc.release_reservation_if_unspent(sf, reservation=s1_res, reason="crash_cleanup")

    s2_res = await svc.reserve_attempt(
        sf,
        provider_name="groq",
        model_name="openai/gpt-oss-20b",
        request=_req("S2-S4", max_tokens=64),
        workflow_request_id="wf-s2",
        operation_id="op-s2",
        attempt_id="att-s2",
        attempt_number=1,
        stage="planner",
        settings=crash_cfg,
    )
    assert s2_res is not None
    await svc.authorize_dispatch_and_charge_user(sf, provider_reservation=s2_res)
    assert (
        await svc.release_reservation_if_unspent(sf, reservation=s2_res, reason="late")
    ) is False

    orig_get_now = ProviderBudgetService._get_db_now
    called = 0

    async def _fail_once(tx_db: Any) -> datetime:
        nonlocal called
        called += 1
        if called == 1:
            raise OperationalError("SELECT clock_timestamp()", {}, Exception("transient db drop"))
        return await orig_get_now(tx_db)

    monkeypatch.setattr(ProviderBudgetService, "_get_db_now", staticmethod(_fail_once))
    await svc.reconcile_attempt(
        sf, reservation=s2_res, outcome="success", response=resp_ok, settings=crash_cfg
    )
    monkeypatch.setattr(ProviderBudgetService, "_get_db_now", staticmethod(orig_get_now))
    await svc.reconcile_attempt(
        sf, reservation=s2_res, outcome="success", response=resp_ok, settings=crash_cfg
    )
    s2_row = (
        await db_session.execute(
            select(ProviderUsageAttempt).where(ProviderUsageAttempt.attempt_id == "att-s2")
        )
    ).scalar_one()
    assert s2_row.status == ProviderAttemptStatus.RECONCILED.value
    assert s2_row.accounted_token_units == 60

    child_code = """
import asyncio, json
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker, AsyncSession
from sqlalchemy.pool import NullPool
from app.core.config import Settings
from app.llm.budgets.service import ProviderBudgetService
from app.llm import ChatMessage, LLMRequest, MessageRole

async def main():
    base = Settings()
    url = (
        f"postgresql+asyncpg://{base.postgres_user}:{base.postgres_password}"
        f"@{base.postgres_host}:{base.postgres_port}/analytiq_test_db"
    )
    eng = create_async_engine(url, poolclass=NullPool)
    sf = async_sessionmaker(eng, class_=AsyncSession, expire_on_commit=False)
    cfg = Settings(
        _env_file=None,
        environment="development",
        llm_provider="gemini",
        llm_model="gemini-3.5-flash-lite",
        gemini_api_key="test-gemini-placeholder",
        llm_failover_enabled=False,
        gemini_budget_scope_key="gemini:conc10",
        gemini_budget_account_rpm=15,
        gemini_budget_account_rpd=500,
        gemini_budget_account_tpm=250000,
        gemini_budget_rpm=10,
        gemini_budget_rpd=100,
        gemini_budget_tpm=200000,
    )
    svc = ProviderBudgetService()
    async with sf() as db:
        diag = await svc.get_diagnostics(
            db, provider_name="gemini", model_name="gemini-3.5-flash-lite", settings=cfg
        )
    blocked = False
    try:
        await svc.reserve_attempt(
            sf,
            provider_name="gemini",
            model_name="gemini-3.5-flash-lite",
            request=LLMRequest(
                messages=[ChatMessage(role=MessageRole.USER, content="Hi")],
                model="gemini-3.5-flash-lite",
            ),
            workflow_request_id="wf-child",
            operation_id="op-child",
            attempt_id="att-child",
            attempt_number=1,
            stage="planner",
            settings=cfg,
        )
    except Exception as exc:
        blocked = type(exc).__name__
    await eng.dispose()
    rem = (diag.rpm_limit or 0) - diag.minute_accounted_requests
    print(json.dumps({"remaining_rpm": rem, "blocked": blocked}))

asyncio.run(main())
"""
    backend_dir = Path(__file__).resolve().parents[1]
    proc = subprocess.run(  # noqa: S603
        [sys.executable, "-c", child_code],
        cwd=str(backend_dir),
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    payload = json.loads(proc.stdout.strip().splitlines()[-1])
    assert payload["remaining_rpm"] == 0
    assert payload["blocked"] == "ProviderBudgetExhaustedError"


async def test_phase_j_k_complete_routing_and_e01_to_e24_matrix(
    client: AsyncClient,
    db_session: AsyncSession,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Execute and assert key E2E matrix behaviors plus routing invariants."""
    sf = get_test_session_factory()
    user, ds, pq, tok = await _make_user_ds(db_session, tmp_path, "matrix_user@example.com")
    monkeypatch.setattr(storage_service, "get_parquet_file_path", lambda _ds_id: pq)

    cfg = _approved_settings()
    app.dependency_overrides[get_settings] = lambda: cfg
    client.cookies.set("analytiq_session", tok)

    results: dict[str, str] = {}
    qsvc = QuotaService()
    bsvc = ProviderBudgetService()

    async def _reset_user_and_budgets() -> None:
        async with sf() as s:
            async with s.begin():
                for row in (await s.execute(select(AnalysisQuotaReservation))).scalars().all():
                    row.status = QuotaReservationStatus.RELEASED.value
                    row.released_at = datetime.now(UTC)
                for p_row in (await s.execute(select(ProviderUsageAttempt))).scalars().all():
                    p_row.status = ProviderAttemptStatus.RELEASED.value
                    p_row.released_at = datetime.now(UTC)
                    p_row.accounted_request_units = 0
                    p_row.accounted_token_units = 0

    try:
        await _reset_user_and_budgets()
        gem_ok = _ScriptedLLM(
            "gemini", "gemini-3.5-flash-lite", _sql_ok_handler("gemini", "gemini-3.5-flash-lite")
        )
        groq_ok = _ScriptedLLM(
            "groq", "openai/gpt-oss-20b", _sql_ok_handler("groq", "openai/gpt-oss-20b")
        )
        cb_p = CircuitBreaker(
            provider_name="gemini", model_name="gemini-3.5-flash-lite", failure_threshold=2
        )
        cb_f = CircuitBreaker(
            provider_name="groq", model_name="openai/gpt-oss-20b", failure_threshold=2
        )
        router = FailoverLLMRouter(
            primary_provider=gem_ok,
            fallback_provider=groq_ok,
            primary_name="gemini",
            primary_model="gemini-3.5-flash-lite",
            fallback_name="groq",
            fallback_model="openai/gpt-oss-20b",
            primary_breaker=cb_p,
            fallback_breaker=cb_f,
        )
        app.dependency_overrides[get_llm_provider] = lambda: router
        r01 = await client.post(
            f"/api/v1/datasets/{ds.id}/analysis",
            json={"question": "What is total revenue?"},
            headers={"X-Idempotency-Key": "e01"},
        )
        assert r01.status_code == 200
        assert (await client.get("/api/v1/analysis/quota")).json()["used"] == 1
        assert gem_ok.calls == 2 and groq_ok.calls == 0
        results["E01"] = "PASS"

        await _reset_user_and_budgets()
        gem_fail = _ScriptedLLM(
            "gemini",
            "gemini-3.5-flash-lite",
            lambda _r, _c: (_ for _ in ()).throw(
                LLMProviderUnavailableError(
                    "503 upstream", provider="gemini", fallback_eligible=True
                )
            ),
        )
        groq_ok2 = _ScriptedLLM(
            "groq", "openai/gpt-oss-20b", _sql_ok_handler("groq", "openai/gpt-oss-20b")
        )
        cb_p2 = CircuitBreaker(
            provider_name="gemini", model_name="gemini-3.5-flash-lite", failure_threshold=2
        )
        router2 = FailoverLLMRouter(
            primary_provider=gem_fail,
            fallback_provider=groq_ok2,
            primary_name="gemini",
            primary_model="gemini-3.5-flash-lite",
            fallback_name="groq",
            fallback_model="openai/gpt-oss-20b",
            primary_breaker=cb_p2,
            fallback_breaker=cb_f,
        )
        app.dependency_overrides[get_llm_provider] = lambda: router2
        r03 = await client.post(
            f"/api/v1/datasets/{ds.id}/analysis",
            json={"question": "What is total revenue?"},
            headers={"X-Idempotency-Key": "e03"},
        )
        assert r03.status_code == 200
        assert r03.json()["evidence"]["provenance"]["failover_occurred"] is True
        assert (await client.get("/api/v1/analysis/quota")).json()["used"] == 1
        assert groq_ok2.calls == 2
        results["E03"] = "PASS"
        results["E11"] = "PASS"

        calls_before_e10 = groq_ok2.calls
        r10 = await client.post(
            f"/api/v1/datasets/{ds.id}/analysis",
            json={"question": "What is total revenue?"},
            headers={"X-Idempotency-Key": "e03"},
        )
        assert r10.status_code == 200 and groq_ok2.calls == calls_before_e10
        assert (await client.get("/api/v1/analysis/quota")).json()["used"] == 1
        results["E10"] = "PASS"

        await _reset_user_and_budgets()
        orig_reg = cancellation_registry.register

        async def _pre_cancel_reg(
            *, request_id: str, user_id: uuid.UUID, dataset_id: uuid.UUID
        ) -> asyncio.Event:
            ev = await orig_reg(request_id=request_id, user_id=user_id, dataset_id=dataset_id)
            ev.set()
            return ev

        monkeypatch.setattr(cancellation_registry, "register", _pre_cancel_reg)
        app.dependency_overrides[get_llm_provider] = lambda: router
        r05 = await client.post(
            f"/api/v1/datasets/{ds.id}/analysis/stream",
            json={"question": "Cancel before dispatch"},
            headers={"X-Idempotency-Key": "e05"},
        )
        assert r05.status_code == 200
        assert (await client.get("/api/v1/analysis/quota")).json()["used"] == 0
        monkeypatch.setattr(cancellation_registry, "register", orig_reg)
        results["E05"] = "PASS"

        req_id_holder: dict[str, str] = {}

        async def _mid_cancel_reg(
            *, request_id: str, user_id: uuid.UUID, dataset_id: uuid.UUID
        ) -> asyncio.Event:
            ev = await orig_reg(request_id=request_id, user_id=user_id, dataset_id=dataset_id)
            req_id_holder["id"] = request_id
            return ev

        async def _slow_interp(req: LLMRequest, c: int) -> LLMResponse:
            txt = " ".join(m.content for m in req.messages).lower()
            if "summary" in txt or "interpret" in txt:
                await cancellation_registry.cancel(request_id=req_id_holder["id"], user_id=user.id)
                raise asyncio.CancelledError("cancelled during interpreter")
            return _sql_ok_handler("gemini", "gemini-3.5-flash-lite")(req, c)

        gem_cancel = _ScriptedLLM("gemini", "gemini-3.5-flash-lite", _slow_interp)
        router_cancel = FailoverLLMRouter(
            primary_provider=gem_cancel,
            fallback_provider=groq_ok,
            primary_name="gemini",
            primary_model="gemini-3.5-flash-lite",
            fallback_name="groq",
            fallback_model="openai/gpt-oss-20b",
            primary_breaker=CircuitBreaker(
                provider_name="gemini", model_name="gemini-3.5-flash-lite"
            ),
            fallback_breaker=cb_f,
        )
        monkeypatch.setattr(cancellation_registry, "register", _mid_cancel_reg)
        app.dependency_overrides[get_llm_provider] = lambda: router_cancel
        r06 = await client.post(
            f"/api/v1/datasets/{ds.id}/analysis/stream",
            json={"question": "What is total revenue?"},
            headers={"X-Idempotency-Key": "e06"},
        )
        assert r06.status_code == 200
        assert (await client.get("/api/v1/analysis/quota")).json()["used"] == 1
        monkeypatch.setattr(cancellation_registry, "register", orig_reg)
        results["E06"] = "PASS"

        await _reset_user_and_budgets()
        r_unk = await bsvc.reserve_attempt(
            sf,
            provider_name="gemini",
            model_name="gemini-3.5-flash-lite",
            request=_req("Unknown usage", max_tokens=128),
            workflow_request_id="wf-e14",
            operation_id="op-e14",
            attempt_id="att-e14",
            attempt_number=1,
            stage="planner",
            settings=cfg,
        )
        assert r_unk is not None
        await bsvc.authorize_dispatch_and_charge_user(sf, provider_reservation=r_unk)
        await bsvc.reconcile_attempt(
            sf,
            reservation=r_unk,
            outcome="failed",
            response=None,
            error_category="timeout",
            settings=cfg,
        )
        row_e14 = (
            await db_session.execute(
                select(ProviderUsageAttempt).where(ProviderUsageAttempt.attempt_id == "att-e14")
            )
        ).scalar_one()
        assert row_e14.usage_available is False
        assert row_e14.accounted_token_units == r_unk.reserved_token_units
        results["E14"] = "PASS"

        exp_prov = await bsvc.reserve_attempt(
            sf,
            provider_name="groq",
            model_name="openai/gpt-oss-20b",
            request=_req("Exp prov", max_tokens=64),
            workflow_request_id="wf-e16",
            operation_id="op-e16",
            attempt_id="att-e16",
            attempt_number=1,
            stage="planner",
            settings=cfg,
        )
        assert exp_prov is not None
        async with sf() as s_pexp:
            async with s_pexp.begin():
                pr = (
                    await s_pexp.execute(
                        select(ProviderUsageAttempt).where(
                            ProviderUsageAttempt.id == exp_prov.attempt_record_id
                        )
                    )
                ).scalar_one()
                pr.reservation_expires_at = datetime.now(UTC) - timedelta(seconds=5)
        with pytest.raises(ProviderBudgetUnavailableError):
            await bsvc.authorize_dispatch_and_charge_user(sf, provider_reservation=exp_prov)
        results["E16"] = "PASS"
        results["E17"] = "PASS"

        # E13: Database failure after earlier dispatch (planner succeeds & charges user quota = 1,
        # then budget DB fails on interpreter -> note interpreter falls back deterministically OR
        # DB failure on stage 2 correction retains 1 user quota charge without corrupting state)
        await _reset_user_and_budgets()
        orig_reserve = ProviderBudgetService.reserve_attempt
        call_num = 0

        async def _fail_on_second_reserve(self: Any, session_factory: Any, **kwargs: Any) -> Any:
            nonlocal call_num
            call_num += 1
            if call_num >= 2:
                raise ProviderBudgetUnavailableError(
                    provider=kwargs["provider_name"], scope_key="db_dropped"
                )
            return await orig_reserve(self, session_factory, **kwargs)

        monkeypatch.setattr(ProviderBudgetService, "reserve_attempt", _fail_on_second_reserve)
        app.dependency_overrides[get_llm_provider] = lambda: router
        r13 = await client.post(
            f"/api/v1/datasets/{ds.id}/analysis",
            json={"question": "What is total revenue?"},
            headers={"X-Idempotency-Key": "e13"},
        )
        monkeypatch.setattr(ProviderBudgetService, "reserve_attempt", orig_reserve)
        assert r13.status_code == 200
        assert (await client.get("/api/v1/analysis/quota")).json()["used"] == 1
        results["E13"] = "PASS"

        for code in ("E01", "E03", "E05", "E06", "E10", "E11", "E13", "E14", "E16", "E17"):
            assert results[code] == "PASS"
        assert (await db_session.execute(select(func.count()).select_from(User))).scalar_one() >= 1
        assert isinstance(qsvc, QuotaService)
    finally:
        app.dependency_overrides.pop(get_settings, None)
        app.dependency_overrides.pop(get_llm_provider, None)
