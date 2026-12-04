"""Regression and cross-domain generalization tests for M7.1 report export corrections."""

from __future__ import annotations

import base64
import re
import uuid
import zlib

from app.models.analysis_history import AnalysisRun, AnalysisSession
from app.models.dataset import Dataset
from app.models.report import Report
from app.reports.builder import ReportBuilder
from app.reports.charts import ChartBuilder
from app.reports.contracts import ChartType
from app.reports.exporters.csv import CSVExporter
from app.reports.exporters.pdf import PDFExporter


def _extract_pdf_text(pdf_bytes: bytes) -> str:
    """Decode ReportLab ASCII85/FlateDecode PDF streams and extract literal text strings."""
    chunks: list[str] = []
    for match in re.finditer(rb"stream\r?\n(.*?)endstream", pdf_bytes, re.DOTALL):
        raw_stream = match.group(1).strip(b"\r\n")
        decoded_bytes = raw_stream
        if raw_stream.endswith(b"~>"):
            try:
                decoded_bytes = base64.a85decode(raw_stream, adobe=True)
            except Exception:
                decoded_bytes = raw_stream
        try:
            decoded = zlib.decompress(decoded_bytes).decode("latin-1", errors="replace")
        except zlib.error:
            decoded = decoded_bytes.decode("latin-1", errors="replace")
        for lit in re.findall(r"\(((?:\\.|[^()])*)\)", decoded):
            chunks.append(lit.replace(r"\(", "(").replace(r"\)", ")"))
    return " ".join(chunks)


def _make_run(
    session_id: uuid.UUID,
    dataset_id: uuid.UUID,
    user_id: uuid.UUID,
    question: str,
    columns: list[dict[str, str]],
    rows: list[list[object]],
    executed_sql: str | None = "SELECT 1",
    status: str = "completed",
    ver_status: str = "verified",
    fingerprint: str | None = None,
) -> AnalysisRun:
    fp = fingerprint or ("a" * 64)
    return AnalysisRun(
        request_id=str(uuid.uuid4()),
        session_id=session_id,
        question=question,
        status=status,
        executed_sql=executed_sql,
        result_payload={"columns": columns, "rows": rows},
        verification_payload={
            "status": ver_status,
            "verified_claims": (
                [
                    {
                        "claim_id": "c1",
                        "claim_text": "Scalar value matches query output.",
                        "verified": True,
                    }
                ]
                if ver_status == "verified"
                else []
            ),
        },
        evidence_payload={"result_fingerprint": fp, "dataset_fingerprint": "d" * 64},
        returned_row_count=len(rows),
        total_row_count=len(rows),
        truncated=False,
    )


