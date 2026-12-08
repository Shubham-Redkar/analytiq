"""AnalytIQ API v1 - Dataset Analytical Query and Multi-Agent Orchestration Endpoints."""

import asyncio
import logging
import time
import uuid
from collections.abc import AsyncGenerator
from typing import Any, NoReturn

from fastapi import APIRouter, Depends, Header, HTTPException, Response, status
from fastapi.responses import StreamingResponse

from app.analysis.admission import AnalyticalOverloadError
from app.analysis.service import AnalysisService
from app.api.deps import CurrentUser, DatabaseSession
from app.core.config import Settings, get_settings
from app.llm.budgets import (
    ProviderBudgetError,
    ProviderBudgetExhaustedError,
    provider_budget_service,
)
from app.llm.contracts import LLMProvider
from app.llm.factory import create_llm_provider
from app.orchestration.contracts import OrchestrationResult
from app.orchestration.service import OrchestrationService
from app.schemas.analysis import (
    AnalysisQueryRequest,
    AnalysisQueryResponse,
    AnalysisStatusResponse,
    WorkflowAnalysisResponse,
)
from app.schemas.provider_budget import SharedCapacityErrorDetail
from app.schemas.quota import QuotaStatusResponse
from app.schemas.stream import CancellationResponse, StreamProgressEvent
from app.services.cancellation_registry import cancellation_registry
from app.services.dataset_service import dataset_service
from app.services.history_service import history_service
from app.services.quota_service import (
    AnalysisQuotaExceededError,
    QuotaAdmissionDecision,
    QuotaDuplicateInProgressError,
    QuotaDuplicateProcessedError,
    QuotaIdempotencyConflictError,
    QuotaServiceError,
    QuotaStorageUnavailableError,
    compute_request_fingerprint,
    make_session_factory_from_db,
    quota_service,
    validate_idempotency_key,
)

logger = logging.getLogger(__name__)

router = APIRouter()

# Singleton or cached provider reference for the API lifecycle
_cached_llm_provider: LLMProvider | None = None


def get_llm_provider(
    settings: Settings = Depends(get_settings),  # noqa: B008
) -> LLMProvider:
    """Dependency that yields the active LLM provider."""
    global _cached_llm_provider
    if _cached_llm_provider is None:
        _cached_llm_provider = create_llm_provider(settings)
    return _cached_llm_provider


async def close_cached_llm_provider() -> None:
    """Release cached LLM provider resources on application shutdown."""
    global _cached_llm_provider
    if _cached_llm_provider is not None:
        await _cached_llm_provider.close()
        _cached_llm_provider = None


def get_analysis_service(
    llm_provider: LLMProvider = Depends(get_llm_provider),  # noqa: B008
    settings: Settings = Depends(get_settings),  # noqa: B008
) -> AnalysisService:
    """Dependency providing an initialized AnalysisService instance."""
    return AnalysisService(llm_provider=llm_provider, settings=settings)


def get_orchestration_service(
    llm_provider: LLMProvider = Depends(get_llm_provider),  # noqa: B008
    settings: Settings = Depends(get_settings),  # noqa: B008
) -> OrchestrationService:
    """Dependency providing an initialized OrchestrationService instance."""
    return OrchestrationService(llm_provider=llm_provider, settings=settings)


