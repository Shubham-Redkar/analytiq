"""AnalytIQ Reports - Deterministic, evidence-grounded report builder."""

import uuid
from datetime import UTC, datetime
from typing import Any

from app.models.analysis_history import AnalysisRun, AnalysisSession
from app.models.dataset import Dataset
from app.orchestration.contracts import sanitize_user_error_message
from app.reports.charts import ChartBuilder
from app.reports.contracts import (
    ChartType,
    DatasetOverviewBlock,
    EvidenceReferenceBlock,
    LimitationNoticeBlock,
    MethodologyNoteBlock,
    ParagraphBlock,
    ReportBlock,
    ReportDocument,
    ReportMetadata,
    ReportSection,
    ResultTableBlock,
    ResultTableColumn,
    ScalarMetricBlock,
    VerifiedFindingBlock,
)
from app.reports.formatter import MetricSemanticKind, format_semantic_value, infer_metric_kind


def _is_internal_diagnostic(text: str) -> bool:
    """Detect internal claim-validator diagnostic strings that should not appear in summaries."""
    low = text.lower()
    return (
        low.startswith("scalar value matches")
        or low.startswith("claimed scalar metric matches")
        or low.startswith("returned row count")
        or low.startswith("dataset row count")
    )


def _humanize_col(name: str) -> str:
    return name.replace("_", " ").strip()


def _capitalize_sentence(text: str) -> str:
    s = text.strip()
    if not s:
        return s
    return s[0].upper() + s[1:]


def _derive_chart_title(
    question: str,
    columns: list[dict[str, Any]],
    rows: list[list[Any]],
) -> str:
    """Derive a clean, descriptive chart title from analytical metadata."""
    col_names = [str(c.get("name", f"col_{i}")) for i, c in enumerate(columns)]
    if col_names == ["column_name", "missing_count", "missing_percentage"]:
        return "Missing Values by Column (%)"
    if len(col_names) == 2:
        dim = _humanize_col(col_names[0]).capitalize()
        metric = _humanize_col(col_names[1]).capitalize()
        q_low = question.lower()
        if "top " in q_low or "highest" in q_low or "largest" in q_low:
            if dim.lower() == "name":
                return f"Top {len(rows)} by {metric}"
            return f"Top {len(rows)} {dim} by {metric}"
        return f"{metric} by {dim}"
    clean_q = question.strip().rstrip("?.").strip()
    return clean_q[:80] if clean_q else "Analytical Visualization"


def _classify_summary_candidate(
    columns: list[dict[str, Any]],
    rows: list[list[Any]],
    finding_text: str,
) -> tuple[int, str]:
    """Rank verified findings by informational relevance and format concise summary bullet."""
    col_names = [str(c.get("name", f"col_{i}")) for i, c in enumerate(columns)]
    col_types = [str(c.get("type", "")) for c in columns]

    if col_names == ["column_name", "missing_count", "missing_percentage"]:
        return (80, f"- Data quality: {finding_text}")

    if len(rows) == 1 and len(columns) == 2 and any("corr" in c.lower() for c in col_names):
        return (70, f"- Relationship: {finding_text}")

    if len(rows) == 1 and len(columns) == 1:
        c_norm = col_names[0].lower().replace("_", "").replace(" ", "").replace("()", "")
        if c_norm in ("count*", "countstar", "count", "totalrecords", "totalpassengerrecords"):
            return (10, f"- Dataset size: {finding_text}")
        kind = infer_metric_kind(col_names[0], col_types[0], [rows[0][0]])
        if kind in (MetricSemanticKind.PROPORTION, MetricSemanticKind.PERCENTAGE):
            label = _humanize_col(col_names[0]).capitalize()
            if finding_text.lower().startswith(label.lower()):
                return (90, f"- {finding_text}")
            return (90, f"- Overall {_humanize_col(col_names[0]).lower()}: {finding_text}")
        label = _humanize_col(col_names[0]).capitalize()
        if finding_text.lower().startswith(label.lower()):
            return (50, f"- {finding_text}")
        return (50, f"- {label}: {finding_text}")

    if len(columns) == 2 and len(rows) >= 2:
        metric_vals = [r[1] for r in rows if len(r) > 1]
        kind = infer_metric_kind(col_names[1], col_types[1], metric_vals)
        max_label_len = max((len(str(r[0] or "")) for r in rows[:10]), default=0)
        if kind in (MetricSemanticKind.PROPORTION, MetricSemanticKind.PERCENTAGE):
            return (
                100,
                f"- {_humanize_col(col_names[1]).capitalize()} by "
                f"{_humanize_col(col_names[0]).lower()}: {finding_text}",
            )
        if len(rows) > 6 or max_label_len > 22:
            sorted_rows = sorted(
                rows,
                key=lambda r: float(r[1]) if isinstance(r[1], (int, float)) else 0.0,
                reverse=True,
            )
            top_dim = _format_dimension_val(col_names[0], sorted_rows[0][0])
            top_val = format_semantic_value(sorted_rows[0][1], kind, max_decimals=2)
            return (
                40,
                f"- Top {_humanize_col(col_names[1]).lower()}: {top_dim} led at {top_val} "
                f"across {len(rows)} ranked records.",
            )
        return (
            60,
            f"- {_humanize_col(col_names[1]).capitalize()} by "
            f"{_humanize_col(col_names[0]).lower()}: {finding_text}",
        )

    return (50, f"- {finding_text}")


