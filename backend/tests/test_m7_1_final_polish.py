"""M7.1 Final Polish tests: semantic clarification, formatting, and PDF reporting."""

import uuid
from datetime import UTC, datetime

from app.analysis.contracts import ColumnContext, DatasetAnalyticalContext
from app.models.analysis_history import AnalysisRun, AnalysisSession
from app.models.dataset import Dataset
from app.models.report import Report
from app.orchestration.agents.clarification import ClarificationAgent
from app.orchestration.contracts import ClarificationType
from app.orchestration.grounding import ground_question_in_schema
from app.orchestration.semantic_classifier import ColumnSemanticRole, classify_column_semantics
from app.reports.builder import ReportBuilder
from app.reports.exporters.csv import CSVExporter
from app.reports.exporters.pdf import PDFExporter
from app.reports.formatter import MetricSemanticKind, format_semantic_value, infer_metric_kind


def _make_retail_context() -> DatasetAnalyticalContext:
    cols = [
        ColumnContext(
            name="order_id", physical_type="BIGINT", logical_type="integer", distinct_count=500
        ),
        ColumnContext(
            name="product_category",
            physical_type="VARCHAR",
            logical_type="string",
            distinct_count=6,
        ),
        ColumnContext(name="revenue", physical_type="DOUBLE", logical_type="float"),
        ColumnContext(name="quantity", physical_type="BIGINT", logical_type="integer"),
        ColumnContext(name="discount", physical_type="DOUBLE", logical_type="float"),
        ColumnContext(
            name="returned", physical_type="BIGINT", logical_type="integer", distinct_count=2
        ),
    ]
    return DatasetAnalyticalContext(
        relation_name="dataset",
        dataset_name="Retail Orders",
        row_count=500,
        column_count=len(cols),
        columns=cols,
        dialect="duckdb",
    )


def _make_employee_context() -> DatasetAnalyticalContext:
    cols = [
        ColumnContext(
            name="employee_id", physical_type="BIGINT", logical_type="integer", distinct_count=200
        ),
        ColumnContext(
            name="department_code", physical_type="BIGINT", logical_type="integer", distinct_count=8
        ),
        ColumnContext(name="salary", physical_type="DOUBLE", logical_type="float"),
        ColumnContext(name="years_experience", physical_type="DOUBLE", logical_type="float"),
        ColumnContext(name="satisfaction_score", physical_type="DOUBLE", logical_type="float"),
        ColumnContext(
            name="active", physical_type="BIGINT", logical_type="integer", distinct_count=2
        ),
    ]
    return DatasetAnalyticalContext(
        relation_name="dataset",
        dataset_name="Employee Directory",
        row_count=200,
        column_count=len(cols),
        columns=cols,
        dialect="duckdb",
    )


def _make_service_ops_context() -> DatasetAnalyticalContext:
    cols = [
        ColumnContext(
            name="ticket_id", physical_type="BIGINT", logical_type="integer", distinct_count=1000
        ),
        ColumnContext(
            name="priority_code", physical_type="BIGINT", logical_type="integer", distinct_count=4
        ),
        ColumnContext(name="resolution_minutes", physical_type="DOUBLE", logical_type="float"),
        ColumnContext(name="satisfaction_score", physical_type="DOUBLE", logical_type="float"),
        ColumnContext(
            name="resolved", physical_type="BIGINT", logical_type="integer", distinct_count=2
        ),
        ColumnContext(name="created_at", physical_type="TIMESTAMP", logical_type="datetime"),
    ]
    return DatasetAnalyticalContext(
        relation_name="dataset",
        dataset_name="Service Operations",
        row_count=1000,
        column_count=len(cols),
        columns=cols,
        dialect="duckdb",
    )