@router.get(
    "/status",
    response_model=AnalysisStatusResponse,
    summary="Check analytical capability and LLM provider connectivity status",
)
async def check_analysis_status(
    db: DatabaseSession,
    llm_provider: LLMProvider = Depends(get_llm_provider),  # noqa: B008
    settings: Settings = Depends(get_settings),  # noqa: B008
) -> AnalysisStatusResponse:
    """Lightweight diagnostic probe verifying LLM provider connectivity and local capacity."""
    health = await llm_provider.health_check()
    meta = dict(health.metadata or {})
    routing_mode = str(meta.get("routing_mode", "single"))
    availability = meta.get("availability")
    overall_available = health.available
    overall_status = health.status
    overall_error = health.error
    primary_meta = dict(meta["primary"]) if isinstance(meta.get("primary"), dict) else None
    fallback_meta = dict(meta["fallback"]) if isinstance(meta.get("fallback"), dict) else None

    if settings.llm_global_budget_enabled:
        try:
            if routing_mode == "automatic" and primary_meta and fallback_meta:
                p_diag = await provider_budget_service.get_diagnostics(
                    db,
                    provider_name=str(primary_meta.get("provider", health.provider)),
                    model_name=str(primary_meta.get("model", health.model)),
                    settings=settings,
                )
                f_diag = await provider_budget_service.get_diagnostics(
                    db,
                    provider_name=str(fallback_meta.get("provider", "")),
                    model_name=str(fallback_meta.get("model", "")),
                    settings=settings,
                )
                primary_meta["budget_available"] = p_diag.available
                primary_meta["budget_verification_status"] = p_diag.verification_status
                fallback_meta["budget_available"] = f_diag.available
                fallback_meta["budget_verification_status"] = f_diag.verification_status

                p_usable = (
                    bool(primary_meta.get("available"))
                    and primary_meta.get("circuit_state") != "open"
                    and p_diag.available
                )
                f_usable = (
                    bool(fallback_meta.get("available"))
                    and fallback_meta.get("circuit_state") != "open"
                    and f_diag.available
                )
                if p_usable:
                    availability = "available"
                    overall_available = True
                    overall_status = "ready"
                    overall_error = None
                elif f_usable:
                    availability = "degraded"
                    overall_available = True
                    overall_status = "degraded"
                    overall_error = None
                elif (bool(primary_meta.get("available")) and not p_diag.available) or (
                    bool(fallback_meta.get("available")) and not f_diag.available
                ):
                    availability = "capacity_limited"
                    overall_available = False
                    overall_status = "capacity_limited"
                    overall_error = (
                        "Shared AI analysis capacity is temporarily limited. "
                        "Please try again later."
                    )
            elif health.provider in ("gemini", "groq"):
                diag = await provider_budget_service.get_diagnostics(
                    db,
                    provider_name=health.provider,
                    model_name=health.model,
                    settings=settings,
                )
                if health.available and not diag.available:
                    availability = "capacity_limited"
                    overall_available = False
                    overall_status = "capacity_limited"
                    overall_error = (
                        "Shared AI analysis capacity is temporarily limited. "
                        "Please try again later."
                    )
        except Exception:
            logger.debug("Provider budget status probe skipped due to DB error", exc_info=True)

    return AnalysisStatusResponse(
        analysis_available=overall_available,
        provider=health.provider,
        model=health.model,
        processing_mode="cloud" if health.provider in ("gemini", "groq") else "local",
        status=overall_status,
        error=overall_error,
        timestamp=health.timestamp,
        routing_mode=routing_mode,
        availability=availability,
        primary=primary_meta,
        fallback=fallback_meta,
    )


def _raise_capacity_http_exception(
    exc: ProviderBudgetError,
    *,
    user_quota_charged: bool,
) -> NoReturn:
    """Translate ProviderBudgetError into a sanitized HTTP 503 capacity error."""
    retry_at = getattr(exc, "retry_at", None)
    retry_after = getattr(exc, "retry_after_seconds", None)
    headers: dict[str, str] | None = None
    if isinstance(retry_after, int) and retry_after > 0:
        headers = {"Retry-After": str(retry_after)}
    detail_model = SharedCapacityErrorDetail(
        code="AI_CAPACITY_UNAVAILABLE",
        message="AI analysis capacity is temporarily unavailable. Please try again later.",
        retry_at=retry_at,
        user_quota_charged=user_quota_charged,
    )
    raise HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail=detail_model.model_dump(mode="json"),
        headers=headers,
    ) from exc


async def _check_prestream_shared_capacity(
    db: DatabaseSession,
    *,
    llm_provider: LLMProvider,
    settings: Settings,
) -> ProviderBudgetExhaustedError | None:
    """Return a capacity error pre-stream when all active cloud provider budgets are exhausted."""
    if not settings.llm_global_budget_enabled:
        return None
    try:
        health = await llm_provider.health_check()
        meta = health.metadata or {}
        if meta.get("routing_mode") == "automatic":
            p_meta = meta.get("primary") or {}
            f_meta = meta.get("fallback") or {}
            p_diag = await provider_budget_service.get_diagnostics(
                db,
                provider_name=str(p_meta.get("provider", health.provider)),
                model_name=str(p_meta.get("model", health.model)),
                settings=settings,
            )
            f_diag = await provider_budget_service.get_diagnostics(
                db,
                provider_name=str(f_meta.get("provider", settings.llm_fallback_provider)),
                model_name=str(f_meta.get("model", settings.llm_fallback_model)),
                settings=settings,
            )
            if not p_diag.available and not f_diag.available:
                candidates = [
                    dt
                    for dt in (p_diag.estimated_recovery_at, f_diag.estimated_recovery_at)
                    if dt is not None
                ]
                retry_at = min(candidates) if candidates else None
                retry_after = (
                    max(1, int((retry_at - p_diag.server_time).total_seconds()))
                    if retry_at is not None
                    else None
                )
                return ProviderBudgetExhaustedError(
                    provider=f_diag.provider,
                    scope_key=f_diag.scope_key,
                    limiting_dimensions=f_diag.limiting_dimensions,
                    retry_at=retry_at,
                    retry_after_seconds=retry_after,
                )
        elif health.provider in ("gemini", "groq"):
            diag = await provider_budget_service.get_diagnostics(
                db,
                provider_name=health.provider,
                model_name=health.model,
                settings=settings,
            )
            if not diag.available:
                retry_after = (
                    max(1, int((diag.estimated_recovery_at - diag.server_time).total_seconds()))
                    if diag.estimated_recovery_at is not None
                    else None
                )
                return ProviderBudgetExhaustedError(
                    provider=diag.provider,
                    scope_key=diag.scope_key,
                    limiting_dimensions=diag.limiting_dimensions,
                    retry_at=diag.estimated_recovery_at,
                    retry_after_seconds=retry_after,
                )
    except Exception:
        logger.debug("Prestream shared capacity check failed softly", exc_info=True)
    return None


