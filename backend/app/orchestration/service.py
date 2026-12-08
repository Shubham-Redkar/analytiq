"""High-level Orchestration Service coordinating LangGraph execution."""

import asyncio
import logging
import time
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

from app.analysis.admission import (
    get_shared_admission_controller,
)
from app.analysis.context_builder import build_dataset_context
from app.analysis.planner import AnalyticalPlanner
from app.analysis.query_executor import RestrictedQueryExecutor
from app.analysis.sql_validator import SQLSecurityValidator
from app.core.config import Settings, get_settings
from app.llm.budgets import ProviderBudgetError
from app.llm.contracts import LLMProvider
from app.llm.routing import (
    DispatchGuardLLMProvider,
    FailoverLLMRouter,
    RoutingContext,
    routing_context_scope,
)
from app.models.dataset import Dataset
from app.orchestration.agents.clarification import ClarificationAgent
from app.orchestration.agents.interpreter import ResultInterpreterAgent
from app.orchestration.agents.supervisor import SupervisorAgent
from app.orchestration.budgets import WorkflowBudgetTracker
from app.orchestration.contracts import (
    IntentCategory,
    OrchestrationResult,
    OrchestrationStatus,
)
from app.orchestration.graph import build_analytical_workflow_graph
from app.orchestration.grounding import ground_question_in_schema
from app.orchestration.state import WorkflowState
from app.orchestration.tracing import WorkflowTracer
from app.services.quota_service import QuotaServiceError
from app.services.storage import StorageService, storage_service
from app.verification.service import EvidenceVerificationService

logger = logging.getLogger(__name__)


