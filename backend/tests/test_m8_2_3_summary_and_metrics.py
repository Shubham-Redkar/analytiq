"""M8.2.3 regression tests for analytical summaries, report consistency, and benchmark metrics."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from app.analysis.contracts import AnalyticalResultColumn
from app.analysis.evidence import build_execution_evidence
from app.models.analysis_history import AnalysisRun, AnalysisSession
from app.models.dataset import Dataset
from app.models.report import Report
from app.reports.builder import ReportBuilder
from app.reports.exporters.csv import CSVExporter
from app.reports.exporters.pdf import PDFExporter
from app.verification.contracts import (
    ClaimType,
    EvidenceReference,
    ScalarValueClaim,
    VerificationStatus,
)
from app.verification.response_builder import summarize_verified_results
from app.verification.service import EvidenceVerificationService


def test_verifier_rationale_excluded_from_primary_answer_and_preserved_in_evidence() -> None:
    """Internal verifier rationale stays in ClaimVerificationResult.explanation, not summary."""
    svc = EvidenceVerificationService()
    cols = [
        AnalyticalResultColumn(name="region", type="VARCHAR"),
        AnalyticalResultColumn(name="total_revenue", type="DOUBLE"),
    ]
    rows: list[list[object]] = [["North", 660.0]]
    sql = (
        'SELECT "region", SUM("revenue") AS total_revenue '
        'FROM dataset GROUP BY "region" ORDER BY total_revenue DESC LIMIT 1'
    )
    ev = build_execution_evidence(
        dataset_id=uuid.uuid4(),
        schema_json=None,
        executed_sql=sql,
        columns=["region", "total_revenue"],
        rows=rows,
        query_duration_ms=2.0,
        total_duration_ms=10.0,
        provider="gemini",
        model="gemini-3.5-flash-lite",
        prompt_version="2026.03.v2",
        dataset_row_count=5,
    )
    claim = ScalarValueClaim(
        claim_id="c1",
        claim_type=ClaimType.SCALAR_VALUE,
        metric_name="total_revenue",
        claimed_value=660.0,
        evidence_references=[
            EvidenceReference(
                result_fingerprint=ev.result_fingerprint,
                row_index=0,
                column_name="total_revenue",
            )
        ],
    )
    summary = svc.verify_analysis(
        question="Which region has the highest total revenue?",
        plan=None,
        executed_sql=ev.executed_sql,
        evidence=ev,
        columns=cols,
        rows=rows,
        claims=[claim],
    )
    assert summary.status == VerificationStatus.VERIFIED
    assert (
        summary.verified_claims[0].explanation
        == "Claimed scalar metric matches referenced cell value."
    )
    assert summary.verified_explanation is not None
    assert "Claimed scalar metric matches" not in summary.verified_explanation
    assert "North" in summary.verified_explanation
    assert "highest" in summary.verified_explanation
    assert "660" in summary.verified_explanation


def test_summarize_verified_results_covers_all_analytical_shapes() -> None:
    """Verify natural summaries across scalar, extremum, ties, missing, correlation, and empty."""
    assert (
        summarize_verified_results(
            [AnalyticalResultColumn(name="total_records", type="BIGINT")],
            [[418]],
        )
        == "The dataset contains 418 records."
    )

    low = summarize_verified_results(
        [
            AnalyticalResultColumn(name="region", type="VARCHAR"),
            AnalyticalResultColumn(name="total_revenue", type="DOUBLE"),
        ],
        [["South", 200.0]],
        question="Which region has the lowest total revenue?",
    )
    assert "South" in low and "lowest" in low and "200" in low

    tied = summarize_verified_results(
        [
            AnalyticalResultColumn(name="region", type="VARCHAR"),
            AnalyticalResultColumn(name="total_revenue", type="DOUBLE"),
        ],
        [["East", 250.0], ["West", 250.0], ["South", 100.0]],
        question="What is total revenue by region?",
    )
    assert "East" in tied and "West" in tied and "tied" in tied.lower() and "250" in tied

    corr = summarize_verified_results(
        [
            AnalyticalResultColumn(name="correlation", type="DOUBLE"),
            AnalyticalResultColumn(name="valid_pairs", type="BIGINT"),
        ],
        [[0.338, 331]],
    )
    assert "0.3380" in corr and "331" in corr and "does not imply causation" in corr

    miss = summarize_verified_results(
        [
            AnalyticalResultColumn(name="column_name", type="VARCHAR"),
            AnalyticalResultColumn(name="missing_count", type="BIGINT"),
            AnalyticalResultColumn(name="missing_percentage", type="DOUBLE"),
        ],
        [["Age", 86, 20.57]],
    )
    assert "Age" in miss and "86" in miss and "20.57%" in miss

    empty = summarize_verified_results(
        [AnalyticalResultColumn(name="order_id", type="BIGINT")],
        [],
    )
    assert "No matching records" in empty

    neg_lim = summarize_verified_results(
        [
            AnalyticalResultColumn(name="category", type="VARCHAR"),
            AnalyticalResultColumn(name="net_margin", type="DOUBLE"),
        ],
        [["Returns", -45.5], ["Clearance", 0.0]],
        limitations=["Results truncated to 1000 rows."],
    )
    assert (
        "Clearance" in neg_lim
        and "-45.5" in neg_lim
        and "Limitations: Results truncated" in neg_lim
    )


def test_report_pdf_and_csv_consistency_for_extremum_followup() -> None:
    """Report summary, PDF bytes, and CSV rows stay consistent with verified extremum results."""
    now = datetime.now(UTC)
    ds = Dataset(
        id=uuid.uuid4(),
        owner_id=uuid.uuid4(),
        name="M823 Synthetic Sales",
        original_filename="sales.csv",
        file_format="csv",
        file_size_bytes=256,
        storage_key="k",
        row_count=5,
        column_count=5,
        status="ready",
    )
    sess = AnalysisSession(
        id=uuid.uuid4(),
        user_id=ds.owner_id,
        dataset_id=ds.id,
        title="Sales Q&A",
    )
    sql = (
        'SELECT "region", SUM("revenue") AS total_revenue '
        'FROM dataset GROUP BY "region" ORDER BY total_revenue DESC LIMIT 1'
    )
    run = AnalysisRun(
        id=uuid.uuid4(),
        session_id=sess.id,
        request_id="req-m823-1",
        question="Which region has the highest total revenue?",
        intent="Find highest revenue region",
        status="completed",
        executed_sql=sql,
        result_payload={
            "columns": [
                {"name": "region", "type": "VARCHAR"},
                {"name": "total_revenue", "type": "DOUBLE"},
            ],
            "rows": [["North", 660.0]],
        },
        returned_row_count=1,
        total_row_count=1,
        evidence_payload={
            "result_fingerprint": "sha256:m823fp",
            "provider": "gemini",
            "model": "gemini-3.5-flash-lite",
            "query_duration_ms": 1.2,
            "total_duration_ms": 1200.0,
        },
        verification_payload={
            "status": "verified",
            "verified_claims": [
                {
                    "claim_id": "c1",
                    "verified": True,
                    "explanation": "Claimed scalar metric matches referenced cell value.",
                }
            ],
        },
        created_at=now,
    )

    doc = ReportBuilder.build_report_document(
        report_id=uuid.uuid4(),
        dataset=ds,
        session=sess,
        runs=[run],
    )
    assert "Query returned 1 record" not in doc.executive_summary
    assert "Claimed scalar metric matches" not in doc.executive_summary
    assert "North" in doc.executive_summary
    assert "660" in doc.executive_summary

    report = Report(
        id=uuid.UUID(doc.metadata.report_id),
        user_id=ds.owner_id,
        dataset_id=ds.id,
        analysis_session_id=sess.id,
        title=doc.metadata.title,
        status="ready",
        schema_version="1.0.0",
        revision=1,
        document=doc.model_dump(mode="json"),
    )
    pdf_bytes = PDFExporter.export_report_to_pdf(report)
    assert pdf_bytes.startswith(b"%PDF")
    assert len(pdf_bytes) > 1000

    csv_text = CSVExporter.export_report_tables_to_csv(report)
    assert "North" in csv_text and "660" in csv_text