def _raise_quota_http_exception(exc: QuotaServiceError) -> NoReturn:
    """Translate QuotaServiceError subclasses into structured HTTP responses."""
    if isinstance(exc, AnalysisQuotaExceededError):
        headers: dict[str, str] | None = None
        if exc.retry_after_seconds is not None:
            headers = {"Retry-After": str(exc.retry_after_seconds)}
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail={
                "code": exc.code,
                "message": exc.message,
                "quota": exc.quota.model_dump(mode="json"),
            },
            headers=headers,
        ) from exc
    if isinstance(
        exc,
        (
            QuotaIdempotencyConflictError,
            QuotaDuplicateInProgressError,
            QuotaDuplicateProcessedError,
        ),
    ):
        sess_id = getattr(exc, "session_id", None)
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": exc.code,
                "message": exc.message,
                "request_id": getattr(exc, "request_id", None),
                "session_id": str(sess_id) if sess_id is not None else None,
            },
        ) from exc
    if isinstance(exc, QuotaStorageUnavailableError):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={"code": exc.code, "message": exc.message},
        ) from exc
    raise HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail={"code": exc.code, "message": exc.message},
    ) from exc


async def _admit_analytical_quota(
    *,
    db: DatabaseSession,
    user_id: uuid.UUID,
    dataset_id: uuid.UUID,
    payload: AnalysisQueryRequest,
    endpoint_kind: str,
    x_idempotency_key: str | None,
    settings: Settings,
) -> QuotaAdmissionDecision:
    """Validate idempotency key and atomically reserve a quota slot."""
    raw_key = x_idempotency_key if x_idempotency_key is not None else payload.idempotency_key
    try:
        idem_key = validate_idempotency_key(raw_key)
    except ValueError as ve:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"code": "INVALID_IDEMPOTENCY_KEY", "message": str(ve)},
        ) from ve

    fingerprint = compute_request_fingerprint(
        user_id=user_id,
        dataset_id=dataset_id,
        endpoint_kind=endpoint_kind,
        question=payload.question,
        session_id=payload.session_id,
    )
    req_id = str(uuid.uuid4())
    session_factory = make_session_factory_from_db(db)
    try:
        return await quota_service.reserve_or_check_idempotency(
            session_factory,
            user_id=user_id,
            request_id=req_id,
            idempotency_key=idem_key,
            request_fingerprint=fingerprint,
            endpoint_kind=endpoint_kind,
            session_id=payload.session_id,
            settings=settings,
        )
    except QuotaServiceError as qse:
        _raise_quota_http_exception(qse)


async def _try_replay_workflow_run(
    *,
    db: DatabaseSession,
    user_id: uuid.UUID,
    dataset_id: uuid.UUID,
    session_id: uuid.UUID,
    request_id: str,
) -> WorkflowAnalysisResponse | None:
    """Safely replay an already-completed analytical run for an idempotent retry."""
    session_resp = await history_service.get_session(db=db, session_id=session_id, user_id=user_id)
    if session_resp is None:
        return None
    for run in session_resp.runs:
        if run.request_id == request_id:
            return WorkflowAnalysisResponse(
                request_id=run.request_id,
                dataset_id=dataset_id,
                session_id=session_resp.id,
                status=run.status,
                question=run.question,
                intent=run.intent,
                clarification=run.clarification,
                interpretation=None,
                executed_sql=run.executed_sql,
                columns=run.columns,
                rows=run.rows,
                returned_row_count=run.returned_row_count,
                dataset_row_count=run.dataset_row_count,
                total_row_count=run.total_row_count,
                truncated=run.truncated,
                unsupported_reason=run.unsupported_reason,
                error_message=run.error_message,
                evidence=run.evidence,
                verification=run.verification,
                provenance=run.evidence.provenance if run.evidence else None,
            )
    return None


@router.get(
    "/quota",
    response_model=QuotaStatusResponse,
    summary="Get authenticated user's rolling analytical query quota status",
)
async def get_analysis_quota_status(
    response: Response,
    current_user: CurrentUser,
    db: DatabaseSession,
    settings: Settings = Depends(get_settings),  # noqa: B008
) -> QuotaStatusResponse:
    """Return authoritative rolling-window analytical usage for the authenticated user."""
    response.headers["Cache-Control"] = "no-store, private"
    try:
        return await quota_service.get_quota_status(
            db,
            user_id=current_user.id,
            settings=settings,
        )
    except QuotaServiceError as qse:
        _raise_quota_http_exception(qse)