class OrchestrationService:
    """Manages the lifecycle and execution of LangGraph multi-agent analytical workflows."""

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

        # Sub-agents and deterministic tools
        self.supervisor = SupervisorAgent(
            provider=self.llm_provider,
            model=self.settings.llm_model,
            temperature=self.settings.llm_temperature,
            timeout_seconds=self.settings.llm_request_timeout_seconds,
        )
        self.clarification_agent = ClarificationAgent()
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
        self.interpreter = ResultInterpreterAgent(
            provider=self.llm_provider,
            model=self.settings.llm_model,
            temperature=self.settings.llm_temperature,
            timeout_seconds=self.settings.llm_request_timeout_seconds,
        )
        self.verifier = EvidenceVerificationService()

        # Shared in-process admission controller
        self.admission = get_shared_admission_controller(
            max_concurrent=self.settings.analysis_max_concurrent_requests,
            max_pending=self.settings.analysis_max_pending_requests,
        )

    def will_shortcut_deterministically(self, dataset: Dataset, question: str) -> bool:
        """Return True if deterministic preflight resolves the request with zero LLM calls."""
        intent, _reason = self.supervisor.check_deterministic_safety(question)
        if intent != IntentCategory.ANALYTICAL_QUERY:
            return True
        context = build_dataset_context(dataset=dataset)
        grounding = ground_question_in_schema(question, context)
        return bool(grounding.get("ambiguity_detected"))

    async def execute_workflow(
        self,
        dataset: Dataset,
        question: str,
        user_id: uuid.UUID,
        request_id: str | None = None,
        conversation_context: str | None = None,
        on_failover_event: Callable[[dict[str, Any]], Any] | None = None,
        on_before_dispatch: Callable[[], Awaitable[None]] | None = None,
        user_quota_reservation_id: uuid.UUID | None = None,
        budget_service: Any | None = None,
        budget_session_factory: Any | None = None,
    ) -> OrchestrationResult:
        """Run the end-to-end multi-agent LangGraph workflow."""
        async with self.admission.acquire_ticket(
            timeout_seconds=self.settings.llm_request_timeout_seconds
        ) as remaining_timeout:
            return await self._execute_workflow_internal(
                dataset=dataset,
                question=question,
                user_id=user_id,
                request_id=request_id,
                remaining_timeout=remaining_timeout,
                conversation_context=conversation_context,
                on_failover_event=on_failover_event,
                on_before_dispatch=on_before_dispatch,
                user_quota_reservation_id=user_quota_reservation_id,
                budget_service=budget_service,
                budget_session_factory=budget_session_factory,
            )

    async def _execute_workflow_internal(
        self,
        dataset: Dataset,
        question: str,
        user_id: uuid.UUID,
        request_id: str | None = None,
        remaining_timeout: float | None = None,
        conversation_context: str | None = None,
        on_failover_event: Callable[[dict[str, Any]], Any] | None = None,
        on_before_dispatch: Callable[[], Awaitable[None]] | None = None,
        user_quota_reservation_id: uuid.UUID | None = None,
        budget_service: Any | None = None,
        budget_session_factory: Any | None = None,
    ) -> OrchestrationResult:
        """Internal workflow execution within admission ticket."""
        req_id = request_id or str(uuid.uuid4())
        start_time = time.monotonic()
        total_deadline = remaining_timeout or self.settings.llm_request_timeout_seconds

        # 1. Initialize budget tracker and event tracer
        budget = WorkflowBudgetTracker(
            settings=self.settings,
            max_total_timeout_seconds=total_deadline,
            max_llm_calls=self.settings.analysis_max_llm_calls_per_workflow,
            max_corrections=self.settings.analysis_max_correction_attempts,
            max_steps=self.settings.analysis_max_graph_transitions,
        )
        tracer = WorkflowTracer(max_events=50)

        # 2. Resolve dataset parquet path and build context
        try:
            parquet_path = self.storage.get_parquet_file_path(dataset.id)
        except Exception:
            parquet_path = self.storage.get_parquet_dir(dataset.id) / "data.parquet"

        context = build_dataset_context(dataset=dataset)

        # 3. Compile LangGraph workflow
        compiled_graph = build_analytical_workflow_graph(
            llm_provider=self.llm_provider,
            settings=self.settings,
            supervisor=self.supervisor,
            clarification_agent=self.clarification_agent,
            planner=self.planner,
            validator=self.validator,
            executor=self.executor,
            interpreter=self.interpreter,
            verifier=self.verifier,
            tracer=tracer,
            budget=budget,
        )

        initial_state: WorkflowState = {
            "request_id": req_id,
            "dataset_id": str(dataset.id),
            "user_id": str(user_id),
            "question": question,
            "dataset_context": context,
            "dataset_parquet_path": str(parquet_path),
            "conversation_context": conversation_context,
            "status": OrchestrationStatus.COMPLETED,
            "intent": IntentCategory.ANALYTICAL_QUERY,
            "step_count": 0,
            "llm_call_count": 0,
            "correction_count": 0,
            "total_start_monotonic": start_time,
            "deadline_monotonic": start_time + budget.max_timeout_seconds,
            "timed_out": False,
            "error_message": None,
            "unsupported_reason": None,
            "query_columns": [],
            "query_rows": [],
            "returned_row_count": 0,
            "dataset_row_count": context.row_count,
            "total_row_count": None,
            "truncated": False,
            "trace_events": [],
        }

        routing_ctx = RoutingContext(
            request_id=req_id,
            workflow_id=req_id,
            remaining_deadline_fn=lambda: budget.remaining_seconds,
            on_failover_event=on_failover_event,
            on_before_dispatch=on_before_dispatch,
            user_id=user_id,
            user_quota_reservation_id=user_quota_reservation_id,
            budget_service=budget_service,
            budget_session_factory=budget_session_factory,
            budget_settings=self.settings,
        )

        # 4. Execute graph asynchronously with deadline guard
        try:
            with routing_context_scope(routing_ctx):
                final_state = await asyncio.wait_for(
                    compiled_graph.ainvoke(initial_state),
                    timeout=budget.remaining_seconds,
                )
        except TimeoutError:
            tracer.record(
                node="workflow",
                action="workflow_timeout",
                duration_ms=(time.monotonic() - start_time) * 1000,
                status="timeout",
            )
            return OrchestrationResult(
                request_id=req_id,
                dataset_id=dataset.id,
                status=OrchestrationStatus.TIMEOUT,
                question=question,
                intent="Analytical query timed out.",
                error_message="Workflow execution exceeded configured deadline.",
                trace_events=tracer.get_events(),
                total_duration_ms=round((time.monotonic() - start_time) * 1000, 2),
            )
        except (QuotaServiceError, ProviderBudgetError):
            raise
        except Exception as e:
            logger.exception("Unexpected LangGraph execution error: %s", e)
            return OrchestrationResult(
                request_id=req_id,
                dataset_id=dataset.id,
                status=OrchestrationStatus.FAILED,
                question=question,
                intent="Analytical query failed.",
                error_message=(
                    "Unable to complete this analysis due to an unexpected processing error. "
                    "Please try again."
                ),
                trace_events=tracer.get_events(),
                total_duration_ms=round((time.monotonic() - start_time) * 1000, 2),
            )

        total_duration_ms = round((time.monotonic() - start_time) * 1000, 2)
        final_status = final_state.get("status", OrchestrationStatus.COMPLETED)
        plan = final_state.get("plan")
        intent_desc = (
            plan.intent
            if plan
            else (final_state.get("unsupported_reason") or "Analytical query processing")
        )

        interp = final_state.get("interpretation")
        provenance = routing_ctx.build_provenance(
            configured_primary_provider=self.settings.llm_provider,
            configured_primary_model=self.settings.llm_model,
            interpretation_deterministic=bool(interp and interp.is_fallback),
        )
        evidence = final_state.get("evidence")
        if evidence is not None:
            evidence.provenance = provenance
            if provenance.planning_provider:
                evidence.provider = provenance.planning_provider
            if provenance.planning_model:
                evidence.model = provenance.planning_model

        return OrchestrationResult(
            request_id=req_id,
            dataset_id=dataset.id,
            status=final_status,
            question=question,
            intent=intent_desc,
            clarification=final_state.get("clarification"),
            interpretation=interp,
            executed_sql=final_state.get("validated_sql"),
            columns=final_state.get("query_columns", []),
            rows=final_state.get("query_rows", []),
            returned_row_count=final_state.get("returned_row_count", 0),
            dataset_row_count=final_state.get("dataset_row_count"),
            total_row_count=final_state.get("total_row_count"),
            truncated=final_state.get("truncated", False),
            unsupported_reason=final_state.get("unsupported_reason"),
            error_message=final_state.get("error_message"),
            evidence=evidence,
            verification=final_state.get("verification"),
            trace_events=final_state.get("trace_events", tracer.get_events()),
            total_llm_calls=budget.llm_call_count,
            correction_attempts=budget.correction_count,
            total_duration_ms=total_duration_ms,
            provenance=provenance,
        )
