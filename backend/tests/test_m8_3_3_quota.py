"""M8.3.3 Persistent Per-User Query Quotas, Concurrency, Idempotency & Lifecycle Tests."""

import asyncio
import json
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import duckdb
import pytest
from app.analysis.service import AnalysisService
from app.core.config import Settings
from app.llm import (
    CircuitBreaker,
    FailoverLLMRouter,
    LLMHealthStatus,
    LLMProvider,
    LLMProviderUnavailableError,
    LLMRequest,
    LLMResponse,
)
from app.models.analysis_quota import AnalysisQuotaReservation, QuotaReservationStatus
from app.models.dataset import Dataset
from app.models.user import User
from app.services.quota_service import (
    AnalysisQuotaExceededError,
    QuotaDuplicateInProgressError,
    QuotaReservationExpiredError,
    QuotaService,
    QuotaStorageUnavailableError,
    compute_request_fingerprint,
    quota_service,
)
from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from tests.conftest import get_test_session_factory


class _ScriptedLLM(LLMProvider):
    """Deterministic scripted LLM provider for quota tests."""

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
        )

    async def close(self) -> None:
        return None


def _make_ready_dataset(
    *,
    owner_id: uuid.UUID,
    parquet_path: Path,
    name: str = "quota_sales.csv",
) -> Dataset:
    conn = duckdb.connect()
    conn.sql(
        "SELECT * FROM (VALUES ('North', 100.0), ('South', 200.0)) AS t(region, revenue)"
    ).to_parquet(str(parquet_path))
    conn.close()
    return Dataset(
        id=uuid.uuid4(),
        owner_id=owner_id,
        name=name,
        original_filename=name,
        file_format="csv",
        file_size_bytes=256,
        row_count=2,
        column_count=2,
        status="ready",
        storage_key=f"datasets/{uuid.uuid4()}.parquet",
        schema_json={
            "columns": [
                {"name": "region", "dtype": "object", "semantic_type": "dimension"},
                {"name": "revenue", "dtype": "float64", "semantic_type": "measure"},
            ]
        },
        profile_json={"columns": {}},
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
        display_name="Quota Tester",
    )
    db.add(user)
    await db.flush()
    ds_id = uuid.uuid4()
    parquet_path = tmp_path / f"{ds_id}.parquet"
    dataset = _make_ready_dataset(owner_id=user.id, parquet_path=parquet_path)
    dataset.id = ds_id
    db.add(dataset)
    await db.commit()
    return user, dataset, parquet_path


def test_quota_config_validation() -> None:
    """Verify M8.3.3 quota configuration guards."""
    with pytest.raises(ValueError, match="ANALYSIS_USER_QUOTA_ENABLED"):
        Settings(
            _env_file=None,  # type: ignore[call-arg]
            environment="production",
            cookie_secure=True,
            postgres_password="strong-prod-password",
            cors_origins="https://app.example.com",
            trusted_hosts="app.example.com",
            llm_provider="gemini",
            llm_model="gemini-3.5-flash-lite",
            gemini_api_key="test-gemini-key",
            analysis_user_quota_enabled=False,
        )

    with pytest.raises(ValueError, match="ANALYSIS_USER_QUOTA_RESERVATION_TTL_SECONDS"):
        Settings(
            _env_file=None,  # type: ignore[call-arg]
            llm_request_timeout_seconds=120.0,
            analysis_user_quota_enabled=True,
            analysis_user_quota_reservation_ttl_seconds=60,
        )


@pytest.mark.asyncio
async def test_rolling_six_hour_window_independent_expiry(
    db_session: AsyncSession,
    tmp_path: Path,
) -> None:
    """Verify exact rolling 6-hour window where each charge expires independently."""
    user, _, _ = await _create_user_and_dataset(db_session, tmp_path, email="rolling@example.com")
    svc = QuotaService()
    cfg = Settings(
        _env_file=None,  # type: ignore[call-arg]
        analysis_user_quota_enabled=True,
        analysis_user_quota_limit=10,
        analysis_user_quota_window_seconds=21600,
    )

    # Anchor around current DB time so get_quota_status() uses authoritative PostgreSQL now()
    db_now = await svc._get_db_now(db_session)
    # 10 charges staggered over 3 hours, with the oldest 5h59m30s ago and second 5h44m30s ago
    offsets_minutes = [
        -359,  # 5h59m ago (expires in 1m)
        -344,  # 5h44m ago (expires in 16m)
        -329,
        -299,
        -269,
        -239,
        -209,
        -179,
        -149,
        -119,
    ]
    for idx, mins in enumerate(offsets_minutes):
        charged_ts = db_now + timedelta(minutes=mins)
        db_session.add(
            AnalysisQuotaReservation(
                user_id=user.id,
                request_id=f"req-{idx}",
                idempotency_key=f"idem-{idx}",
                request_fingerprint=f"fp-{idx}",
                endpoint_kind="analysis_stream",
                status=QuotaReservationStatus.CHARGED.value,
                reserved_at=charged_ts,
                reservation_expires_at=charged_ts + timedelta(seconds=180),
                charged_at=charged_ts,
                workflow_status="completed",
            )
        )
    await db_session.commit()

    status_full = await svc.get_quota_status(db_session, user_id=user.id, settings=cfg)
    assert status_full.used == 10
    assert status_full.remaining == 0
    assert status_full.next_available_at is not None

    # Move only the oldest charge past 6h -> remaining becomes 1, next_available moves to 2nd
    oldest = (
        await db_session.execute(
            select(AnalysisQuotaReservation).where(
                AnalysisQuotaReservation.user_id == user.id,
                AnalysisQuotaReservation.request_id == "req-0",
            )
        )
    ).scalar_one()
    oldest.charged_at = db_now - timedelta(seconds=21605)
    await db_session.commit()

    status_one = await svc.get_quota_status(db_session, user_id=user.id, settings=cfg)
    assert status_one.used == 9
    assert status_one.remaining == 1
    assert status_one.next_available_at is not None
    assert status_one.next_available_at > status_full.next_available_at