@router.post(
    "/{dataset_id}/query",
    response_model=AnalysisQueryResponse,
    summary="Submit analytical query against owned dataset (M3 endpoint)",
)
async def execute_dataset_query(
    dataset_id: uuid.UUID,
    payload: AnalysisQueryRequest,
    current_user: CurrentUser,
    db: DatabaseSession,
    x_idempotency_key: str | None = Header(default=None, alias="X-Idempotency-Key"),
    settings: Settings = Depends(get_settings),  # noqa: B008
    analysis_service: AnalysisService = Depends(get_analysis_service),  # noqa: B008
) -> AnalysisQueryResponse:
    """Execute authenticated analytical query against authorized dataset.

    Enforces:
    - User authentication (CurrentUser)
    - Dataset ownership (404 if not found or owned by another user)
    - Dataset readiness (must be in status 'ready')
    - Persistent rolling-window per-user quota and idempotency
    - AST-based SQL security policy and DuckDB execution isolation
    """
    dataset = await dataset_service.get_dataset(
        db=db,
        dataset_id=dataset_id,
        owner_id=current_user.id,
    )
    if not dataset:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Dataset with id '{dataset_id}' not found.",
        )

    if dataset.status != "ready":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Dataset is in '{dataset.status}' state and not ready for analytical queries.",
        )

    decision = await _admit_analytical_quota(
        db=db,
        user_id=current_user.id,
        dataset_id=dataset_id,
        payload=payload,
        endpoint_kind="query",
        x_idempotency_key=x_idempotency_key,
        settings=settings,
    )
    session_factory = make_session_factory_from_db(db)
    reservation_id = decision.reservation_id

    async def _charge_on_dispatch() -> None:
        if reservation_id is not None:
            await quota_service.charge_reservation_on_dispatch(
                session_factory,
                user_id=current_user.id,
                reservation_id=reservation_id,
            )

    try:
        result = await analysis_service.run_analysis(
            dataset=dataset,
            question=payload.question,
            request_id=decision.request_id,
            on_before_dispatch=_charge_on_dispatch if reservation_id is not None else None,
            user_id=current_user.id,
            user_quota_reservation_id=reservation_id,
            budget_service=provider_budget_service,
            budget_session_factory=session_factory,
        )
    except AnalyticalOverloadError as oe:
        if reservation_id is not None:
            await quota_service.release_reservation_if_unspent(
                session_factory,
                user_id=current_user.id,
                reservation_id=reservation_id,
                reason="admission_overloaded",
                workflow_status="failed",
            )
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=oe.message,
            headers={"Retry-After": str(oe.retry_after)},
        ) from oe
    except ProviderBudgetError as pbe:
        user_charged = False
        if reservation_id is not None:
            released = await quota_service.release_reservation_if_unspent(
                session_factory,
                user_id=current_user.id,
                reservation_id=reservation_id,
                reason="provider_budget_denied",
                workflow_status="failed",
            )
            user_charged = not released
        _raise_capacity_http_exception(pbe, user_quota_charged=user_charged)
    except QuotaServiceError as qse:
        if reservation_id is not None:
            await quota_service.release_reservation_if_unspent(
                session_factory,
                user_id=current_user.id,
                reservation_id=reservation_id,
                reason="quota_dispatch_blocked",
                workflow_status="failed",
            )
        _raise_quota_http_exception(qse)
    except BaseException:
        if reservation_id is not None:
            await quota_service.release_reservation_if_unspent(
                session_factory,
                user_id=current_user.id,
                reservation_id=reservation_id,
                reason="request_aborted_before_dispatch",
                workflow_status="failed",
            )
        raise

    if reservation_id is not None:
        released = await quota_service.release_reservation_if_unspent(
            session_factory,
            user_id=current_user.id,
            reservation_id=reservation_id,
            reason="no_provider_dispatch",
            workflow_status=result.status,
        )
        if not released:
            await quota_service.mark_workflow_finished(
                session_factory,
                user_id=current_user.id,
                reservation_id=reservation_id,
                workflow_status=result.status,
            )

    return AnalysisQueryResponse.model_validate(result)