def test_pdf_preserves_complete_long_sql_unicode_and_missing_sql() -> None:
    """Defect A: Evidence appendix must never slice SQL at 300 chars or drop fingerprints."""
    user_id, ds_id, sess_id, rep_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    dataset = Dataset(
        id=ds_id,
        owner_id=user_id,
        name="Wide Ops & Café Schema",
        original_filename="ops.csv",
        storage_key="ops.parquet",
        file_format="csv",
        file_size_bytes=1024,
        row_count=500,
        column_count=16,
        schema_json={"columns": [{"name": f"col_{i}", "type": "VARCHAR"} for i in range(16)]},
        profile_json={"summary": {"missing_cells": 42, "columns_with_missing": 3}},
    )
    session = AnalysisSession(id=sess_id, user_id=user_id, dataset_id=ds_id, title="Wide Schema QA")

    cols_expr = ", ".join(f'COUNT(*) - COUNT("Col_{i}_Café") AS m_{i}' for i in range(18))
    template = (
        "SELECT COUNT(*) AS total_rows, {COLS} FROM dataset "
        'WHERE "Revenue" > 0 AND "Status" <> \'<blocked>\' LIMIT 1001'
    )
    long_sql = template.replace("{COLS}", cols_expr)
    assert len(long_sql) > 700
    full_fp = "f0123456789abcdef" * 4

    run_long = _make_run(
        sess_id,
        ds_id,
        user_id,
        "Which columns have missing values?",
        [
            {"name": "column_name", "type": "VARCHAR"},
            {"name": "missing_count", "type": "BIGINT"},
            {"name": "missing_percentage", "type": "DOUBLE"},
        ],
        [["Col_17_Café", 30, 6.0], ["Col_1_Café", 12, 2.4]],
        executed_sql=long_sql,
        fingerprint=full_fp,
    )
    run_missing_sql = _make_run(
        sess_id,
        ds_id,
        user_id,
        "Historical run without SQL",
        [{"name": "total_orders", "type": "BIGINT"}],
        [[500]],
        executed_sql=None,
    )

    doc = ReportBuilder.build_report_document(rep_id, session, dataset, [run_long, run_missing_sql])
    report = Report(
        id=rep_id,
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
    pdf_text = _extract_pdf_text(pdf_bytes)

    assert "m_17" in pdf_text
    assert "LIMIT 1001" in pdf_text
    assert full_fp in pdf_text
    assert "Original execution SQL evidence is unavailable" in pdf_text


def test_executive_summary_prioritization_and_ranking_completeness() -> None:
    """Defects B & E: Executive summary prioritizes rates/quality; 5-item ranking names all 5."""
    user_id, ds_id, sess_id, rep_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    dataset = Dataset(
        id=ds_id,
        owner_id=user_id,
        name="Retail Orders",
        original_filename="retail.csv",
        storage_key="retail.parquet",
        file_format="csv",
        file_size_bytes=2048,
        row_count=1000,
        column_count=8,
        schema_json={"columns": [{"name": "order_id", "type": "BIGINT"}]},
        profile_json={"summary": {"missing_cells": 25, "columns_with_missing": 2}},
    )
    session = AnalysisSession(id=sess_id, user_id=user_id, dataset_id=ds_id, title="Retail QA")

    runs = [
        _make_run(
            sess_id,
            ds_id,
            user_id,
            "How many orders?",
            [{"name": "total_records", "type": "BIGINT"}],
            [[1000]],
        ),
        _make_run(
            sess_id,
            ds_id,
            user_id,
            "Top 5 products by revenue",
            [{"name": "product_name", "type": "VARCHAR"}, {"name": "revenue", "type": "DOUBLE"}],
            [
                ["Alpha Enterprise Suite Pro", 500.0],
                ["Beta Analytics Core", 400.0],
                ["Gamma Cloud Connector", 300.0],
                ["Delta Stream Engine", 300.0],
                ["Epsilon Edge Node", 250.0],
            ],
        ),
        _make_run(
            sess_id,
            ds_id,
            user_id,
            "Top 7 regions by orders",
            [{"name": "region", "type": "VARCHAR"}, {"name": "orders", "type": "BIGINT"}],
            [[f"Region {i}", 100 - i] for i in range(7)],
        ),
        _make_run(
            sess_id,
            ds_id,
            user_id,
            "Compare return rates by priority_code",
            [
                {"name": "priority_code", "type": "BIGINT"},
                {"name": "return_rate", "type": "DOUBLE"},
            ],
            [[1, 0.425], [2, 0.1825], [3, 0.25]],
        ),
        _make_run(
            sess_id,
            ds_id,
            user_id,
            "Overall return rate",
            [{"name": "overall_return_rate", "type": "DOUBLE"}],
            [[0.285]],
        ),
        _make_run(
            sess_id,
            ds_id,
            user_id,
            "Unverified claim should not enter summary",
            [{"name": "discount", "type": "DOUBLE"}],
            [[0.99]],
            ver_status="unverified",
        ),
    ]

    doc = ReportBuilder.build_report_document(rep_id, session, dataset, runs)

    # Defect B: Priority summary includes rates, excludes unverified & raw count
    assert "42.50%" in doc.executive_summary
    assert "28.50%" in doc.executive_summary
    assert "1,000 records" not in doc.executive_summary
    assert "0.99" not in doc.executive_summary

    # Defect E: 5-row ranking includes all 5 items; 7-row ranking states abbreviation
    top5_sec = next(s for s in doc.sections if "Top 5 products" in s.title)
    top5_text = str(top5_sec.blocks[0])
    assert "Epsilon Edge Node" in top5_text
    assert "250" in top5_text

    top7_sec = next(s for s in doc.sections if "Top 7 regions" in s.title)
    top7_text = str(top7_sec.blocks[0])
    assert "among 7 returned records" in top7_text

    # Defect D: Discrete int priority_code vs return_rate must be BAR (not SCATTER)
    rate_sec = next(s for s in doc.sections if "Compare return rates" in s.title)
    chart_blocks = [b for b in rate_sec.blocks if b.block_type == "chart"]
    assert len(chart_blocks) == 1
    assert chart_blocks[0].spec.chart_type == ChartType.BAR
    assert chart_blocks[0].spec.units == "%"

    # Also verify ChartBuilder directly for discrete int code vs continuous float scatter
    assert (
        ChartBuilder.recommend_chart_type(
            [
                {"name": "priority_code", "type": "BIGINT"},
                {"name": "return_rate", "type": "DOUBLE"},
            ],
            [[1, 0.425], [2, 0.1825], [3, 0.25]],
        )
        == ChartType.BAR
    )
    assert (
        ChartBuilder.recommend_chart_type(
            [{"name": "height", "type": "DOUBLE"}, {"name": "weight", "type": "DOUBLE"}],
            [[170.5, 65.2], [180.1, 80.4]],
        )
        == ChartType.SCATTER
    )

    report = Report(
        id=rep_id,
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
    pdf_text = _extract_pdf_text(pdf_bytes)
    assert "Visualization" in pdf_text
    assert "Priority code" in pdf_text  # humanized header

    # CSV preserves raw precision and formula protection
    csv_text = CSVExporter.export_report_tables_to_csv(report)
    assert "0.1825" in csv_text
    assert "0.285" in csv_text