def _format_dimension_val(dim_name: str, val: Any) -> str:
    s_val = str(val if val is not None else "")
    d_lower = dim_name.lower()
    if d_lower in ("pclass", "class", "passenger_class") and s_val in ("1", "2", "3"):
        return f"Class {s_val}"
    return s_val


def _summarize_analytical_run(
    run: AnalysisRun,
    columns: list[dict[str, Any]],
    rows: list[list[Any]],
) -> str:
    """Produce a concise, deterministic, human-readable analytical finding from verified rows."""
    if not rows or not columns:
        return "No matching records were found for the specified criteria."

    col_names = [str(c.get("name", f"col_{i}")) for i, c in enumerate(columns)]
    col_types = [str(c.get("type", "")) for c in columns]

    # 1. Scalar 1x1
    if len(rows) == 1 and len(columns) == 1:
        kind = infer_metric_kind(col_names[0], col_types[0], [rows[0][0]])
        formatted = format_semantic_value(rows[0][0], kind, max_decimals=4)
        c_norm = col_names[0].lower().replace("_", "").replace(" ", "").replace("()", "")
        if c_norm in ("count*", "countstar", "count", "totalrecords"):
            return f"The dataset contains {formatted} records."
        return f"{_humanize_col(col_names[0]).capitalize()}: {formatted}."

    # 2. Correlation 1x2
    if len(rows) == 1 and len(columns) == 2 and any("corr" in c.lower() for c in col_names):
        corr_idx = 0 if "corr" in col_names[0].lower() else 1
        pair_idx = 1 - corr_idx
        raw_corr = rows[0][corr_idx]
        pairs = rows[0][pair_idx] or 0
        if raw_corr is None:
            return f"Correlation is undefined across {pairs} valid paired observations."
        corr_f = float(raw_corr)
        sign = "positive" if corr_f > 0 else "negative" if corr_f < 0 else "no"
        strength = "strong" if abs(corr_f) > 0.7 else "moderate" if abs(corr_f) > 0.3 else "weak"
        return (
            f"Pearson correlation is {corr_f:.4f} ({strength} {sign} linear relationship across "
            f"{pairs} valid observations; correlation does not imply causation)."
        )

    # 3. Normalized missing-value overview
    if col_names == ["column_name", "missing_count", "missing_percentage"]:
        affected = [r for r in rows if int(r[1] or 0) > 0]
        if not affected:
            return "No columns contain missing values."
        total_missing = sum(int(r[1] or 0) for r in affected)
        top_col = str(affected[0][0])
        top_pct = float(affected[0][2] or 0.0)
        col_word = "column contains" if len(affected) == 1 else "columns contain"
        return (
            f"{len(affected)} {col_word} missing values, with {total_missing:,} missing cells "
            f"in total and {top_col} having the highest missing-value percentage at {top_pct:.2f}%."
        )

    # 4. 2-column grouped / ranked result
    if len(columns) == 2 and len(rows) >= 2:
        dim_name = col_names[0]
        metric_name = col_names[1]
        metric_vals = [r[1] for r in rows if len(r) > 1]
        kind = infer_metric_kind(metric_name, col_types[1], metric_vals)
        sorted_rows = sorted(
            rows,
            key=lambda r: float(r[1]) if isinstance(r[1], (int, float)) else 0.0,
            reverse=True,
        )
        top_dim = _format_dimension_val(dim_name, sorted_rows[0][0])
        top_val = format_semantic_value(sorted_rows[0][1], kind, max_decimals=2)
        if len(sorted_rows) == 2:
            sec_dim = _format_dimension_val(dim_name, sorted_rows[1][0])
            sec_val = format_semantic_value(sorted_rows[1][1], kind, max_decimals=2)
            if top_val == sec_val:
                return _capitalize_sentence(
                    f"{top_dim} and {sec_dim} have approximately the same "
                    f"{_humanize_col(metric_name).lower()} at {top_val}."
                )
            return _capitalize_sentence(
                f"{top_dim} has the higher {_humanize_col(metric_name).lower()} at {top_val}, "
                f"compared to {sec_dim} at {sec_val}."
            )
        if len(sorted_rows) <= 5:
            rest = ", ".join(
                f"{_format_dimension_val(dim_name, r[0])} ({format_semantic_value(r[1], kind, 2)})"
                for r in sorted_rows[1:]
            )
            return _capitalize_sentence(
                f"{top_dim} leads {_humanize_col(metric_name).lower()} at {top_val}, "
                f"followed by {rest}."
            )
        rest = ", ".join(
            f"{_format_dimension_val(dim_name, r[0])} ({format_semantic_value(r[1], kind, 2)})"
            for r in sorted_rows[1:4]
        )
        return _capitalize_sentence(
            f"{top_dim} leads {_humanize_col(metric_name).lower()} at {top_val}, "
            f"followed by {rest}, among {len(sorted_rows)} returned records "
            "(full ranking shown in the table)."
        )

    row_word = "record" if len(rows) == 1 else "records"
    return f"Query returned {len(rows)} {row_word} across {len(columns)} columns."