@pytest.mark.asyncio
async def test_postgresql_concurrent_reservations_never_exceed_limit(
    db_session: AsyncSession,
    tmp_path: Path,
) -> None:
    """Prove atomic admission across 20 concurrent independent PostgreSQL sessions."""
    user_a, ds_a, _ = await _create_user_and_dataset(
        db_session, tmp_path, email="conc_a@example.com"
    )
    user_b, ds_b, _ = await _create_user_and_dataset(
        db_session, tmp_path, email="conc_b@example.com"
    )
    factory: async_sessionmaker[AsyncSession] = get_test_session_factory()
    svc = QuotaService()
    cfg = Settings(
        _env_file=None,  # type: ignore[call-arg]
        analysis_user_quota_enabled=True,
        analysis_user_quota_limit=10,
        analysis_user_quota_window_seconds=21600,
    )

    async def _attempt_reserve(u_id: uuid.UUID, d_id: uuid.UUID, idx: int) -> str:
        fp = compute_request_fingerprint(
            user_id=u_id,
            dataset_id=d_id,
            endpoint_kind="analysis_stream",
            question=f"Concurrent question {idx}",
        )
        try:
            await svc.reserve_or_check_idempotency(
                factory,
                user_id=u_id,
                request_id=str(uuid.uuid4()),
                idempotency_key=f"conc-{u_id}-{idx}",
                request_fingerprint=fp,
                endpoint_kind="analysis_stream",
                settings=cfg,
            )
            return "admitted"
        except AnalysisQuotaExceededError:
            return "exceeded"

    # 20 simultaneous requests for user_a + 2 for user_b
    results_a = await asyncio.gather(*[_attempt_reserve(user_a.id, ds_a.id, i) for i in range(20)])
    results_b = await asyncio.gather(*[_attempt_reserve(user_b.id, ds_b.id, i) for i in range(2)])

    assert results_a.count("admitted") == 10
    assert results_a.count("exceeded") == 10
    assert results_b.count("admitted") == 2

    status_a = await svc.get_quota_status(db_session, user_id=user_a.id, settings=cfg)
    assert status_a.reserved == 10
    assert status_a.remaining == 0

    # Concurrent duplicate idempotency key on user_b (has remaining capacity)
    dup_fp = compute_request_fingerprint(
        user_id=user_b.id,
        dataset_id=ds_b.id,
        endpoint_kind="analysis",
        question="Same dup question",
    )

    async def _attempt_dup() -> str:
        try:
            await svc.reserve_or_check_idempotency(
                factory,
                user_id=user_b.id,
                request_id=str(uuid.uuid4()),
                idempotency_key="shared-dup-key",
                request_fingerprint=dup_fp,
                endpoint_kind="analysis",
                settings=cfg,
            )
            return "admitted"
        except QuotaDuplicateInProgressError:
            return "duplicate"

    dup_results = await asyncio.gather(*[_attempt_dup() for _ in range(5)])
    assert dup_results.count("admitted") == 1
    assert dup_results.count("duplicate") == 4


@pytest.mark.asyncio
async def test_reservation_expiration_and_charge_release_races(
    db_session: AsyncSession,
    tmp_path: Path,
) -> None:
    """Verify expired reservations cannot be charged and charged records cannot be released."""
    user, ds, _ = await _create_user_and_dataset(
        db_session, tmp_path, email="expire_race@example.com"
    )
    factory = get_test_session_factory()
    svc = QuotaService()
    cfg = Settings(
        _env_file=None,  # type: ignore[call-arg]
        analysis_user_quota_enabled=True,
        analysis_user_quota_limit=10,
    )

    fp = compute_request_fingerprint(
        user_id=user.id,
        dataset_id=ds.id,
        endpoint_kind="query",
        question="Expire test",
    )
    dec = await svc.reserve_or_check_idempotency(
        factory,
        user_id=user.id,
        request_id=str(uuid.uuid4()),
        idempotency_key="exp-key-1",
        request_fingerprint=fp,
        endpoint_kind="query",
        settings=cfg,
    )
    assert dec.reservation_id is not None

    # Force reservation_expires_at into the past
    rec = (
        await db_session.execute(
            select(AnalysisQuotaReservation).where(
                AnalysisQuotaReservation.id == dec.reservation_id
            )
        )
    ).scalar_one()
    rec.reservation_expires_at = datetime.now(UTC) - timedelta(seconds=5)
    await db_session.commit()

    with pytest.raises(QuotaReservationExpiredError):
        await svc.charge_reservation_on_dispatch(
            factory,
            user_id=user.id,
            reservation_id=dec.reservation_id,
        )

    # Confirm it is EXPIRED and slot is freed
    status_after = await svc.get_quota_status(db_session, user_id=user.id, settings=cfg)
    assert status_after.used == 0
    assert status_after.reserved == 0
    assert status_after.remaining == 10

    # Now reserve a fresh slot, charge it, and verify release_reservation_if_unspent is a no-op
    dec2 = await svc.reserve_or_check_idempotency(
        factory,
        user_id=user.id,
        request_id=str(uuid.uuid4()),
        idempotency_key="exp-key-2",
        request_fingerprint=fp,
        endpoint_kind="query",
        settings=cfg,
    )
    assert dec2.reservation_id is not None
    await svc.charge_reservation_on_dispatch(
        factory, user_id=user.id, reservation_id=dec2.reservation_id
    )
    released = await svc.release_reservation_if_unspent(
        factory,
        user_id=user.id,
        reservation_id=dec2.reservation_id,
        reason="late_cancel",
        workflow_status="cancelled",
    )
    assert released is False
    status_charged = await svc.get_quota_status(db_session, user_id=user.id, settings=cfg)
    assert status_charged.used == 1
    assert status_charged.remaining == 9


