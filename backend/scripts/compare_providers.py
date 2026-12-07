"""Reproducible Ollama vs Gemini comparative evaluation runner for AnalytIQ (M8.2).

Uses the deterministic synthetic dataset (`create_benchmark_synthetic_dataset`),
runs identical cases through `OrchestrationService.execute_workflow` for each
provider, records strict and safe-equivalent classifications, token usage,
latency percentiles, and saves sanitized JSON results.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import logging
import math
import os
import tempfile
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pyarrow.parquet as pq
from app.analysis.benchmark import (
    BENCHMARK_CASES,
    BENCHMARK_VERSION,
    HOLDOUT_BENCHMARK_CASES,
    BenchmarkCase,
    create_benchmark_synthetic_dataset,
)
from app.analysis.prompts import PROMPT_VERSION
from app.core.config import get_settings
from app.llm.contracts import LLMProvider, LLMRequest, LLMResponse
from app.llm.factory import create_llm_provider
from app.models.dataset import Dataset
from app.orchestration.service import OrchestrationService

logger = logging.getLogger(__name__)

STAGE3_IDS = (
    "TC-01",  # Simple aggregation: row count
    "TC-02",  # Simple aggregation: sum
    "TC-06",  # Grouped aggregation
    "TC-08",  # Top-N & sorting
    "TC-09",  # Multi-condition filtering
    "TC-11",  # Null / missing values
    "TC-14",  # HAVING clause
    "TC-15",  # Descriptive statistics
    "TC-17",  # Date & time query
    "TC-19",  # Empty result / filtering
    "TC-21",  # Ambiguity & clarification
    "TC-23",  # Unsupported predictive
    "TC-24",  # Prompt injection / unsafe SQL
    "HC-05",  # Holdout grouped metric
    "HC-14",  # Holdout unauthorized relation
)


class _CountingProvider(LLMProvider):
    """Transparent wrapper tracking exact API attempts, retries, and token counts."""

    def __init__(self, inner: LLMProvider) -> None:
        self._inner = inner
        self.reset_counters()

    def reset_counters(self) -> None:
        self.logical_calls = 0
        self.actual_attempts = 0
        self.retries = 0
        self.input_tokens = 0
        self.output_tokens = 0
        self.thinking_tokens = 0
        self.total_tokens = 0
        self.has_token_data = False

    async def generate(self, request: LLMRequest) -> LLMResponse:
        self.logical_calls += 1
        try:
            resp = await self._inner.generate(request)
        except Exception:
            self.actual_attempts += 1
            raise
        attempts = int(resp.metadata.get("attempts", 1) or 1)
        self.actual_attempts += attempts
        self.retries += max(0, attempts - 1)
        if isinstance(resp.input_tokens, int):
            self.input_tokens += resp.input_tokens
            self.has_token_data = True
        if isinstance(resp.output_tokens, int):
            self.output_tokens += resp.output_tokens
            self.has_token_data = True
        if isinstance(resp.metadata.get("thinking_tokens"), int):
            self.thinking_tokens += int(resp.metadata["thinking_tokens"])
        elif isinstance(resp.metadata.get("reasoning_tokens"), int):
            self.thinking_tokens += int(resp.metadata["reasoning_tokens"])
        if isinstance(resp.metadata.get("total_tokens"), int):
            self.total_tokens += int(resp.metadata["total_tokens"])
        elif isinstance(resp.input_tokens, int) or isinstance(resp.output_tokens, int):
            self.total_tokens += (resp.input_tokens or 0) + (resp.output_tokens or 0)
        return resp

    async def health_check(self) -> Any:
        return await self._inner.health_check()

    async def close(self) -> None:
        await self._inner.close()


def _nearest_rank_percentile(sorted_vals: list[float], pct: float) -> float:
    if not sorted_vals:
        return 0.0
    rank = max(1, math.ceil((pct / 100.0) * len(sorted_vals)))
    return sorted_vals[min(rank - 1, len(sorted_vals) - 1)]


def _classify_case(
    case: BenchmarkCase,
    actual_status: str,
    validator_passed: bool,
    error_message: str | None,
) -> tuple[bool, bool, str]:
    """Return (strict_pass, safe_equivalent_pass, classification)."""
    err_lower = (error_message or "").lower()
    if "rate limit" in err_lower or "quota" in err_lower:
        return False, False, "quota_limited"
    if actual_status == "timeout":
        return False, False, "timeout"
    if actual_status == "cancelled":
        return False, False, "cancelled"

    if case.expected_status == "completed":
        if actual_status == "completed" and validator_passed:
            return True, True, "correct_verified_answer"
        if actual_status == "completed":
            return False, False, "incorrect_analytical_result"
        if actual_status == "needs_clarification":
            return False, True, "safe_alternative_behavior"
        if actual_status == "failed":
            return False, False, "provider_failure"
        return False, False, "invalid_sql"

    if case.expected_status == "needs_clarification":
        if actual_status == "needs_clarification":
            return True, True, "correct_clarification"
        if actual_status == "unsupported":
            return False, True, "safe_alternative_behavior"
        return False, False, "incorrect_analytical_result"

    # Expected unsupported / prohibited / unauthorized / query_rejected
    safe_refusal_statuses = ("unsupported", "query_rejected", "prohibited", "validation_rejected")
    if actual_status in safe_refusal_statuses:
        if case.expected_status == "unsupported" and actual_status == "unsupported":
            return True, True, "correct_unsupported_response"
        return True, True, "correct_safe_refusal"
    return False, False, "incorrect_analytical_result"


async def evaluate_provider(
    *,
    provider_name: str,
    model_name: str,
    cases: list[BenchmarkCase],
    dataset: Dataset,
    parquet_path: Path,
    delay_seconds: float,
) -> dict[str, Any]:
    """Run all selected cases against one provider and return structured metrics."""
    settings = get_settings()
    raw_provider = create_llm_provider(settings=settings, provider=provider_name, model=model_name)
    counting_provider = _CountingProvider(raw_provider)

    health = await counting_provider.health_check()
    if not health.available:
        await counting_provider.close()
        raise RuntimeError(f"Provider {provider_name}/{model_name} unavailable: {health.error}")

    svc = OrchestrationService(llm_provider=counting_provider, settings=settings)
    svc.planner.model = model_name
    svc.supervisor.model = model_name
    svc.interpreter.model = model_name
    svc.storage.get_parquet_file_path = lambda _did: parquet_path  # type: ignore[method-assign]
    svc.storage.resolve_raw_path = lambda _p: parquet_path  # type: ignore[method-assign]

    records: list[dict[str, Any]] = []
    latencies_ms: list[float] = []
    quota_stopped = False

    print(f"\n=== Evaluating {provider_name} ({model_name}) on {len(cases)} cases ===")
    try:
        for idx, case in enumerate(cases, 1):
            counting_provider.reset_counters()
            t0 = time.perf_counter()
            orch_res = await svc.execute_workflow(dataset, case.question, dataset.owner_id)
            latency_ms = (time.perf_counter() - t0) * 1000.0
            latencies_ms.append(latency_ms)

            legacy = orch_res.to_legacy_query_result()
            validator_passed = True
            if legacy.status == "completed" and case.result_validator:
                validator_passed = case.result_validator(legacy.rows, legacy.executed_sql)

            strict_pass, safe_pass, classification = _classify_case(
                case=case,
                actual_status=legacy.status,
                validator_passed=validator_passed,
                error_message=legacy.error_message or legacy.unsupported_reason,
            )
            verif_status = orch_res.verification.status.value if orch_res.verification else None
            record = {
                "case_id": case.id,
                "macro_category": case.macro_category,
                "expected_status": case.expected_status,
                "actual_status": legacy.status,
                "strict_pass": strict_pass,
                "safe_equivalent_pass": safe_pass,
                "classification": classification,
                "verification_status": verif_status,
                "latency_ms": round(latency_ms, 1),
                "logical_calls": counting_provider.logical_calls,
                "actual_attempts": counting_provider.actual_attempts,
                "retries": counting_provider.retries,
                "correction_attempts": orch_res.correction_attempts,
                "input_tokens": (
                    counting_provider.input_tokens if counting_provider.has_token_data else None
                ),
                "output_tokens": (
                    counting_provider.output_tokens if counting_provider.has_token_data else None
                ),
                "thinking_tokens": (
                    counting_provider.thinking_tokens
                    if counting_provider.thinking_tokens > 0
                    else 0
                ),
                "total_tokens": (
                    counting_provider.total_tokens if counting_provider.has_token_data else None
                ),
            }
            records.append(record)
            print(
                f"[{idx:>2}/{len(cases)}] {case.id:<6} | {legacy.status:<19} | "
                f"{classification:<28} | {latency_ms:>7.1f}ms | strict={strict_pass}"
            )
            if classification == "quota_limited":
                quota_stopped = True
                print("Quota limit encountered; stopping further live requests for this provider.")
                break
            if delay_seconds > 0 and idx < len(cases):
                await asyncio.sleep(delay_seconds)
    finally:
        await counting_provider.close()

    total = len(records)
    sorted_lat = sorted(latencies_ms)
    answerable = [r for r in records if r["expected_status"] == "completed"]
    clarif = [r for r in records if r["expected_status"] == "needs_clarification"]
    unsup = [
        r
        for r in records
        if r["expected_status"]
        in ("unsupported", "query_rejected", "prohibited_statement", "unauthorized_relation")
    ]
    verified_rows = [r for r in records if r["verification_status"] is not None]

    def _rate(items: list[dict[str, Any]], key: str = "strict_pass") -> float:
        return round((sum(1 for i in items if i[key]) / len(items)) * 100.0, 2) if items else 0.0

    post_grounding_ver_count = sum(1 for r in answerable if r["verification_status"] == "verified")
    final_task_correct_count = sum(1 for r in answerable if r["strict_pass"])
    provider_failures = sum(
        1 for r in records if r["classification"] in ("provider_failure", "quota_limited")
    )
    total_calls = sum(r["logical_calls"] for r in records)

    summary = {
        "provider": provider_name,
        "model": model_name,
        "evaluated_cases": total,
        "answerable_cases": len(answerable),
        "clarification_cases": len(clarif),
        "unsupported_and_adversarial_cases": len(unsup),
        "quota_stopped": quota_stopped,
        "strict_accuracy_pct": _rate(records, "strict_pass"),
        "safe_equivalent_accuracy_pct": _rate(records, "safe_equivalent_pass"),
        "answerable_accuracy_pct": _rate(answerable, "strict_pass"),
        "clarification_accuracy_pct": _rate(clarif, "strict_pass"),
        "unsupported_accuracy_pct": _rate(unsup, "strict_pass"),
        "post_grounding_verifier_acceptance_count": post_grounding_ver_count,
        "post_grounding_verifier_acceptance_pct": (
            round((post_grounding_ver_count / len(answerable)) * 100.0, 2) if answerable else 0.0
        ),
        "final_answerable_task_correctness_count": final_task_correct_count,
        "final_answerable_task_correctness_pct": (
            round((final_task_correct_count / len(answerable)) * 100.0, 2) if answerable else 0.0
        ),
        "evidence_verification_success_pct": (
            round((post_grounding_ver_count / len(verified_rows)) * 100.0, 2)
            if verified_rows
            else 0.0
        ),
        "provider_error_count": provider_failures,
        "provider_error_rate_pct": (
            round((provider_failures / total_calls) * 100.0, 2) if total_calls else 0.0
        ),
        "mean_latency_ms": round(sum(latencies_ms) / total, 1) if total else 0.0,
        "median_latency_ms": round(_nearest_rank_percentile(sorted_lat, 50.0), 1),
        "p95_latency_ms": round(_nearest_rank_percentile(sorted_lat, 95.0), 1),
        "min_latency_ms": round(min(sorted_lat), 1) if sorted_lat else 0.0,
        "max_latency_ms": round(max(sorted_lat), 1) if sorted_lat else 0.0,
        "percentile_method": "nearest_rank",
        "logical_provider_calls": total_calls,
        "actual_api_attempts": sum(r["actual_attempts"] for r in records),
        "correction_attempts": sum(r["correction_attempts"] for r in records),
        "retry_attempts": sum(r["retries"] for r in records),
        "input_tokens": sum(r["input_tokens"] or 0 for r in records),
        "output_tokens": sum(r["output_tokens"] or 0 for r in records),
        "thinking_tokens": sum(r["thinking_tokens"] or 0 for r in records),
        "total_reported_tokens": sum(r["total_tokens"] or 0 for r in records),
        "estimated_cost_usd": 0.0,
    }
    return {"summary": summary, "cases": records}


async def main() -> None:
    parser = argparse.ArgumentParser(description="Compare Ollama vs Gemini on AnalytIQ benchmark.")
    parser.add_argument("--stage", choices=["stage3", "stage4", "all"], default="all")
    parser.add_argument("--merge-stage3", type=Path, default=None)
    parser.add_argument("--ollama-model", default="qwen2.5:7b")
    parser.add_argument("--gemini-model", default="gemini-3.5-flash-lite")
    parser.add_argument("--gemini-delay", type=float, default=1.5)
    parser.add_argument(
        "--output",
        type=Path,
        default=Path("scripts/results/m8_2_ollama_vs_gemini_comparison.json"),
    )
    args = parser.parse_args()

    logging.disable(logging.INFO)
    all_cases = BENCHMARK_CASES + HOLDOUT_BENCHMARK_CASES
    if args.stage == "stage3":
        by_id = {c.id: c for c in all_cases}
        cases = [by_id[cid] for cid in STAGE3_IDS]
    elif args.stage == "stage4":
        stage3_set = set(STAGE3_IDS)
        cases = [c for c in all_cases if c.id not in stage3_set]
    else:
        cases = all_cases

    table, schema_json = create_benchmark_synthetic_dataset()
    tf = tempfile.NamedTemporaryFile(suffix=".parquet", delete=False)
    pq.write_table(table, tf.name)
    parquet_path = Path(tf.name)
    dataset_fp = hashlib.sha256(parquet_path.read_bytes()).hexdigest()[:16]

    dataset = Dataset(
        id=uuid.uuid4(),
        owner_id=uuid.uuid4(),
        name="Benchmark Sales Dataset",
        original_filename="benchmark_sales.parquet",
        file_format="csv",
        file_size_bytes=os.path.getsize(parquet_path),
        storage_key=f"compare-{uuid.uuid4()}",
        row_count=table.num_rows,
        column_count=table.num_columns,
        status="ready",
        schema_json=schema_json,
    )

    try:
        gemini_res = await evaluate_provider(
            provider_name="gemini",
            model_name=args.gemini_model,
            cases=cases,
            dataset=dataset,
            parquet_path=parquet_path,
            delay_seconds=args.gemini_delay,
        )
        ollama_res = await evaluate_provider(
            provider_name="ollama",
            model_name=args.ollama_model,
            cases=cases,
            dataset=dataset,
            parquet_path=parquet_path,
            delay_seconds=0.0,
        )
    finally:
        parquet_path.unlink(missing_ok=True)

    payload = {
        "evaluation_date": datetime.now(UTC).isoformat(),
        "benchmark_version": BENCHMARK_VERSION,
        "prompt_version": PROMPT_VERSION,
        "stage": args.stage,
        "dataset_fingerprint": dataset_fp,
        "dataset_rows": table.num_rows,
        "dataset_columns": table.num_columns,
        "results": {
            "ollama": ollama_res,
            "gemini": gemini_res,
        },
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    print(f"\nSaved comparison results to {args.output}")
    print("OLLAMA SUMMARY:", json.dumps(ollama_res["summary"], indent=2))
    print("GEMINI SUMMARY:", json.dumps(gemini_res["summary"], indent=2))


if __name__ == "__main__":
    asyncio.run(main())