def test_cross_domain_semantic_classification_and_clarification() -> None:
    agent = ClarificationAgent()

    # 1. Retail dataset: excludes order_id, presents returned as rate, prioritizes revenue/discount
    retail_ctx = _make_retail_context()
    g_retail = ground_question_in_schema("What is the average?", retail_ctx)
    assert g_retail["ambiguity_type"] == ClarificationType.MISSING_TARGET_METRIC.value
    c_retail = agent.formulate_clarification("What is the average?", retail_ctx, g_retail)
    labels_retail = [o.label for o in c_retail.options]
    assert not any("order id" in lbl.lower() for lbl in labels_retail)
    assert any("Overall return rate" in lbl for lbl in labels_retail)
    assert any("Average revenue" in lbl for lbl in labels_retail)

    # 2. Employee dataset: excludes employee_id and department_code
    emp_ctx = _make_employee_context()
    assert (
        classify_column_semantics(emp_ctx.columns[0], emp_ctx.row_count)
        == ColumnSemanticRole.IDENTIFIER
    )
    assert (
        classify_column_semantics(emp_ctx.columns[1], emp_ctx.row_count)
        == ColumnSemanticRole.CATEGORICAL_CODE
    )
    g_emp = ground_question_in_schema("What is the average?", emp_ctx)
    c_emp = agent.formulate_clarification("What is the average?", emp_ctx, g_emp)
    labels_emp = [o.label for o in c_emp.options]
    assert not any("employee id" in lbl.lower() for lbl in labels_emp)
    assert not any("department code" in lbl.lower() for lbl in labels_emp)
    assert any("Average salary" in lbl for lbl in labels_emp)

    # 3. Service ops dataset: excludes ticket_id and priority_code
    svc_ctx = _make_service_ops_context()
    g_svc = ground_question_in_schema("What is the average?", svc_ctx)
    c_svc = agent.formulate_clarification("What is the average?", svc_ctx, g_svc)
    labels_svc = [o.label for o in c_svc.options]
    assert not any("ticket id" in lbl.lower() for lbl in labels_svc)
    assert not any("priority code" in lbl.lower() for lbl in labels_svc)
    assert any("Average resolution minutes" in lbl for lbl in labels_svc)
    assert any("Overall resolution rate" in lbl for lbl in labels_svc)


def test_semantic_metric_formatter_prevents_double_scaling() -> None:
    # 0..1 proportion -> * 100
    k_prop = infer_metric_kind("return_rate", "DOUBLE", [0.36363636])
    assert k_prop == MetricSemanticKind.PROPORTION
    assert format_semantic_value(0.36363636, k_prop) == "36.36%"

    # Already 0..100 percentage -> no * 100
    k_pct = infer_metric_kind("missing_percentage", "DOUBLE", [78.23, 20.57, 0.24])
    assert k_pct == MetricSemanticKind.PERCENTAGE
    assert format_semantic_value(78.23, k_pct) == "78.23%"

    # Ordinary decimal between 0 and 1 (not a rate) -> NOT converted to %
    k_dec = infer_metric_kind("discount", "DOUBLE", [0.25, 0.5])
    assert k_dec == MetricSemanticKind.DECIMAL
    assert format_semantic_value(0.25, k_dec) == "0.25"

    # Correlation -> 4 decimals
    k_corr = infer_metric_kind("correlation", "DOUBLE", [0.33793158])
    assert k_corr == MetricSemanticKind.CORRELATION
    assert format_semantic_value(0.33793158, k_corr) == "0.3379"

    # Integer count
    k_int = infer_metric_kind("record_count", "BIGINT", [418])
    assert k_int == MetricSemanticKind.INTEGER_COUNT
    assert format_semantic_value(418, k_int) == "418"