@pytest.mark.asyncio
async def test_api_endpoints_failover_idempotency_and_exhaustion(
    client: AsyncClient,
    db_session: AsyncSession,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """End-to-end API test covering /quota, /query, /analysis, /analysis/stream, and 429."""
    from app.api.v1.analysis import get_llm_provider
    from app.core.security import generate_session_token, hash_session_token
    from app.main import app
    from app.models.session import Session as AuthSession
    from app.services.storage import storage_service

    # Unauthenticated quota request -> 401
    unauth = await client.get("/api/v1/analysis/quota")
    assert unauth.status_code == 401

    user, dataset, parquet_path = await _create_user_and_dataset(
        db_session, tmp_path, email="e2e_quota@example.com"
    )
    token = generate_session_token()
    db_session.add(
        AuthSession(
            user_id=user.id,
            token_hash=hash_session_token(token),
            expires_at=datetime.now(UTC) + timedelta(hours=1),
        )
    )
    await db_session.commit()
    client.cookies.set("analytiq_session", token)

    # Scripted primary (fails on planning -> failover) + fallback (succeeds)
    def _primary_handler(_req: LLMRequest) -> LLMResponse:
        raise LLMProviderUnavailableError("503", provider="gemini", fallback_eligible=True)

    def _fallback_handler(req: LLMRequest) -> LLMResponse:
        prompt_text = " ".join(m.content for m in req.messages)
        if "Intent" in prompt_text or ("intent" in prompt_text and "SQL" not in prompt_text):
            return LLMResponse(
                content=json.dumps(
                    {
                        "intent": "analytical_query",
                        "confidence": 0.99,
                        "reasoning": "Clear metric query",
                    }
                ),
                provider="groq",
                model="openai/gpt-oss-20b",
                input_tokens=10,
                output_tokens=10,
            )
        if "interpretation" in prompt_text.lower() or "summary" in prompt_text.lower():
            return LLMResponse(
                content=json.dumps(
                    {
                        "summary": "Total revenue is 300.",
                        "key_findings": ["Total revenue across all regions is 300."],
                        "follow_up_questions": ["Revenue by region?"],
                    }
                ),
                provider="groq",
                model="openai/gpt-oss-20b",
                input_tokens=10,
                output_tokens=10,
            )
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
            input_tokens=15,
            output_tokens=15,
        )

    primary_p = _ScriptedLLM("gemini", "gemini-3.5-flash-lite", _primary_handler)
    fallback_p = _ScriptedLLM("groq", "openai/gpt-oss-20b", _fallback_handler)
    router = FailoverLLMRouter(
        primary_provider=primary_p,
        fallback_provider=fallback_p,
        primary_name="gemini",
        primary_model="gemini-3.5-flash-lite",
        fallback_name="groq",
        fallback_model="openai/gpt-oss-20b",
        primary_breaker=CircuitBreaker(
            provider_name="gemini", model_name="gemini-3.5-flash-lite", failure_threshold=10
        ),
        fallback_breaker=CircuitBreaker(
            provider_name="groq", model_name="openai/gpt-oss-20b", failure_threshold=10
        ),
    )

    monkeypatch.setattr(type(storage_service), "root_path", property(lambda _self: tmp_path))
    monkeypatch.setattr(storage_service, "get_parquet_file_path", lambda _id: parquet_path)
    app.dependency_overrides[get_llm_provider] = lambda: router
    try:
        # 1. Initial quota: 10/10
        q0 = await client.get("/api/v1/analysis/quota")
        assert q0.status_code == 200
        assert q0.json()["remaining"] == 10
        assert q0.headers.get("cache-control") == "no-store, private"

        # 2. Direct /query with failover -> consumes exactly 1 unit
        r_query = await client.post(
            f"/api/v1/datasets/{dataset.id}/query",
            json={"question": "What is total revenue?"},
            headers={"X-Idempotency-Key": "direct-q-1"},
        )
        assert r_query.status_code == 200
        assert r_query.json()["status"] == "completed"

        q1 = await client.get("/api/v1/analysis/quota")
        assert q1.json()["used"] == 1
        assert q1.json()["remaining"] == 9

        # 3. Non-streaming /analysis -> consumes 1 unit, and idempotent retry replays
        r_ana = await client.post(
            f"/api/v1/datasets/{dataset.id}/analysis",
            json={"question": "What is total revenue?"},
            headers={"X-Idempotency-Key": "ana-q-1"},
        )
        assert r_ana.status_code == 200
        ana_body = r_ana.json()
        assert ana_body["status"] == "completed"
        calls_before_replay = fallback_p.calls

        # Replay with identical idempotency key + question -> 0 extra LLM calls, 0 extra quota
        r_replay = await client.post(
            f"/api/v1/datasets/{dataset.id}/analysis",
            json={"question": "What is total revenue?"},
            headers={"X-Idempotency-Key": "ana-q-1"},
        )
        assert r_replay.status_code == 200
        assert r_replay.json()["request_id"] == ana_body["request_id"]
        assert fallback_p.calls == calls_before_replay

        # Conflicting fingerprint with same idempotency key -> 409
        r_conflict = await client.post(
            f"/api/v1/datasets/{dataset.id}/analysis",
            json={"question": "Different question?"},
            headers={"X-Idempotency-Key": "ana-q-1"},
        )
        assert r_conflict.status_code == 409
        assert r_conflict.json()["detail"]["code"] == "ANALYSIS_IDEMPOTENCY_CONFLICT"

        # Invalid idempotency key -> 400
        r_bad_key = await client.post(
            f"/api/v1/datasets/{dataset.id}/analysis",
            json={"question": "Valid question?"},
            headers={"X-Idempotency-Key": "bad key with spaces!"},
        )
        assert r_bad_key.status_code == 400

        # 4. Both circuits OPEN before dispatch -> 0 quota consumed!
        await router.primary_breaker.record_failure(
            0, False, LLMProviderUnavailableError("503", provider="gemini")
        )
        # Open both via threshold=1 temporary breakers
        router_open = FailoverLLMRouter(
            primary_provider=primary_p,
            fallback_provider=fallback_p,
            primary_name="gemini",
            primary_model="gemini-3.5-flash-lite",
            fallback_name="groq",
            fallback_model="openai/gpt-oss-20b",
            primary_breaker=CircuitBreaker(
                provider_name="gemini", model_name="gemini-3.5-flash-lite", failure_threshold=1
            ),
            fallback_breaker=CircuitBreaker(
                provider_name="groq", model_name="openai/gpt-oss-20b", failure_threshold=1
            ),
        )
        await router_open.primary_breaker.record_failure(
            0, False, LLMProviderUnavailableError("503", provider="gemini")
        )
        await router_open.fallback_breaker.record_failure(
            0, False, LLMProviderUnavailableError("503", provider="groq")
        )
        app.dependency_overrides[get_llm_provider] = lambda: router_open
        r_both_open = await client.post(
            f"/api/v1/datasets/{dataset.id}/query",
            json={"question": "Should release reservation"},
            headers={"X-Idempotency-Key": "both-open-q"},
        )
        assert r_both_open.status_code == 200
        assert r_both_open.json()["status"] == "provider_unavailable"
        q_after_open = await client.get("/api/v1/analysis/quota")
        assert q_after_open.json()["used"] == 2
        assert q_after_open.json()["remaining"] == 8

        # Restore working router & exhaust remaining 8 slots via /analysis/stream
        app.dependency_overrides[get_llm_provider] = lambda: router
        for i in range(8):
            r_stream = await client.post(
                f"/api/v1/datasets/{dataset.id}/analysis/stream",
                json={"question": f"Stream question {i}"},
                headers={"X-Idempotency-Key": f"stream-q-{i}"},
            )
            assert r_stream.status_code == 200

        q_exhausted = await client.get("/api/v1/analysis/quota")
        assert q_exhausted.json()["used"] == 10
        assert q_exhausted.json()["remaining"] == 0

        # 11th request on /analysis/stream -> HTTP 429 ANALYSIS_QUOTA_EXCEEDED + Retry-After
        r_11_stream = await client.post(
            f"/api/v1/datasets/{dataset.id}/analysis/stream",
            json={"question": "11th question"},
            headers={"X-Idempotency-Key": "stream-q-11"},
        )
        assert r_11_stream.status_code == 429
        assert r_11_stream.json()["detail"]["code"] == "ANALYSIS_QUOTA_EXCEEDED"
        assert int(r_11_stream.headers["Retry-After"]) >= 1

        # 11th request on /query also rejected -> cannot bypass via another endpoint!
        r_11_query = await client.post(
            f"/api/v1/datasets/{dataset.id}/query",
            json={"question": "11th direct query"},
            headers={"X-Idempotency-Key": "direct-q-11"},
        )
        assert r_11_query.status_code == 429

        # Deterministic non-chargeable endpoints still work at exhausted quota!
        assert (await client.get(f"/api/v1/datasets/{dataset.id}/preview")).status_code == 200
        assert (await client.get("/api/v1/sessions")).status_code == 200
        assert (await client.get("/api/v1/analysis/status")).status_code == 200
    finally:
        app.dependency_overrides.pop(get_llm_provider, None)


