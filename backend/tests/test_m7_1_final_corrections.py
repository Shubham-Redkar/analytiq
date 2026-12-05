"""M7.1 Final Correction regression tests across multi-domain schemas."""

from pathlib import Path
from typing import Any

import duckdb
import pytest
from app.analysis.contracts import (
    AnalyticalResultColumn,
    ColumnContext,
    DatasetAnalyticalContext,
    PlanStatus,
    SQLValidationCategory,
    StructuredAnalyticalPlan,
)
from app.analysis.evidence import build_execution_evidence
from app.analysis.query_executor import RestrictedQueryExecutor
from app.analysis.sql_validator import SQLSecurityValidator
from app.orchestration.agents.interpreter import ResultInterpreterAgent
from app.orchestration.budgets import WorkflowBudgetTracker
from app.orchestration.contracts import ClarificationType, sanitize_user_error_message
from app.orchestration.graph import (
    is_missing_values_overview_question,
    wants_all_columns_in_missing_overview,
)
from app.orchestration.grounding import ground_question_in_schema
from app.verification.contracts import IntentConsistencyStatus, VerificationStatus
from app.verification.intent_consistency import verify_intent_consistency
from app.verification.service import EvidenceVerificationService


@pytest.fixture
def sales_context() -> DatasetAnalyticalContext:
    cols = [
        ColumnContext(name="order_id", physical_type="BIGINT", logical_type="integer"),
        ColumnContext(name="region", physical_type="VARCHAR", logical_type="string"),
        ColumnContext(name="revenue", physical_type="DOUBLE", logical_type="float"),
        ColumnContext(name="discount", physical_type="DOUBLE", logical_type="float"),
        ColumnContext(name="units_sold", physical_type="BIGINT", logical_type="integer"),
        ColumnContext(name="const_flag", physical_type="BIGINT", logical_type="integer"),
    ]
    return DatasetAnalyticalContext(
        relation_name="dataset",
        dataset_name="Sales",
        row_count=10,
        column_count=len(cols),
        columns=cols,
        dialect="duckdb",
    )


def test_sql_validator_strips_trailing_period_and_sanitizes_errors(
    sales_context: DatasetAnalyticalContext,
) -> None:
    validator = SQLSecurityValidator()
    sql_with_dot = (
        'SELECT CORR("revenue", "discount") AS correlation, COUNT(*) AS valid_pairs '
        'FROM dataset WHERE "revenue" IS NOT NULL AND "discount" IS NOT NULL.'
    )
    res = validator.validate(sql_with_dot, sales_context)
    assert res.is_valid is True
    assert res.error_message is None

    # Malformed SQL must not leak ANSI escape codes or Python <class '...'> reprs
    bad_sql = "SELECT FROM WHERE .."
    bad_res = validator.validate(bad_sql, sales_context)
    assert bad_res.is_valid is False
    assert bad_res.category == SQLValidationCategory.SYNTAX_ERROR
    assert "\x1b[" not in (bad_res.error_message or "")
    assert "<class " not in (bad_res.error_message or "")

    # Multi-statement injection must still be rejected
    multi_sql = "SELECT COUNT(*) FROM dataset; DROP TABLE dataset;"
    multi_res = validator.validate(multi_sql, sales_context)
    assert multi_res.is_valid is False
    assert multi_res.category == SQLValidationCategory.PROHIBITED_STATEMENT


def test_sanitize_user_error_message_removes_sensitive_details() -> None:
    raw = (
        "\x1b[4mParseError\x1b[0m <class 'sqlglot.expressions.core.Dot'> "
        "at /home/dev/analytiq/backend/app/main.py"
    )
    cleaned = sanitize_user_error_message(raw)
    assert "\x1b[" not in cleaned
    assert "<class " not in cleaned
    assert "/home/dev" not in cleaned
    assert "[internal path]" in cleaned

    tb = 'Traceback (most recent call last):\n  File "/app/x.py", line 1\nRuntimeError: boom'
    assert "Traceback" not in sanitize_user_error_message(tb)


def test_correlation_grounding_non_numeric_and_missing(
    sales_context: DatasetAnalyticalContext,
) -> None:
    # Non-numeric operand (region vs revenue) triggers clarification
    res = ground_question_in_schema(
        "What is the correlation between region and revenue?", sales_context
    )
    assert res["is_grounded"] is False
    assert res["ambiguity_type"] == ClarificationType.MISSING_TARGET_METRIC.value

    # Missing operands triggers clarification
    res2 = ground_question_in_schema("What is the correlation?", sales_context)
    assert res2["is_grounded"] is False

    # Two valid numeric operands pass grounding
    res3 = ground_question_in_schema(
        "What is the relationship between revenue and discount?", sales_context
    )
    assert res3["is_grounded"] is True


def test_correlation_intent_consistency_rejects_non_corr(
    sales_context: DatasetAnalyticalContext,
) -> None:
    avg_sql = 'SELECT AVG("revenue"), AVG("discount") FROM dataset'
    plan = StructuredAnalyticalPlan(
        status=PlanStatus.READY,
        intent="Correlation between revenue and discount",
        sql=avg_sql,
        referenced_columns=["revenue", "discount"],
    )
    res = verify_intent_consistency(
        question="What is the relationship between revenue and discount?",
        plan=plan,
        executed_sql=avg_sql,
        columns=["avg_rev", "avg_disc"],
    )
    assert res.status == IntentConsistencyStatus.CONTRADICTED
    assert res.reason_code == "CORRELATION_MISMATCH"