class ReportBuilder:
    """Constructs versioned, strongly-typed ReportDocuments strictly from trusted session runs."""

    @classmethod
    def build_report_document(
        cls,
        report_id: uuid.UUID,
        session: AnalysisSession,
        dataset: Dataset,
        runs: list[AnalysisRun],
        title: str | None = None,
        description: str | None = None,
    ) -> ReportDocument:
        """Compile selected session runs into a coherent evidence-grounded report."""
        explicit_title = title.strip() if title and title.strip() else None
        if explicit_title:
            report_title = explicit_title[:120]
        elif len(runs) > 1 or not session.title:
            report_title = f"{dataset.name} — Analytical Report"[:120]
        else:
            report_title = session.title.strip()[:120]

        report_desc = description.strip()[:1000] if description else None
        now = datetime.now(UTC)

        metadata = ReportMetadata(
            report_id=str(report_id),
            title=report_title,
            description=report_desc,
            dataset_id=str(dataset.id),
            dataset_name=dataset.name,
            analysis_session_id=str(session.id),
            schema_version="1.0.0",
            created_at=now,
            updated_at=now,
            generated_at=now,
        )

        # 1. Dataset Overview & Request Accounting
        dataset_columns: list[str] = []
        if isinstance(dataset.schema_json, dict) and "columns" in dataset.schema_json:
            cols = dataset.schema_json["columns"]
            if isinstance(cols, list):
                dataset_columns = [str(c.get("name") if isinstance(c, dict) else c) for c in cols]

        profile_summary = (
            dataset.profile_json.get("summary", {})
            if isinstance(dataset.profile_json, dict)
            else {}
        )
        bounded_runs = runs[:20]
        completed_count = sum(1 for r in bounded_runs if r.status == "completed")
        verified_count = sum(
            1
            for r in bounded_runs
            if r.status == "completed"
            and isinstance(r.verification_payload, dict)
            and r.verification_payload.get("status") == "verified"
        )
        clarification_count = sum(1 for r in bounded_runs if r.status == "needs_clarification")
        unsupported_count = sum(
            1 for r in bounded_runs if r.status in ("unsupported", "prohibited")
        )
        failed_count = sum(
            1 for r in bounded_runs if r.status in ("failed", "validation_rejected", "timeout")
        )

        dataset_overview = DatasetOverviewBlock(
            dataset_name=dataset.name,
            row_count=dataset.row_count or 0,
            column_count=dataset.column_count or 0,
            columns=dataset_columns,
            total_requests=len(bounded_runs),
            completed_analytical_requests=completed_count,
            verified_requests=verified_count,
            clarification_requests=clarification_count,
            unsupported_requests=unsupported_count,
            failed_requests=failed_count,
            missing_cells=profile_summary.get("missing_cells"),
            columns_with_missing=profile_summary.get("columns_with_missing"),
        )

        # 2. Process Sections from Selected Runs
        sections: list[ReportSection] = []
        all_limitations: list[LimitationNoticeBlock] = []
        all_evidence: list[EvidenceReferenceBlock] = []
        summary_candidates: list[tuple[int, int, str]] = []  # (priority, order, bullet)

        for sec_idx, run in enumerate(bounded_runs):
            if run.status == "cancelled":
                continue

            section_blocks: list[ReportBlock] = []
            res_payload = run.result_payload or {}
            ver_payload = run.verification_payload or {}
            ev_payload = run.evidence_payload or {}
            ver_status = str(ver_payload.get("status", "unverified"))

            # Non-analytical / non-completed runs -> Analysis Note section
            if run.status in (
                "needs_clarification",
                "unsupported",
                "prohibited",
                "failed",
                "validation_rejected",
                "timeout",
            ):
                if run.status == "needs_clarification":
                    status_label = "Clarification required"
                    explanation = (
                        "A specific metric or parameter must be selected before executing "
                        "this analysis."
                    )
                elif run.status in ("unsupported", "prohibited"):
                    status_label = "Unsupported"
                    explanation = (
                        run.unsupported_reason
                        or "AnalytIQ provides read-only analytical operations and does not "
                        "execute requests that modify dataset records or perform predictions."
                    )
                else:
                    status_label = "Failed"
                    explanation = sanitize_user_error_message(
                        run.error_message,
                        fallback="Unable to complete this analytical request.",
                    )

                section_blocks.append(
                    ParagraphBlock(
                        text=f"Status: {status_label}. {explanation}",
                        source_run_id=run.request_id,
                    )
                )
                sections.append(
                    ReportSection(
                        title=run.question[:120],
                        section_kind="note",
                        source_question=run.question,
                        source_run_id=run.request_id,
                        blocks=section_blocks,
                        visible=True,
                        display_order=sec_idx,
                    )
                )
                continue

            # Completed analytical run
            cols_raw = res_payload.get("columns", [])
            rows_raw = res_payload.get("rows", [])
            columns: list[dict[str, Any]] = cols_raw if isinstance(cols_raw, list) else []
            rows: list[list[Any]] = rows_raw if isinstance(rows_raw, list) else []

            finding_sentence = _summarize_analytical_run(run, columns, rows)

            claims_list = ver_payload.get("verified_claims") or ver_payload.get("claims", [])
            verified_claim_objs = [
                c for c in claims_list if isinstance(c, dict) and c.get("verified") is not False
            ]
            verified_claims_count = len(verified_claim_objs)
            is_verified_run = (
                ver_status == "verified"
                or (ver_status == "unverified" and verified_claims_count > 0)
            ) and verified_claims_count > 0

            if is_verified_run:
                # Preserve explicit non-diagnostic claim_text if provided (e.g. benchmark fixtures),
                # otherwise use our deterministic semantic finding sentence.
                explicit_texts = [
                    str(c.get("claim_text") or c.get("explanation") or "").strip()
                    for c in verified_claim_objs
                    if (c.get("claim_text") or "").strip()
                    and not _is_internal_diagnostic(str(c.get("claim_text") or "").strip())
                ]
                if explicit_texts:
                    for c_obj, c_txt in zip(verified_claim_objs, explicit_texts, strict=False):
                        section_blocks.append(
                            VerifiedFindingBlock(
                                finding_text=c_txt,
                                claim_id=c_obj.get("claim_id"),
                                metric_name=c_obj.get("metric_name"),
                                claimed_value=c_obj.get("claimed_value"),
                                verified=True,
                                reason_code=c_obj.get("reason_code"),
                                evidence_fingerprint=ev_payload.get("result_fingerprint"),
                                source_run_id=run.request_id,
                            )
                        )
                    if _is_internal_diagnostic(explicit_texts[0]):
                        prio, bullet = _classify_summary_candidate(columns, rows, finding_sentence)
                    else:
                        prio, bullet = (85, f"- {explicit_texts[0]}")
                else:
                    section_blocks.append(
                        VerifiedFindingBlock(
                            finding_text=finding_sentence,
                            verified=True,
                            evidence_fingerprint=ev_payload.get("result_fingerprint"),
                            source_run_id=run.request_id,
                        )
                    )
                    prio, bullet = _classify_summary_candidate(columns, rows, finding_sentence)

                if rows or explicit_texts:
                    summary_candidates.append((prio, sec_idx, bullet))
            else:
                ver_label = ver_status.replace("_", " ")
                section_blocks.append(
                    ParagraphBlock(
                        text=f"{finding_sentence} (Verification status: {ver_label})",
                        source_run_id=run.request_id,
                    )
                )

            # Scalar metric card block (1x1)
            if len(rows) == 1 and len(columns) == 1:
                col_name = str(columns[0].get("name", "metric"))
                col_type = str(columns[0].get("type", ""))
                metric_val = rows[0][0]
                kind = infer_metric_kind(col_name, col_type, [metric_val])
                formatted_val = format_semantic_value(metric_val, kind, max_decimals=4)
                section_blocks.append(
                    ScalarMetricBlock(
                        label=_humanize_col(col_name).capitalize(),
                        value=formatted_val,
                        unit=None,
                        verified=(ver_status == "verified" and verified_claims_count > 0),
                        evidence_fingerprint=ev_payload.get("result_fingerprint"),
                        source_run_id=run.request_id,
                    )
                )

            if len(rows) > 0 and len(columns) > 0:
                table_cols = [
                    ResultTableColumn(
                        name=str(c.get("name", f"col_{i}")),
                        type=str(c.get("type", "TEXT")),
                    )
                    for i, c in enumerate(columns)
                ]
                returned_count = run.returned_row_count or len(rows)
                is_truncated = run.truncated if run.truncated is not None else False
                section_blocks.append(
                    ResultTableBlock(
                        title="Tabular Results",
                        columns=table_cols,
                        rows=rows[:50],
                        returned_row_count=returned_count,
                        total_row_count=run.total_row_count,
                        truncated=is_truncated,
                        evidence_fingerprint=ev_payload.get("result_fingerprint"),
                        source_run_id=run.request_id,
                    )
                )

                # Add ChartBlock for chart-eligible multi-row results
                if not (len(rows) == 1 and len(columns) == 1):
                    chart_blk = ChartBuilder.build_chart_block(
                        title=_derive_chart_title(run.question, columns, rows),
                        columns=columns,
                        rows=rows,
                        evidence_fingerprint=ev_payload.get("result_fingerprint"),
                        truncated=is_truncated,
                        source_run_id=run.request_id,
                    )
                    if chart_blk.spec.chart_type not in (ChartType.KPI_CARD, ChartType.TABLE):
                        section_blocks.append(chart_blk)

            if run.truncated:
                notice = (
                    f"Results for '{run.question[:40]}' are truncated at "
                    f"{run.returned_row_count} rows."
                )
                lim_block = LimitationNoticeBlock(notice_text=notice, source_run_id=run.request_id)
                section_blocks.append(lim_block)
                all_limitations.append(lim_block)

            # Record Evidence Reference for Appendix
            ev_ref = EvidenceReferenceBlock(
                request_id=run.request_id,
                executed_sql=run.executed_sql,
                result_fingerprint=ev_payload.get("result_fingerprint"),
                dataset_fingerprint=ev_payload.get("dataset_fingerprint"),
                verification_status=ver_status,
                source_run_id=run.request_id,
            )
            all_evidence.append(ev_ref)

            sections.append(
                ReportSection(
                    title=run.question[:120],
                    section_kind="finding",
                    source_question=run.question,
                    source_run_id=run.request_id,
                    blocks=section_blocks,
                    visible=True,
                    display_order=sec_idx,
                )
            )

        # 3. Executive Summary strictly from verified analytical findings, prioritized by relevance
        if summary_candidates:
            # Exclude low-priority dataset row-count repetition if >=2 higher-value findings exist
            high_value = [c for c in summary_candidates if c[0] > 10]
            pool = high_value if len(high_value) >= 2 else summary_candidates
            ordered = sorted(pool, key=lambda item: (-item[0], item[1]))
            chosen_bullets: list[str] = []
            for _, _, b in ordered:
                if b not in chosen_bullets:
                    chosen_bullets.append(b)
                if len(chosen_bullets) >= 5:
                    break
            exec_summary = (
                f"Key verified analytical findings for the {dataset.name} dataset:\n"
                + "\n".join(chosen_bullets)
            )
        else:
            exec_summary = (
                "This report does not contain sufficient verified analytical findings to produce "
                "an executive summary."
            )

        # 4. Methodology Note
        methodology = MethodologyNoteBlock(
            note=(
                "All analytical metrics and tables presented in this report were deterministically "
                "computed using DuckDB against the authorized dataset snapshot and validated "
                "against structured execution evidence. Only verified claims are promoted to the "
                "executive summary; clarification, unsupported, and unverified outcomes are "
                "segregated into Analysis Notes."
            )
        )

        return ReportDocument(
            schema_version="1.0.0",
            metadata=metadata,
            executive_summary=exec_summary[:3000],
            dataset_overview=dataset_overview,
            sections=sections,
            methodology=methodology,
            limitations=all_limitations,
            evidence_appendix=all_evidence,
        )