@pytest.mark.asyncio
async def test_privacy_retention_and_account_deletion_cascade(
    db_session: AsyncSession,
    tmp_path: Path,
) -> None:
    """Verify no raw questions in ledger, bounded retention cleanup, and user cascade delete."""
    user, ds, _ = await _create_user_and_dataset(
        db_session, tmp_path, email="privacy_quota@example.com"
    )
    now = datetime.now(UTC)
    secret_q = "Super secret revenue question?"
    fp = compute_request_fingerprint(
        user_id=user.id,
        dataset_id=ds.id,
        endpoint_kind="analysis",
        question=secret_q,
    )
    # Old terminal record (10 days old) + recent active charge (1h old)
    db_session.add_all(
        [
            AnalysisQuotaReservation(
                user_id=user.id,
                request_id="old-req",
                idempotency_key="old-idem",
                request_fingerprint=fp,
                endpoint_kind="analysis",
                status=QuotaReservationStatus.CHARGED.value,
                reserved_at=now - timedelta(days=10),
                reservation_expires_at=now - timedelta(days=10) + timedelta(seconds=180),
                charged_at=now - timedelta(days=10),
                created_at=now - timedelta(days=10),
                updated_at=now - timedelta(days=10),
            ),
            AnalysisQuotaReservation(
                user_id=user.id,
                request_id="recent-req",
                idempotency_key="recent-idem",
                request_fingerprint=fp,
                endpoint_kind="analysis",
                status=QuotaReservationStatus.CHARGED.value,
                reserved_at=now - timedelta(hours=1),
                reservation_expires_at=now - timedelta(hours=1) + timedelta(seconds=180),
                charged_at=now - timedelta(hours=1),
            ),
        ]
    )
    await db_session.commit()

    # Verify fingerprint never contains raw question text
    rows = (
        (
            await db_session.execute(
                select(AnalysisQuotaReservation).where(AnalysisQuotaReservation.user_id == user.id)
            )
        )
        .scalars()
        .all()
    )
    assert all(secret_q not in r.request_fingerprint for r in rows)

    # Retention cleanup removes only the 10-day-old record
    deleted = await quota_service.purge_expired_ledger_records(db_session)
    await db_session.commit()
    assert deleted == 1

    remaining_count = (
        await db_session.execute(
            select(func.count(AnalysisQuotaReservation.id)).where(
                AnalysisQuotaReservation.user_id == user.id
            )
        )
    ).scalar_one()
    assert remaining_count == 1

    # Deleting user cascades to remaining quota ledger records
    await db_session.delete(user)
    await db_session.commit()
    after_user_del = (
        await db_session.execute(
            select(func.count(AnalysisQuotaReservation.id)).where(
                AnalysisQuotaReservation.user_id == user.id
            )
        )
    ).scalar_one()
    assert after_user_del == 0


