"""Comprehensive end-to-end analytical query service for AnalytIQ."""

import logging
import time
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

from app.analysis.admission import (
    get_shared_admission_controller,
)
from app.analysis.context_builder import build_dataset_context
from app.analysis.contracts import (
    AnalyticalQueryResult,
    AnalyticalResultColumn,
    PlanStatus,
    SQLValidationCategory,
)
from app.analysis.evidence import build_execution_evidence
from app.analysis.planner import AnalyticalPlanner
from app.analysis.prompts import PROMPT_VERSION
from app.analysis.query_executor import (
    QueryExecutionError,
    QueryResourceLimitError,
    QueryTimeoutError,
    RestrictedQueryExecutor,
)
from app.analysis.sql_validator import SQLSecurityValidator
from app.core.config import Settings, get_settings
from app.llm.budgets import ProviderBudgetError
from app.llm.contracts import LLMProvider
from app.llm.exceptions import LLMError
from app.llm.routing import (
    DispatchGuardLLMProvider,
    FailoverLLMRouter,
    RoutingContext,
    routing_context_scope,
)
from app.models.dataset import Dataset
from app.services.storage import StorageService, storage_service

logger = logging.getLogger(__name__)


class AnalysisService:
    """Coordinates context building, planning, validation, execution, and evidence."""

    def __init__(
        self,
        llm_provider: LLMProvider,
        settings: Settings | None = None,
        storage_svc: StorageService | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        self.storage = storage_svc or storage_service
        self.llm_provider: LLMProvider = (
            llm_provider
            if isinstance(llm_provider, (FailoverLLMRouter, DispatchGuardLLMProvider))
            else DispatchGuardLLMProvider(llm_provider, provider_name=self.settings.llm_provider)
        )

        self.planner = AnalyticalPlanner(
            provider=self.llm_provider,
            model=self.settings.llm_model,
            temperature=self.settings.llm_temperature,
            max_tokens=self.settings.llm_max_output_tokens,
            timeout_seconds=self.settings.llm_request_timeout_seconds,
        )

        self.validator = SQLSecurityValidator(
            max_result_rows=self.settings.analysis_max_result_rows,
        )

        self.executor = RestrictedQueryExecutor(
            memory_limit=self.settings.analysis_duckdb_memory_limit,
            threads=self.settings.analysis_duckdb_threads,
            query_timeout_seconds=self.settings.analysis_query_timeout_seconds,
            max_result_rows=self.settings.analysis_max_result_rows,
            max_result_bytes=self.settings.analysis_max_result_bytes,
        )

        # Shared in-process admission controller
        self.admission = get_shared_admission_controller(
            max_concurrent=self.settings.analysis_max_concurrent_requests,
            max_pending=self.settings.analysis_max_pending_requests,
        )

    async def run_analysis(
        self,
        dataset: Dataset,
        question: str,
        *,
        request_id: str | None = None,
        on_before_dispatch: Callable[[], Awaitable[None]] | None = None,
        user_id: uuid.UUID | None = None,
        user_quota_reservation_id: uuid.UUID | None = None,
        budget_service: Any | None = None,
        budget_session_factory: Any | None = None,
    ) -> AnalyticalQueryResult:
        """Execute complete analytical query workflow."""
        start_time = time.perf_counter()
        req_id = request_id or str(uuid.uuid4())
        trimmed_question = question.strip()

        # Enforce bounded admission and queue limits
        async with self.admission.acquire_ticket(
            timeout_seconds=self.settings.llm_request_timeout_seconds
        ) as remaining_timeout:
            routing_ctx = RoutingContext(
                request_id=req_id,
                workflow_id=req_id,
                remaining_deadline_fn=lambda: max(
                    0.0, remaining_timeout - (time.perf_counter() - start_time)
                ),
                on_before_dispatch=on_before_dispatch,
                user_id=user_id,
                user_quota_reservation_id=user_quota_reservation_id,
                budget_service=budget_service,
                budget_session_factory=budget_session_factory,
                budget_settings=self.settings,
            )
            with routing_context_scope(routing_ctx):
                return await self._run_analysis_internal(
                    dataset=dataset,
                    question=trimmed_question,
                    request_id=req_id,
                    start_time=start_time,
                    routing_ctx=routing_ctx,
                )

    async def _run_analysis_internal(
        self,
        *,
        dataset: Dataset,
        question: str,
        request_id: str,
        start_time: float,
        routing_ctx: RoutingContext,
    ) -> AnalyticalQueryResult:
        """Internal direct-query workflow execution within admission ticket and routing scope."""
        trimmed_question = question
        # 1. Dataset Lifecycle & Readiness Check
        if dataset.status != "ready":
            return AnalyticalQueryResult(
                request_id=request_id,
                dataset_id=dataset.id,
                status="failed",
                question=trimmed_question,
                intent="Dataset not ready",
                error_message=(
                    f"Dataset is currently in '{dataset.status}' status (must be 'ready')."
                ),
            )

        # 2. Build Bounded Context
        try:
            context = build_dataset_context(dataset)
        except Exception as e:
            return AnalyticalQueryResult(
                request_id=request_id,
                dataset_id=dataset.id,
                status="failed",
                question=trimmed_question,
                intent="Context construction",
                error_message=f"Failed to build schema context: {e}",
            )

        # 3. Initial Analytical Planning
        routing_ctx.stage = "planning"
        correction_attempts = 0
        plan_meta: dict[str, Any] = {}
        try:
            plan, plan_meta = await self.planner.plan(trimmed_question, context)
        except ProviderBudgetError:
            raise
        except LLMError as le:
            return AnalyticalQueryResult(
                request_id=request_id,
                dataset_id=dataset.id,
                status="provider_unavailable"
                if "unavailable" in le.__class__.__name__.lower()
                else "generation_failed",
                question=trimmed_question,
                intent="Analytical planning",
                error_message=le.message,
            )

        # 4. Handle Non-Executable Plans (Clarification / Unsupported)
        if plan.status == PlanStatus.NEEDS_CLARIFICATION:
            return AnalyticalQueryResult(
                request_id=request_id,
                dataset_id=dataset.id,
                status="needs_clarification",
                question=trimmed_question,
                intent=plan.intent,
                clarification_question=plan.clarification_question
                or "Please clarify your question.",
            )

        if plan.status == PlanStatus.UNSUPPORTED:
            return AnalyticalQueryResult(
                request_id=request_id,
                dataset_id=dataset.id,
                status="unsupported",
                question=trimmed_question,
                intent=plan.intent,
                unsupported_reason=plan.unsupported_reason or "This operation is not supported.",
            )

        proposed_sql = plan.sql or ""

        # 5. Deterministic SQL Validation & Security Policy
        val_result = self.validator.validate(proposed_sql, context)

        # 6. Bounded Correction Loop (at most analysis_max_correction_attempts)
        if (
            not val_result.is_valid
            and val_result.category
            in (
                SQLValidationCategory.SYNTAX_ERROR,
                SQLValidationCategory.UNKNOWN_COLUMN,
            )
            and self.settings.analysis_max_correction_attempts > 0
        ):
            correction_attempts += 1
            routing_ctx.stage = "correction"
            try:
                corrected_plan, plan_meta = await self.planner.correct_plan(
                    trimmed_question,
                    context,
                    failed_sql=proposed_sql,
                    error_feedback=val_result.error_message
                    or "Invalid syntax or column reference.",
                )
                if corrected_plan.status == PlanStatus.READY and corrected_plan.sql:
                    proposed_sql = corrected_plan.sql
                    val_result = self.validator.validate(proposed_sql, context)
            except Exception as ce:
                logger.warning("Correction attempt failed: %s", ce)

        # If still invalid, reject safely
        if not val_result.is_valid:
            return AnalyticalQueryResult(
                request_id=request_id,
                dataset_id=dataset.id,
                status="query_rejected",
                question=trimmed_question,
                intent=plan.intent,
                error_message=(
                    f"Query rejected ({val_result.category.value}): {val_result.error_message}"
                ),
            )

        approved_sql = val_result.normalized_sql or proposed_sql

        # 7. Resolve Parquet Path
        try:
            parquet_path = self.storage.get_parquet_file_path(dataset.id)
        except Exception as se:
            return AnalyticalQueryResult(
                request_id=request_id,
                dataset_id=dataset.id,
                status="failed",
                question=trimmed_question,
                intent=plan.intent,
                error_message=f"Could not locate dataset parquet file: {se}",
            )

        # 8. Execute in Restricted DuckDB
        try:
            (
                col_names,
                col_types,
                rows,
                query_duration_ms,
                is_truncated,
            ) = await self.executor.execute_query(
                parquet_path=parquet_path,
                approved_sql=approved_sql,
            )
        except QueryTimeoutError as qte:
            return AnalyticalQueryResult(
                request_id=request_id,
                dataset_id=dataset.id,
                status="execution_timed_out",
                question=trimmed_question,
                intent=plan.intent,
                executed_sql=approved_sql,
                error_message=str(qte),
            )
        except (QueryResourceLimitError, QueryExecutionError) as qee:
            return AnalyticalQueryResult(
                request_id=request_id,
                dataset_id=dataset.id,
                status="execution_failed",
                question=trimmed_question,
                intent=plan.intent,
                executed_sql=approved_sql,
                error_message=str(qee),
            )

        total_duration_ms = (time.perf_counter() - start_time) * 1000.0

        # 9. Build Verifiable Execution Evidence
        token_usage = {
            "input_tokens": plan_meta.get("input_tokens"),
            "output_tokens": plan_meta.get("output_tokens"),
        }
        provenance = (
            routing_ctx.build_provenance(
                configured_primary_provider=self.settings.llm_provider,
                configured_primary_model=self.settings.llm_model,
                interpretation_deterministic=True,
            )
            if routing_ctx.attempts or routing_ctx.circuit_bypasses > 0
            else None
        )

        evidence = build_execution_evidence(
            dataset_id=dataset.id,
            schema_json=dataset.schema_json,
            executed_sql=approved_sql,
            columns=col_names,
            rows=rows,
            query_duration_ms=query_duration_ms,
            total_duration_ms=total_duration_ms,
            provider=plan_meta.get("provider", "unknown"),
            model=plan_meta.get("model", self.settings.llm_model),
            prompt_version=PROMPT_VERSION,
            dataset_row_count=dataset.row_count,
            truncated=is_truncated,
            correction_attempts=correction_attempts,
            token_usage=token_usage,
        )
        if provenance is not None:
            evidence.provenance = provenance

        result_columns = [
            AnalyticalResultColumn(name=name, type=col_type)
            for name, col_type in zip(col_names, col_types, strict=False)
        ]

        return AnalyticalQueryResult(
            request_id=request_id,
            dataset_id=dataset.id,
            status="completed",
            question=trimmed_question,
            intent=plan.intent,
            executed_sql=approved_sql,
            columns=result_columns,
            rows=rows,
            returned_row_count=len(rows),
            dataset_row_count=dataset.row_count,
            total_row_count=dataset.row_count,
            truncated=is_truncated,
            evidence=evidence,
        )