@router.post(
    "/{dataset_id}/analysis",
    response_model=WorkflowAnalysisResponse,
    summary="Submit query to LangGraph analytical workflow (M4 endpoint)",
)
async def execute_dataset_workflow_analysis(
    dataset_id: uuid.UUID,
    payload: AnalysisQueryRequest,
    current_user: CurrentUser,
    db: DatabaseSession,
    x_idempotency_key: str | None = Header(default=None, alias="X-Idempotency-Key"),
    settings: Settings = Depends(get_settings),  # noqa: B008
    orchestration_service: OrchestrationService = Depends(get_orchestration_service),  # noqa: B008
) -> WorkflowAnalysisResponse:
    """Execute authenticated analytical query via LangGraph multi-agent workflow."""
    dataset = await dataset_service.get_dataset(
        db=db,
        dataset_id=dataset_id,
        owner_id=current_user.id,
    )
    if not dataset:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Dataset with id '{dataset_id}' not found.",
        )

    if dataset.status != "ready":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Dataset is in '{dataset.status}' state and not ready for analytical queries.",
        )

    if orchestration_service.will_shortcut_deterministically(dataset, payload.question):
        decision = QuotaAdmissionDecision(
            action="deterministic_preflight",
            reservation_id=None,
            request_id=str(uuid.uuid4()),
            idempotency_key=validate_idempotency_key(x_idempotency_key or payload.idempotency_key),
            session_id=payload.session_id,
        )
    else:
        decision = await _admit_analytical_quota(
            db=db,
            user_id=current_user.id,
            dataset_id=dataset_id,
            payload=payload,
            endpoint_kind="analysis",
            x_idempotency_key=x_idempotency_key,
            settings=settings,
        )

    if decision.action == "replay_session" and decision.session_id is not None:
        replayed = await _try_replay_workflow_run(
            db=db,
            user_id=current_user.id,
            dataset_id=dataset_id,
            session_id=decision.session_id,
            request_id=decision.request_id,
        )
        if replayed is not None:
            return replayed
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "ANALYSIS_DUPLICATE_REQUEST",
                "message": "This request identity has already been processed.",
                "request_id": decision.request_id,
                "session_id": str(decision.session_id),
            },
        )

    session = await history_service.get_or_create_session(
        db=db,
        user_id=current_user.id,
        dataset_id=dataset_id,
        session_id=payload.session_id,
        initial_question=payload.question,
    )
    conv_context = history_service.build_conversation_context(session)
    session_factory = make_session_factory_from_db(db)
    reservation_id = decision.reservation_id

    async def _charge_on_dispatch() -> None:
        if reservation_id is not None:
            await quota_service.charge_reservation_on_dispatch(
                session_factory,
                user_id=current_user.id,
                reservation_id=reservation_id,
            )

    try:
        result = await orchestration_service.execute_workflow(
            dataset=dataset,
            question=payload.question,
            user_id=current_user.id,
            request_id=decision.request_id,
            conversation_context=conv_context,
            on_failover_event=None,
            on_before_dispatch=_charge_on_dispatch if reservation_id is not None else None,
            user_quota_reservation_id=reservation_id,
            budget_service=provider_budget_service,
            budget_session_factory=session_factory,
        )
    except AnalyticalOverloadError as oe:
        if reservation_id is not None:
            await quota_service.release_reservation_if_unspent(
                session_factory,
                user_id=current_user.id,
                reservation_id=reservation_id,
                reason="admission_overloaded",
                workflow_status="failed",
            )
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=oe.message,
            headers={"Retry-After": str(oe.retry_after)},
        ) from oe
    except ProviderBudgetError as pbe:
        user_charged = False
        if reservation_id is not None:
            released = await quota_service.release_reservation_if_unspent(
                session_factory,
                user_id=current_user.id,
                reservation_id=reservation_id,
                reason="provider_budget_denied",
                workflow_status="failed",
            )
            user_charged = not released
        _raise_capacity_http_exception(pbe, user_quota_charged=user_charged)
    except QuotaServiceError as qse:
        if reservation_id is not None:
            await quota_service.release_reservation_if_unspent(
                session_factory,
                user_id=current_user.id,
                reservation_id=reservation_id,
                reason="quota_dispatch_blocked",
                workflow_status="failed",
            )
        _raise_quota_http_exception(qse)
    except BaseException:
        if reservation_id is not None:
            await quota_service.release_reservation_if_unspent(
                session_factory,
                user_id=current_user.id,
                reservation_id=reservation_id,
                reason="request_aborted_before_dispatch",
                workflow_status="failed",
            )
        raise

    response_model = WorkflowAnalysisResponse.model_validate(result)
    response_model.session_id = session.id

    # Persist in session
    try:
        await history_service.persist_run(
            db=db,
            session=session,
            response=response_model,
        )
    except Exception as exc:
        logger.warning("Failed to persist run: %s", exc)

    if reservation_id is not None:
        wf_status = result.status.value if hasattr(result.status, "value") else str(result.status)
        released = await quota_service.release_reservation_if_unspent(
            session_factory,
            user_id=current_user.id,
            reservation_id=reservation_id,
            reason="no_provider_dispatch",
            workflow_status=wf_status,
        )
        if not released:
            await quota_service.mark_workflow_finished(
                session_factory,
                user_id=current_user.id,
                reservation_id=reservation_id,
                workflow_status=wf_status,
                session_id=session.id,
            )

    return response_model