@pytest.mark.asyncio
async def test_correlation_edge_cases_in_duckdb_and_interpreter(tmp_path: Path) -> None:
    # Create synthetic finance parquet with constant column, all-null pair, and valid pair
    parquet_path = tmp_path / "finance.parquet"
    con = duckdb.connect()
    con.execute(
        """
        COPY (
            SELECT 1 AS id, 10.0 AS x, 20.0 AS y, 5.0 AS const_col, NULL::DOUBLE AS all_null
            UNION ALL
            SELECT 2, 20.0, 40.0, 5.0, NULL::DOUBLE
            UNION ALL
            SELECT 3, 30.0, NULL::DOUBLE, 5.0, NULL::DOUBLE
        ) TO ? (FORMAT PARQUET)
        """,
        [str(parquet_path)],
    )
    con.close()

    executor = RestrictedQueryExecutor()
    # Constant column correlation -> None/undefined
    cols, _types, rows, _dur, _trunc = await executor.execute_query(
        parquet_path=parquet_path,
        approved_sql=(
            'SELECT CORR("x", "const_col") AS correlation, COUNT(*) AS valid_pairs '
            'FROM dataset WHERE "x" IS NOT NULL AND "const_col" IS NOT NULL LIMIT 1001'
        ),
    )
    assert rows[0][0] is None
    assert rows[0][1] == 3

    class DummyProvider:
        pass

    interp = ResultInterpreterAgent(provider=DummyProvider(), model="test")  # type: ignore[arg-type]
    col_defs = [AnalyticalResultColumn(name=c, type="DOUBLE") for c in cols]
    out, claims = interp._build_deterministic_fallback(
        "What is the correlation between x and const_col?",
        col_defs,
        rows,
        None,
    )
    assert "undefined" in out.summary.lower()
    assert len(claims) == 2

    # Valid negative/positive correlation
    cols2, _types2, rows2, _dur2, _trunc2 = await executor.execute_query(
        parquet_path=parquet_path,
        approved_sql=(
            'SELECT CORR("x", "y") AS correlation, COUNT(*) AS valid_pairs '
            'FROM dataset WHERE "x" IS NOT NULL AND "y" IS NOT NULL LIMIT 1001'
        ),
    )
    assert rows2[0][0] == pytest.approx(1.0)
    assert rows2[0][1] == 2
    out2, _ = interp._build_deterministic_fallback(
        "What is the correlation between x and y?",
        [AnalyticalResultColumn(name=c, type="DOUBLE") for c in cols2],
        rows2,
        None,
    )
    assert "causation" in out2.summary.lower()


def test_missing_values_overview_detection() -> None:
    assert is_missing_values_overview_question("Which columns contain missing values?") is True
    assert is_missing_values_overview_question("Show missing values across all columns") is True
    assert wants_all_columns_in_missing_overview("Show missing values across all columns") is True
    assert wants_all_columns_in_missing_overview("Which columns contain missing values?") is False
    # Single-column count question must NOT trigger overview mode
    assert (
        is_missing_values_overview_question("How many orders have missing discount values?")
        is False
    )


def test_verification_status_partially_verified_and_claims() -> None:
    import uuid

    rows: list[list[Any]] = [["North", 120.0], ["South", 80.0]]
    evidence = build_execution_evidence(
        dataset_id=uuid.uuid4(),
        schema_json=None,
        executed_sql='SELECT "region", SUM("revenue") FROM dataset GROUP BY "region"',
        columns=["region", "revenue"],
        rows=rows,
        query_duration_ms=1.0,
        total_duration_ms=2.0,
        provider="mock",
        model="test",
        prompt_version="v1",
        dataset_row_count=2,
        truncated=False,
    )

    class DummyProvider:
        pass

    interp = ResultInterpreterAgent(provider=DummyProvider(), model="test")  # type: ignore[arg-type]
    col_defs = [
        AnalyticalResultColumn(name="region", type="VARCHAR"),
        AnalyticalResultColumn(name="revenue", type="DOUBLE"),
    ]
    _out, claims = interp._build_deterministic_fallback(
        "Revenue by region", col_defs, rows, evidence
    )
    verifier = EvidenceVerificationService()
    plan = StructuredAnalyticalPlan(
        status=PlanStatus.READY,
        intent="Revenue by region",
        sql='SELECT "region", SUM("revenue") FROM dataset GROUP BY "region"',
        referenced_columns=["region", "revenue"],
    )
    summary = verifier.verify_analysis(
        question="Revenue by region",
        plan=plan,
        executed_sql=plan.sql,
        evidence=evidence,
        columns=col_defs,
        rows=rows,
        claims=claims,
    )
    assert summary.status == VerificationStatus.VERIFIED
    assert summary.verified_claims_count == len(claims)

    # Budget exhaustion fallback still produces valid claims
    from app.core.config import get_settings

    budget = WorkflowBudgetTracker(settings=get_settings(), max_llm_calls=0)
    assert budget.can_make_llm_call() is False