def test_report_builder_and_pdf_professional_structure_and_escaping() -> None:
    ds_id = uuid.uuid4()
    sess_id = uuid.uuid4()
    user_id = uuid.uuid4()
    now = datetime.now(UTC)

    dataset = Dataset(
        id=ds_id,
        owner_id=user_id,
        name="Retail Orders",
        original_filename="retail.csv",
        file_format="csv",
        file_size_bytes=1024,
        row_count=500,
        column_count=6,
        status="ready",
        storage_key="memory://retail.parquet",
        schema_json={"columns": [{"name": "product_category"}, {"name": "return_rate"}]},
        profile_json={"summary": {"missing_cells": 12, "columns_with_missing": 1}},
    )
    session = AnalysisSession(
        id=sess_id,
        user_id=user_id,
        dataset_id=ds_id,
        title="How many records are in this dataset?",
    )

    runs = [
        AnalysisRun(
            id=uuid.uuid4(),
            session_id=sess_id,
            request_id="req-1",
            question="Compare return rates by category",
            status="completed",
            executed_sql=(
                'SELECT "product_category", AVG("returned") AS return_rate FROM dataset GROUP BY 1'
            ),
            result_payload={
                "columns": [
                    {"name": "product_category", "type": "VARCHAR"},
                    {"name": "return_rate", "type": "DOUBLE"},
                ],
                "rows": [["Electronics & <Gadgets>", 0.4672897], ["Books", 0.125]],
            },
            returned_row_count=2,
            total_row_count=2,
            verification_payload={
                "status": "verified",
                "verified_claims": [
                    {
                        "verified": True,
                        "explanation": "Claimed scalar metric matches referenced cell value.",
                    }
                ],
            },
            evidence_payload={"result_fingerprint": "abc123def456"},
            created_at=now,
        ),
        AnalysisRun(
            id=uuid.uuid4(),
            session_id=sess_id,
            request_id="req-2",
            question="What is the average?",
            status="needs_clarification",
            created_at=now,
        ),
        AnalysisRun(
            id=uuid.uuid4(),
            session_id=sess_id,
            request_id="req-3",
            question="Delete all records",
            status="unsupported",
            unsupported_reason="Read-only mode.",
            created_at=now,
        ),
    ]

    doc = ReportBuilder.build_report_document(
        report_id=uuid.uuid4(),
        session=session,
        dataset=dataset,
        runs=runs,
    )

    # Descriptive multi-query title instead of first question
    assert doc.metadata.title == "Retail Orders — Analytical Report"
    # Accurate request accounting
    assert doc.dataset_overview.total_requests == 3
    assert doc.dataset_overview.completed_analytical_requests == 1
    assert doc.dataset_overview.verified_requests == 1
    assert doc.dataset_overview.clarification_requests == 1
    assert doc.dataset_overview.unsupported_requests == 1

    # Executive summary contains real findings, NOT internal diagnostics
    assert "46.73%" in doc.executive_summary
    assert "Claimed scalar metric matches" not in doc.executive_summary
    assert "Returned row count" not in doc.executive_summary

    # PDF exports cleanly even with XML special chars (&, <, >) and static chart
    report = Report(
        id=uuid.UUID(doc.metadata.report_id),
        user_id=user_id,
        dataset_id=ds_id,
        analysis_session_id=sess_id,
        title=doc.metadata.title,
        status="ready",
        schema_version="1.0.0",
        revision=1,
        document=doc.model_dump(mode="json"),
    )
    pdf_bytes = PDFExporter.export_report_to_pdf(report)
    assert pdf_bytes[:4] == b"%PDF"
    assert len(pdf_bytes) > 1500

    # CSV preserves raw numerical precision
    csv_text = CSVExporter.export_report_tables_to_csv(report)
    assert "0.4672897" in csv_text


def test_export_filename_sanitizes_unicode_em_dash() -> None:
    """Content-Disposition filenames must encode cleanly in latin-1 HTTP headers."""
    from app.api.v1.reports import _safe_export_filename

    pdf_name = _safe_export_filename("AnalytIQ_Report", "Titanic QA — Analytical Report", "pdf")
    csv_name = _safe_export_filename("AnalytIQ_Export", "Sales & Revenue — Q1 (2026)", "csv")
    pdf_name.encode("latin-1")
    csv_name.encode("latin-1")
    assert pdf_name.endswith(".pdf")
    assert csv_name.endswith(".csv")
    assert "Titanic_QA" in pdf_name