@router.post(
    "/{dataset_id}/analysis/stream",
    summary="Submit query to LangGraph workflow with real-time SSE progress streaming",
)
async def execute_dataset_workflow_stream(
    dataset_id: uuid.UUID,
    payload: AnalysisQueryRequest,
    current_user: CurrentUser,
    db: DatabaseSession,
    x_idempotency_key: str | None = Header(default=None, alias="X-Idempotency-Key"),
    settings: Settings = Depends(get_settings),  # noqa: B008
    orchestration_service: OrchestrationService = Depends(get_orchestration_service),  # noqa: B008
    llm_provider: LLMProvider = Depends(get_llm_provider),  # noqa: B008
) -> StreamingResponse:
    """Stream real-time workflow progress stages via Server-Sent Events (SSE)."""
    dataset = await dataset_service.get_dataset(
        db=db,
        dataset_id=dataset_id,
        owner_id=current_user.id,
    )
    if not dataset:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Dataset with id '{dataset_id}' not found.",
        )

    if dataset.status != "ready":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Dataset is in '{dataset.status}' state and not ready for analytical queries.",
        )

    if orchestration_service.will_shortcut_deterministically(dataset, payload.question):
        decision = QuotaAdmissionDecision(
            action="deterministic_preflight",
            reservation_id=None,
            request_id=str(uuid.uuid4()),
            idempotency_key=validate_idempotency_key(x_idempotency_key or payload.idempotency_key),
            session_id=payload.session_id,
        )
    else:
        decision = await _admit_analytical_quota(
            db=db,
            user_id=current_user.id,
            dataset_id=dataset_id,
            payload=payload,
            endpoint_kind="analysis_stream",
            x_idempotency_key=x_idempotency_key,
            settings=settings,
        )

    if decision.action == "replay_session" and decision.session_id is not None:
        replayed = await _try_replay_workflow_run(
            db=db,
            user_id=current_user.id,
            dataset_id=dataset_id,
            session_id=decision.session_id,
            request_id=decision.request_id,
        )
        if replayed is None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "code": "ANALYSIS_DUPLICATE_REQUEST",
                    "message": "This request identity has already been processed.",
                    "request_id": decision.request_id,
                    "session_id": str(decision.session_id),
                },
            )

        async def replay_generator() -> AsyncGenerator[str, None]:
            accepted_evt = StreamProgressEvent(
                request_id=replayed.request_id,
                seq=1,
                event_type="accepted",
                stage="admission",
                stage_name="Replaying completed analytical result",
                status="running",
                elapsed_ms=0.0,
                session_id=str(replayed.session_id),
            )
            yield f"data: {accepted_evt.model_dump_json()}\n\n"
            result_evt = StreamProgressEvent(
                request_id=replayed.request_id,
                seq=2,
                event_type="result",
                status=replayed.status,
                elapsed_ms=0.0,
                result=replayed,
                session_id=str(replayed.session_id),
            )
            yield f"data: {result_evt.model_dump_json()}\n\n"
            completed_evt = StreamProgressEvent(
                request_id=replayed.request_id,
                seq=3,
                event_type="completed",
                status="completed",
                elapsed_ms=0.0,
                session_id=str(replayed.session_id),
            )
            yield f"data: {completed_evt.model_dump_json()}\n\n"

        return StreamingResponse(
            replay_generator(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache, no-transform",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    request_id = decision.request_id
    reservation_id = decision.reservation_id
    session_factory = make_session_factory_from_db(db)

    if decision.action != "deterministic_preflight":
        pre_cap_err = await _check_prestream_shared_capacity(
            db,
            llm_provider=llm_provider,
            settings=settings,
        )
        if pre_cap_err is not None:
            if reservation_id is not None:
                await quota_service.release_reservation_if_unspent(
                    session_factory,
                    user_id=current_user.id,
                    reservation_id=reservation_id,
                    reason="provider_budget_denied",
                    workflow_status="failed",
                )
            _raise_capacity_http_exception(pre_cap_err, user_quota_charged=False)
    start_time = time.monotonic()
    cancel_event = await cancellation_registry.register(
        request_id=request_id,
        user_id=current_user.id,
        dataset_id=dataset_id,
    )

    session = await history_service.get_or_create_session(
        db=db,
        user_id=current_user.id,
        dataset_id=dataset_id,
        session_id=payload.session_id,
        initial_question=payload.question,
    )

    conv_context = history_service.build_conversation_context(session)

    async def _charge_on_dispatch() -> None:
        if reservation_id is not None:
            await quota_service.charge_reservation_on_dispatch(
                session_factory,
                user_id=current_user.id,
                reservation_id=reservation_id,
            )

    async def event_generator() -> AsyncGenerator[str, None]:
        active_reservation_id = reservation_id
        seq = 1
        workflow_task: asyncio.Task[OrchestrationResult] | None = None
        terminal_wf_status = "failed"
        release_reason = "stream_aborted"
        try:
            # 1. Accepted event
            accepted_evt = StreamProgressEvent(
                request_id=request_id,
                seq=seq,
                event_type="accepted",
                stage="admission",
                stage_name="Acquiring analytical execution permit",
                status="queued",
                elapsed_ms=round((time.monotonic() - start_time) * 1000, 2),
            )
            seq += 1
            yield f"data: {accepted_evt.model_dump_json()}\n\n"

            # 2. Started event
            started_evt = StreamProgressEvent(
                request_id=request_id,
                seq=seq,
                event_type="stage_started",
                stage="supervisor",
                stage_name="Understanding your analytical question",
                status="running",
                elapsed_ms=round((time.monotonic() - start_time) * 1000, 2),
            )
            seq += 1
            yield f"data: {started_evt.model_dump_json()}\n\n"

            if cancel_event.is_set():
                terminal_wf_status = "cancelled"
                release_reason = "cancelled_before_dispatch"
                cancelled_evt = StreamProgressEvent(
                    request_id=request_id,
                    seq=seq,
                    event_type="cancelled",
                    status="cancelled",
                    elapsed_ms=round((time.monotonic() - start_time) * 1000, 2),
                )
                yield f"data: {cancelled_evt.model_dump_json()}\n\n"
                return

            # Execute workflow concurrently with periodic SSE keepalive comments to
            # prevent proxy / client timeouts
            failover_queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
            workflow_task = asyncio.create_task(
                orchestration_service.execute_workflow(
                    dataset=dataset,
                    question=payload.question,
                    user_id=current_user.id,
                    request_id=request_id,
                    conversation_context=conv_context,
                    on_failover_event=failover_queue.put_nowait,
                    on_before_dispatch=(
                        _charge_on_dispatch if active_reservation_id is not None else None
                    ),
                    user_quota_reservation_id=active_reservation_id,
                    budget_service=provider_budget_service,
                    budget_session_factory=session_factory,
                )
            )

            active_task = workflow_task
            assert active_task is not None

            while not active_task.done():
                while not failover_queue.empty():
                    fo_payload = failover_queue.get_nowait()
                    fo_evt = StreamProgressEvent(
                        request_id=request_id,
                        seq=seq,
                        event_type="provider_failover",
                        stage=str(fo_payload.get("stage", "routing")),
                        stage_name=str(
                            fo_payload.get("stage_name", "Switching to backup AI provider")
                        ),
                        status="running",
                        elapsed_ms=round((time.monotonic() - start_time) * 1000, 2),
                        payload=fo_payload,
                    )
                    seq += 1
                    yield f"data: {fo_evt.model_dump_json()}\n\n"

                if cancel_event.is_set():
                    terminal_wf_status = "cancelled"
                    release_reason = "cancelled_stream"
                    active_task.cancel()
                    cancelled_evt = StreamProgressEvent(
                        request_id=request_id,
                        seq=seq,
                        event_type="cancelled",
                        status="cancelled",
                        elapsed_ms=round((time.monotonic() - start_time) * 1000, 2),
                    )
                    yield f"data: {cancelled_evt.model_dump_json()}\n\n"
                    return

                done, _ = await asyncio.wait([active_task], timeout=2.0)
                if not done and failover_queue.empty():
                    # Send standard SSE keepalive comment to maintain active socket
                    yield ": keepalive\n\n"

            while not failover_queue.empty():
                fo_payload = failover_queue.get_nowait()
                fo_evt = StreamProgressEvent(
                    request_id=request_id,
                    seq=seq,
                    event_type="provider_failover",
                    stage=str(fo_payload.get("stage", "routing")),
                    stage_name=str(fo_payload.get("stage_name", "Switching to backup AI provider")),
                    status="running",
                    elapsed_ms=round((time.monotonic() - start_time) * 1000, 2),
                    payload=fo_payload,
                )
                seq += 1
                yield f"data: {fo_evt.model_dump_json()}\n\n"

            result = await active_task
            terminal_wf_status = (
                result.status.value if hasattr(result.status, "value") else str(result.status)
            )
            release_reason = "no_provider_dispatch"

            # Map executed trace events to progressive SSE stages
            for trace in result.trace_events:
                stage_evt = StreamProgressEvent(
                    request_id=request_id,
                    seq=seq,
                    event_type="stage_completed",
                    stage=trace.node,
                    stage_name=f"Completed {trace.node}: {trace.action}",
                    status="running",
                    elapsed_ms=round((time.monotonic() - start_time) * 1000, 2),
                    payload={"duration_ms": trace.duration_ms, "status": trace.status},
                    session_id=str(session.id),
                )
                seq += 1
                yield f"data: {stage_evt.model_dump_json()}\n\n"

            response_model = WorkflowAnalysisResponse.model_validate(result)
            response_model.session_id = session.id

            # Persist run into history
            try:
                await history_service.persist_run(
                    db=db,
                    session=session,
                    response=response_model,
                )
            except Exception as exc:
                logger.warning("Failed to persist run in stream: %s", exc)

            # Final result event
            result_evt = StreamProgressEvent(
                request_id=request_id,
                seq=seq,
                event_type="result",
                status=result.status,
                elapsed_ms=round((time.monotonic() - start_time) * 1000, 2),
                result=response_model,
                session_id=str(session.id),
            )
            seq += 1
            yield f"data: {result_evt.model_dump_json()}\n\n"

            # Terminal completed event
            completed_evt = StreamProgressEvent(
                request_id=request_id,
                seq=seq,
                event_type="completed",
                status="completed",
                elapsed_ms=round((time.monotonic() - start_time) * 1000, 2),
                session_id=str(session.id),
            )
            yield f"data: {completed_evt.model_dump_json()}\n\n"

        except AnalyticalOverloadError as oe:
            terminal_wf_status = "failed"
            release_reason = "admission_overloaded"
            err_evt = StreamProgressEvent(
                request_id=request_id,
                seq=seq,
                event_type="error",
                status="overloaded",
                elapsed_ms=round((time.monotonic() - start_time) * 1000, 2),
                payload={"detail": oe.message, "retry_after": oe.retry_after},
            )
            yield f"data: {err_evt.model_dump_json()}\n\n"
        except ProviderBudgetError as pbe:
            terminal_wf_status = "failed"
            release_reason = "provider_budget_denied"
            user_charged = False
            if active_reservation_id is not None:
                released = await quota_service.release_reservation_if_unspent(
                    session_factory,
                    user_id=current_user.id,
                    reservation_id=active_reservation_id,
                    reason=release_reason,
                    workflow_status=terminal_wf_status,
                )
                user_charged = not released
                active_reservation_id = None
            retry_at_val = getattr(pbe, "retry_at", None)
            err_evt = StreamProgressEvent(
                request_id=request_id,
                seq=seq,
                event_type="error",
                status="capacity_limited",
                elapsed_ms=round((time.monotonic() - start_time) * 1000, 2),
                payload={
                    "code": "AI_CAPACITY_UNAVAILABLE",
                    "detail": (
                        "AI analysis capacity is temporarily unavailable. Please try again later."
                    ),
                    "retry_at": retry_at_val.isoformat() if retry_at_val else None,
                    "user_quota_charged": user_charged,
                },
            )
            yield f"data: {err_evt.model_dump_json()}\n\n"
        except QuotaServiceError as qse:
            terminal_wf_status = "failed"
            release_reason = "quota_dispatch_blocked"
            err_evt = StreamProgressEvent(
                request_id=request_id,
                seq=seq,
                event_type="error",
                status="failed",
                elapsed_ms=round((time.monotonic() - start_time) * 1000, 2),
                payload={"code": qse.code, "detail": qse.message},
            )
            yield f"data: {err_evt.model_dump_json()}\n\n"
        except Exception as e:
            terminal_wf_status = "failed"
            release_reason = "stream_error"
            err_evt = StreamProgressEvent(
                request_id=request_id,
                seq=seq,
                event_type="error",
                status="failed",
                elapsed_ms=round((time.monotonic() - start_time) * 1000, 2),
                payload={"detail": str(e)},
            )
            yield f"data: {err_evt.model_dump_json()}\n\n"
        finally:
            if workflow_task is not None and not workflow_task.done():
                workflow_task.cancel()
                try:
                    await workflow_task
                except (asyncio.CancelledError, Exception) as cleanup_exc:
                    logger.debug("Cleaned up cancelled workflow task: %s", cleanup_exc)
            if active_reservation_id is not None:
                released = await quota_service.release_reservation_if_unspent(
                    session_factory,
                    user_id=current_user.id,
                    reservation_id=active_reservation_id,
                    reason=release_reason,
                    workflow_status=terminal_wf_status,
                )
                if not released:
                    await quota_service.mark_workflow_finished(
                        session_factory,
                        user_id=current_user.id,
                        reservation_id=active_reservation_id,
                        workflow_status=terminal_wf_status,
                        session_id=session.id,
                    )
            await cancellation_registry.unregister(request_id)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.post(
    "/{dataset_id}/analysis/{request_id}/cancel",
    response_model=CancellationResponse,
    summary="Cooperatively cancel an active analytical request",
)
async def cancel_dataset_workflow_analysis(
    dataset_id: uuid.UUID,
    request_id: str,
    current_user: CurrentUser,
    db: DatabaseSession,
) -> CancellationResponse:
    """Signal cooperative cancellation to an active analytical request owned by the user."""
    dataset = await dataset_service.get_dataset(
        db=db,
        dataset_id=dataset_id,
        owner_id=current_user.id,
    )
    if not dataset:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Dataset with id '{dataset_id}' not found.",
        )

    cancelled = await cancellation_registry.cancel(
        request_id=request_id,
        user_id=current_user.id,
    )
    if not cancelled:
        return CancellationResponse(
            request_id=request_id,
            status="not_found_or_finished",
            message="Request is no longer active or was already completed.",
        )

    return CancellationResponse(
        request_id=request_id,
        status="cancelled",
        message="Cancellation signal transmitted successfully.",
    )