@pytest.mark.asyncio
async def test_database_failure_fails_closed_before_dispatch(
    db_session: AsyncSession,
    tmp_path: Path,
) -> None:
    """Verify DB failure during reservation or charge fails closed without LLM dispatch."""
    _user, ds, parquet_path = await _create_user_and_dataset(
        db_session, tmp_path, email="dbfail@example.com"
    )
    llm_called = 0

    def _handler(_req: LLMRequest) -> LLMResponse:
        nonlocal llm_called
        llm_called += 1
        return LLMResponse(content="{}", provider="mock", model="mock")

    provider = _ScriptedLLM("mock", "mock", _handler)
    svc = AnalysisService(llm_provider=provider, settings=Settings(_env_file=None))  # type: ignore[call-arg]

    async def _broken_charge() -> None:
        raise QuotaStorageUnavailableError()

    with pytest.raises(QuotaStorageUnavailableError):
        await svc.run_analysis(
            dataset=ds,
            question="Should fail closed",
            on_before_dispatch=_broken_charge,
        )
    assert llm_called == 0
    assert parquet_path.exists()


@pytest.mark.asyncio
async def test_cancellation_before_vs_after_dispatch_and_followup_accounting(
    client: AsyncClient,
    db_session: AsyncSession,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify cancel before vs after dispatch, follow-up sessions, and correction loop quota."""
    from app.api.v1.analysis import get_llm_provider
    from app.core.security import generate_session_token, hash_session_token
    from app.main import app
    from app.models.session import Session as AuthSession
    from app.services.cancellation_registry import cancellation_registry
    from app.services.storage import storage_service

    user, dataset, parquet_path = await _create_user_and_dataset(
        db_session, tmp_path, email="cancel_followup@example.com"
    )
    token = generate_session_token()
    db_session.add(
        AuthSession(
            user_id=user.id,
            token_hash=hash_session_token(token),
            expires_at=datetime.now(UTC) + timedelta(hours=1),
        )
    )
    await db_session.commit()
    client.cookies.set("analytiq_session", token)

    # 1. Cancel BEFORE dispatch using cancellation registry hook
    dispatch_count = 0

    orig_register = cancellation_registry.register

    async def _cancel_immediately_register(
        *, request_id: str, user_id: uuid.UUID, dataset_id: uuid.UUID
    ) -> asyncio.Event:
        ev = await orig_register(request_id=request_id, user_id=user_id, dataset_id=dataset_id)
        ev.set()
        return ev

    monkeypatch.setattr(cancellation_registry, "register", _cancel_immediately_register)
    monkeypatch.setattr(type(storage_service), "root_path", property(lambda _self: tmp_path))
    monkeypatch.setattr(storage_service, "get_parquet_file_path", lambda _id: parquet_path)

    def _counting_handler(req: LLMRequest) -> LLMResponse:
        nonlocal dispatch_count
        dispatch_count += 1
        prompt_text = " ".join(m.content for m in req.messages)
        if "Intent" in prompt_text or ("intent" in prompt_text and "SQL" not in prompt_text):
            return LLMResponse(
                content=json.dumps(
                    {"intent": "analytical_query", "confidence": 0.99, "reasoning": "Clear"}
                ),
                provider="mock",
                model="mock",
            )
        if "interpretation" in prompt_text.lower() or "summary" in prompt_text.lower():
            return LLMResponse(
                content=json.dumps(
                    {
                        "summary": "Revenue is 300.",
                        "key_findings": ["Total revenue is 300."],
                        "follow_up_questions": [],
                    }
                ),
                provider="mock",
                model="mock",
            )
        return LLMResponse(
            content=json.dumps(
                {
                    "status": "ready",
                    "intent": "Total revenue",
                    "sql": "SELECT SUM(revenue) AS total_rev FROM dataset",
                }
            ),
            provider="mock",
            model="mock",
        )

    provider = _ScriptedLLM("mock", "mock", _counting_handler)
    app.dependency_overrides[get_llm_provider] = lambda: provider
    try:
        r_pre_cancel = await client.post(
            f"/api/v1/datasets/{dataset.id}/analysis/stream",
            json={"question": "Pre-dispatch cancelled question"},
            headers={"X-Idempotency-Key": "pre-cancel-1"},
        )
        assert r_pre_cancel.status_code == 200
        assert dispatch_count == 0
        q_after_pre = await client.get("/api/v1/analysis/quota")
        assert q_after_pre.json()["used"] == 0
        assert q_after_pre.json()["remaining"] == 10

        # Restore normal cancellation_registry.register
        monkeypatch.setattr(cancellation_registry, "register", orig_register)

        # 2. First question + follow-up in same session -> 2 units total (not per LLM call)
        r_first = await client.post(
            f"/api/v1/datasets/{dataset.id}/analysis",
            json={"question": "First session question"},
            headers={"X-Idempotency-Key": "sess-q-1"},
        )
        assert r_first.status_code == 200
        session_id = r_first.json()["session_id"]
        assert session_id is not None

        r_followup = await client.post(
            f"/api/v1/datasets/{dataset.id}/analysis",
            json={"question": "Follow up question", "session_id": session_id},
            headers={"X-Idempotency-Key": "sess-q-2"},
        )
        assert r_followup.status_code == 200
        q_after_followup = await client.get("/api/v1/analysis/quota")
        assert q_after_followup.json()["used"] == 2
        assert q_after_followup.json()["remaining"] == 8

        # 3. Provider failure AFTER dispatch (inside direct query) -> still charges 1 unit
        def _failing_after_dispatch(_req: LLMRequest) -> LLMResponse:
            raise LLMProviderUnavailableError("503 upstream", provider="mock")

        app.dependency_overrides[get_llm_provider] = lambda: _ScriptedLLM(
            "mock", "mock", _failing_after_dispatch
        )
        r_fail_after = await client.post(
            f"/api/v1/datasets/{dataset.id}/query",
            json={"question": "Fails after dispatch"},
            headers={"X-Idempotency-Key": "fail-after-1"},
        )
        assert r_fail_after.status_code == 200
        assert r_fail_after.json()["status"] == "provider_unavailable"
        q_after_fail = await client.get("/api/v1/analysis/quota")
        assert q_after_fail.json()["used"] == 3
        assert q_after_fail.json()["remaining"] == 7
    finally:
        app.dependency_overrides.pop(get_llm_provider, None)


@pytest.mark.asyncio
async def test_logout_login_restart_persistence_and_individual_expiry(
    client: AsyncClient,
    db_session: AsyncSession,
    tmp_path: Path,
) -> None:
    """Verify quota survives logout/login, backend service restart, and individual expiry."""
    from app.core.security import hash_password

    user = User(
        email="persist_login@example.com",
        password_hash=hash_password("StrongPass123!"),
        display_name="Persist Tester",
    )
    db_session.add(user)
    await db_session.flush()
    ds = _make_ready_dataset(owner_id=user.id, parquet_path=tmp_path / f"{uuid.uuid4()}.parquet")
    db_session.add(ds)

    now = await QuotaService._get_db_now(db_session)
    for i in range(10):
        c_ts = now - timedelta(minutes=350 - i * 10)
        db_session.add(
            AnalysisQuotaReservation(
                user_id=user.id,
                request_id=f"p-req-{i}",
                idempotency_key=f"p-idem-{i}",
                request_fingerprint=f"p-fp-{i}",
                endpoint_kind="analysis",
                status=QuotaReservationStatus.CHARGED.value,
                reserved_at=c_ts,
                reservation_expires_at=c_ts + timedelta(seconds=180),
                charged_at=c_ts,
                workflow_status="completed",
            )
        )
    await db_session.commit()

    # Login -> exhausted 10/10
    r_login1 = await client.post(
        "/api/v1/auth/login",
        json={"email": "persist_login@example.com", "password": "StrongPass123!"},
    )
    assert r_login1.status_code == 200
    assert (await client.get("/api/v1/analysis/quota")).json()["remaining"] == 0

    # Logout and log back in -> still exhausted 10/10
    assert (await client.post("/api/v1/auth/logout")).status_code == 200
    r_login2 = await client.post(
        "/api/v1/auth/login",
        json={"email": "persist_login@example.com", "password": "StrongPass123!"},
    )
    assert r_login2.status_code == 200
    assert (await client.get("/api/v1/analysis/quota")).json()["remaining"] == 0

    # Fresh QuotaService instance (simulating backend restart)
    fresh_svc = QuotaService()
    q_restart = await fresh_svc.get_quota_status(db_session, user_id=user.id)
    assert q_restart.used == 10
    assert q_restart.remaining == 0

    # Expire 1st charge, then 2nd charge individually
    for req_id, expected_used, expected_rem in [("p-req-0", 9, 1), ("p-req-1", 8, 2)]:
        row = (
            await db_session.execute(
                select(AnalysisQuotaReservation).where(
                    AnalysisQuotaReservation.user_id == user.id,
                    AnalysisQuotaReservation.request_id == req_id,
                )
            )
        ).scalar_one()
        row.charged_at = now - timedelta(seconds=21605)
        await db_session.commit()
        snap = await fresh_svc.get_quota_status(db_session, user_id=user.id)
        assert snap.used == expected_used
        assert snap.remaining == expected_rem


@pytest.mark.asyncio
async def test_clock_timestamp_lock_wait_deterministic_exhausted_retention_and_sse_replay(
    client: AsyncClient,
    db_session: AsyncSession,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Close M8.3.3 A.1/A.2/A.3/A.5: lock clock, free preflight, retention, SSE replay."""
    from app.api.v1.analysis import get_llm_provider
    from app.core.security import generate_session_token, hash_session_token
    from app.main import app
    from app.models.session import Session as AuthSession
    from app.services.storage import storage_service

    user, dataset, parquet_path = await _create_user_and_dataset(
        db_session, tmp_path, email="m833_closure@example.com"
    )
    other_user, other_ds, _ = await _create_user_and_dataset(
        db_session, tmp_path, email="m833_other@example.com"
    )
    token = generate_session_token()
    db_session.add(
        AuthSession(
            user_id=user.id,
            token_hash=hash_session_token(token),
            expires_at=datetime.now(UTC) + timedelta(hours=1),
        )
    )
    await db_session.commit()
    client.cookies.set("analytiq_session", token)

    factory = get_test_session_factory()
    svc = QuotaService(cleanup_interval_seconds=0.0)
    cfg = Settings(
        _env_file=None,  # type: ignore[call-arg]
        analysis_user_quota_enabled=True,
        analysis_user_quota_limit=10,
        analysis_user_quota_window_seconds=21600,
    )

    # A.1: Hold user row lock in Session 1 while a reservation expires during the wait;
    # Session 2 waits on the lock, reads clock_timestamp() > tx start, expires old row, and admits!
    fp = compute_request_fingerprint(
        user_id=user.id,
        dataset_id=dataset.id,
        endpoint_kind="analysis",
        question="Wait lock check",
    )
    async with factory() as s1:
        async with s1.begin():
            t0 = await svc._get_db_now(s1)
            s1.add(
                AnalysisQuotaReservation(
                    user_id=user.id,
                    request_id="expiring-while-waiting",
                    idempotency_key="exp-wait-0",
                    request_fingerprint=fp,
                    endpoint_kind="analysis",
                    status=QuotaReservationStatus.RESERVED.value,
                    reserved_at=t0 - timedelta(seconds=10),
                    reservation_expires_at=t0 + timedelta(milliseconds=250),
                )
            )
            # Exhaust remaining 9 slots so capacity is 0 until expiring-while-waiting expires
            for i in range(9):
                c_at = t0 - timedelta(minutes=10 + i)
                s1.add(
                    AnalysisQuotaReservation(
                        user_id=user.id,
                        request_id=f"fill-{i}",
                        idempotency_key=f"fill-idem-{i}",
                        request_fingerprint=fp,
                        endpoint_kind="analysis",
                        status=QuotaReservationStatus.CHARGED.value,
                        reserved_at=c_at,
                        reservation_expires_at=c_at + timedelta(seconds=180),
                        charged_at=c_at,
                        workflow_status="completed",
                    )
                )

    async def _hold_lock() -> None:
        async with factory() as lock_s:
            async with lock_s.begin():
                await lock_s.execute(select(User.id).where(User.id == user.id).with_for_update())
                await asyncio.sleep(0.45)

    hold_task = asyncio.create_task(_hold_lock())
    await asyncio.sleep(0.05)
    # Session 2 starts before expiry (+0.05s) but waits ~0.4s for lock -> clock_timestamp sees it!
    admitted = await svc.reserve_or_check_idempotency(
        factory,
        user_id=user.id,
        request_id=str(uuid.uuid4()),
        idempotency_key="post-lock-admit",
        request_fingerprint=fp,
        endpoint_kind="analysis",
        settings=cfg,
    )
    await hold_task
    assert admitted.action == "reserved"
    assert admitted.reservation_id is not None

    # A.3: Insert an 8-day-old terminal record and trigger bounded periodic cleanup via reservation
    old_ts = datetime.now(UTC) - timedelta(days=8)
    async with factory() as seed_s:
        async with seed_s.begin():
            seed_s.add(
                AnalysisQuotaReservation(
                    user_id=other_user.id,
                    request_id="old-retention-row",
                    idempotency_key="old-ret-idem",
                    request_fingerprint="old-fp",
                    endpoint_kind="analysis",
                    status=QuotaReservationStatus.RELEASED.value,
                    reserved_at=old_ts,
                    reservation_expires_at=old_ts + timedelta(seconds=180),
                    released_at=old_ts,
                    created_at=old_ts,
                    updated_at=old_ts,
                )
            )
    await svc.reserve_or_check_idempotency(
        factory,
        user_id=other_user.id,
        request_id=str(uuid.uuid4()),
        idempotency_key="trigger-retention",
        request_fingerprint=compute_request_fingerprint(
            user_id=other_user.id,
            dataset_id=other_ds.id,
            endpoint_kind="analysis",
            question="Trigger retention",
        ),
        endpoint_kind="analysis",
        settings=cfg,
    )
    async with factory() as check_s:
        old_left = (
            await check_s.execute(
                select(AnalysisQuotaReservation).where(
                    AnalysisQuotaReservation.request_id == "old-retention-row"
                )
            )
        ).scalar_one_or_none()
        assert old_left is None

    # A.5: SSE replay event ordering + no extra LLM call + no duplicate charge
    # Reset user's ledger to 1 free slot, run /analysis/stream, then replay same idempotency key
    async with factory() as reset_s:
        async with reset_s.begin():
            row = (
                await reset_s.execute(
                    select(AnalysisQuotaReservation).where(
                        AnalysisQuotaReservation.id == admitted.reservation_id
                    )
                )
            ).scalar_one()
            row.status = QuotaReservationStatus.RELEASED.value
            row.released_at = datetime.now(UTC)

    llm_calls = 0

    def _sse_handler(req: LLMRequest) -> LLMResponse:
        nonlocal llm_calls
        llm_calls += 1
        txt = " ".join(m.content for m in req.messages)
        if "interpretation" in txt.lower() or "summary" in txt.lower():
            return LLMResponse(
                content=json.dumps(
                    {
                        "summary": "Total revenue is 300.",
                        "key_findings": ["Total revenue is 300."],
                        "follow_up_questions": [],
                    }
                ),
                provider="mock",
                model="mock",
            )
        return LLMResponse(
            content=json.dumps(
                {
                    "status": "ready",
                    "intent": "Total revenue",
                    "sql": "SELECT SUM(revenue) AS total_rev FROM dataset",
                }
            ),
            provider="mock",
            model="mock",
        )

    monkeypatch.setattr(type(storage_service), "root_path", property(lambda _self: tmp_path))
    monkeypatch.setattr(storage_service, "get_parquet_file_path", lambda _id: parquet_path)
    app.dependency_overrides[get_llm_provider] = lambda: _ScriptedLLM("mock", "mock", _sse_handler)
    try:
        r_stream1 = await client.post(
            f"/api/v1/datasets/{dataset.id}/analysis/stream",
            json={"question": "What is total revenue?"},
            headers={"X-Idempotency-Key": "sse-replay-key"},
        )
        assert r_stream1.status_code == 200
        calls_after_first = llm_calls
        assert calls_after_first >= 1

        # Replay exact same stream request -> exact SSE sequence, 0 LLM calls
        r_stream2 = await client.post(
            f"/api/v1/datasets/{dataset.id}/analysis/stream",
            json={"question": "What is total revenue?"},
            headers={"X-Idempotency-Key": "sse-replay-key"},
        )
        assert r_stream2.status_code == 200
        assert llm_calls == calls_after_first
        evts = [
            json.loads(line.removeprefix("data: ").strip())
            for line in r_stream2.text.splitlines()
            if line.startswith("data:")
        ]
        assert [e["event_type"] for e in evts] == ["accepted", "result", "completed"]
        assert evts[1]["result"]["rows"] == [[300.0]]

        # A.2: User quota is exhausted (10/10), yet deterministic preflight succeeds at 0 cost!
        assert (await client.get("/api/v1/analysis/quota")).json()["remaining"] == 0
        r_det = await client.post(
            f"/api/v1/datasets/{dataset.id}/analysis",
            json={"question": "forecast revenue next year"},
            headers={"X-Idempotency-Key": "det-free-1"},
        )
        assert r_det.status_code == 200
        assert r_det.json()["status"] == "unsupported"
        assert llm_calls == calls_after_first
        assert (await client.get("/api/v1/analysis/quota")).json()["remaining"] == 0
    finally:
        app.dependency_overrides.pop(get_llm_provider, None)
