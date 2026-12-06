"""Deterministic verified response assembler and shared analytical summary renderer."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from app.analysis.contracts import AnalyticalResultColumn
from app.reports.formatter import (
    MetricSemanticKind,
    format_semantic_value,
    infer_metric_kind,
)
from app.verification.contracts import (
    ClaimVerificationResult,
    VerificationSummary,
)


def _humanize_col(col: str) -> str:
    return col.replace("_", " ").strip()


def _capitalize_sentence(text: str) -> str:
    s = text.strip()
    if not s:
        return s
    return s[0].upper() + s[1:]


def _format_dim(col_name: str, val: Any) -> str:
    if val is None:
        return "Unspecified"
    low = col_name.lower()
    if low in ("pclass", "passenger_class") and isinstance(val, (int, float)):
        return f"Class {int(val)}"
    if low == "survived" and val in (0, 1, "0", "1"):
        return "Survived" if int(val) == 1 else "Did not survive"
    return str(val)


def _extract_col_meta(
    columns: Sequence[AnalyticalResultColumn | dict[str, Any]],
) -> tuple[list[str], list[str]]:
    col_names: list[str] = []
    col_types: list[str] = []
    for idx, col in enumerate(columns):
        if isinstance(col, dict):
            col_names.append(str(col.get("name", f"col_{idx}")))
            col_types.append(str(col.get("type", "")))
        else:
            col_names.append(str(col.name))
            col_types.append(str(col.type))
    return col_names, col_types


def summarize_verified_results(
    columns: Sequence[AnalyticalResultColumn | dict[str, Any]],
    rows: Sequence[Sequence[Any]],
    *,
    question: str | None = None,
    limitations: Sequence[str] | None = None,
) -> str:
    """Produce a deterministic, human-readable analytical answer from verified results."""
    if not rows or not columns:
        base = "No matching records were found for the specified criteria."
    else:
        col_names, col_types = _extract_col_meta(columns)
        base = _render_rows_summary(col_names, col_types, rows, question or "")

    if limitations:
        return f"{base} Limitations: {'; '.join(limitations)}"
    return base


def _render_rows_summary(
    col_names: list[str],
    col_types: list[str],
    rows: Sequence[Sequence[Any]],
    question: str,
) -> str:
    # 1. Scalar 1x1
    if len(rows) == 1 and len(col_names) == 1:
        raw_val = rows[0][0]
        kind = infer_metric_kind(col_names[0], col_types[0], [raw_val])
        formatted = format_semantic_value(raw_val, kind, max_decimals=4)
        c_norm = col_names[0].lower().replace("_", "").replace(" ", "").replace("()", "")
        if c_norm in ("count*", "countstar", "count", "totalrecords"):
            return f"The dataset contains {formatted} records."
        if isinstance(raw_val, float) and raw_val.is_integer() and "." not in formatted:
            formatted = f"{formatted}.0"
        return f"{_humanize_col(col_names[0]).capitalize()}: {formatted}."

    # 2. Correlation 1x2
    if len(rows) == 1 and len(col_names) == 2 and any("corr" in c.lower() for c in col_names):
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

    # 4. Single row with 2 columns (e.g., LIMIT 1 extremum with associated dimension)
    if len(rows) == 1 and len(col_names) == 2:
        dim_name, metric_name = col_names[0], col_names[1]
        dim_val = _format_dim(dim_name, rows[0][0])
        kind = infer_metric_kind(metric_name, col_types[1], [rows[0][1]])
        metric_val = format_semantic_value(rows[0][1], kind, max_decimals=2)
        metric_label = _humanize_col(metric_name).lower()
        q_low = question.lower()
        if any(w in q_low for w in ("lowest", "minimum", "min ", "smallest", "bottom")):
            return _capitalize_sentence(f"{dim_val} has the lowest {metric_label} at {metric_val}.")
        if any(w in q_low for w in ("highest", "maximum", "max ", "largest", "top ")):
            return _capitalize_sentence(
                f"{dim_val} has the highest {metric_label} at {metric_val}."
            )
        return _capitalize_sentence(f"{dim_val} recorded {metric_label} of {metric_val}.")

    # 5. 2-column grouped / ranked result (2+ rows)
    if len(col_names) == 2 and len(rows) >= 2:
        dim_name, metric_name = col_names[0], col_names[1]
        metric_vals = [r[1] for r in rows if len(r) > 1]
        kind = infer_metric_kind(metric_name, col_types[1], metric_vals)
        metric_label = _humanize_col(metric_name).lower()
        sorted_rows = sorted(
            rows,
            key=lambda r: float(r[1]) if isinstance(r[1], (int, float)) else float("-inf"),
            reverse=True,
        )
        top_raw = sorted_rows[0][1]
        top_val = format_semantic_value(top_raw, kind, max_decimals=2)
        tied_top = [
            r for r in sorted_rows if format_semantic_value(r[1], kind, max_decimals=2) == top_val
        ]
        if len(tied_top) > 1:
            tied_names = " and ".join(_format_dim(dim_name, r[0]) for r in tied_top[:3])
            if len(tied_top) > 3:
                tied_names = f"{len(tied_top)} groups"
            return _capitalize_sentence(
                f"{tied_names} tied for the highest {metric_label} at {top_val}."
            )

        top_dim = _format_dim(dim_name, sorted_rows[0][0])
        if len(sorted_rows) == 2:
            sec_dim = _format_dim(dim_name, sorted_rows[1][0])
            sec_val = format_semantic_value(sorted_rows[1][1], kind, max_decimals=2)
            return _capitalize_sentence(
                f"{top_dim} has the higher {metric_label} at {top_val}, "
                f"compared to {sec_dim} at {sec_val}."
            )
        if len(sorted_rows) <= 5:
            rest = ", ".join(
                f"{_format_dim(dim_name, r[0])} ({format_semantic_value(r[1], kind, 2)})"
                for r in sorted_rows[1:]
            )
            return _capitalize_sentence(
                f"{top_dim} leads {metric_label} at {top_val}, followed by {rest}."
            )
        rest = ", ".join(
            f"{_format_dim(dim_name, r[0])} ({format_semantic_value(r[1], kind, 2)})"
            for r in sorted_rows[1:4]
        )
        return _capitalize_sentence(
            f"{top_dim} leads {metric_label} at {top_val}, followed by {rest}, "
            f"among {len(sorted_rows)} returned records (full ranking shown in the table)."
        )

    # 6. Single row with 3+ columns
    if len(rows) == 1:
        parts = []
        for idx, col_name in enumerate(col_names):
            kind = infer_metric_kind(col_name, col_types[idx], [rows[0][idx]])
            val_str = (
                format_semantic_value(rows[0][idx], kind, max_decimals=2)
                if kind != MetricSemanticKind.TEXT
                else str(rows[0][idx])
            )
            parts.append(f"{_humanize_col(col_name)}: {val_str}")
        return _capitalize_sentence(f"{', '.join(parts)}.")

    # 7. Multi-row multi-column table
    return f"Analysis returned {len(rows)} records across columns ({', '.join(col_names[:4])})."


def render_verified_claim_prose(res: ClaimVerificationResult) -> str:
    """Return technical verification rationale for a claim (for Evidence inspection only)."""
    return res.explanation


def assemble_verified_explanation(
    summary: VerificationSummary,
    columns: list[AnalyticalResultColumn],
    rows: list[list[object]],
    question: str | None = None,
) -> str:
    """Build a user-facing analytical summary strictly from verified result evidence."""
    return summarize_verified_results(
        columns=columns,
        rows=rows,
        question=question,
        limitations=summary.limitations,
    )
