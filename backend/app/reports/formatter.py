"""Shared semantic metric formatting utilities for AnalytIQ Reports."""

import re
from enum import StrEnum
from typing import Any


class MetricSemanticKind(StrEnum):
    PROPORTION = "proportion"  # 0..1 scale -> * 100 with %
    PERCENTAGE = "percentage"  # 0..100 scale -> % without multiplying
    CORRELATION = "correlation"  # -1..1 -> 4 decimal places
    INTEGER_COUNT = "integer_count"  # whole integer
    DECIMAL = "decimal"  # continuous float -> 2 decimal places
    TEXT = "text"


_PROPORTION_RE = re.compile(
    r"\b(rate|ratio|proportion|share)\b|_(rate|ratio|proportion|share)\b", re.I
)
_PERCENTAGE_RE = re.compile(r"percent|percentage|\bpct\b|_pct\b", re.I)
_CORR_RE = re.compile(r"\bcorr\b|correlation", re.I)


def infer_metric_kind(
    col_name: str,
    col_type: str = "",
    sample_values: list[Any] | None = None,
) -> MetricSemanticKind:
    """Conservatively infer display kind from column name, type, and values."""
    name = col_name or ""
    t = (col_type or "").lower()

    if _CORR_RE.search(name):
        return MetricSemanticKind.CORRELATION

    nums: list[float] = []
    for v in sample_values or []:
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            nums.append(float(v))

    if _PERCENTAGE_RE.search(name):
        if "percentage" in name.lower() or any(abs(n) > 1.0 for n in nums):
            return MetricSemanticKind.PERCENTAGE
        return MetricSemanticKind.PROPORTION

    if _PROPORTION_RE.search(name):
        if any(abs(n) > 1.0 for n in nums):
            return MetricSemanticKind.PERCENTAGE
        return MetricSemanticKind.PROPORTION

    if "int" in t and "interval" not in t:
        return MetricSemanticKind.INTEGER_COUNT

    if any(k in t for k in ("float", "double", "decimal", "numeric", "real")):
        return MetricSemanticKind.DECIMAL

    if nums and all(n.is_integer() for n in nums):
        return MetricSemanticKind.INTEGER_COUNT
    if nums:
        return MetricSemanticKind.DECIMAL

    return MetricSemanticKind.TEXT


def format_semantic_value(val: Any, kind: MetricSemanticKind, max_decimals: int = 2) -> str:
    """Format a scalar/cell value consistently without mutating raw evidence."""
    if val is None:
        return ""
    if isinstance(val, bool):
        return str(val)
    if not isinstance(val, (int, float)):
        try:
            num = float(str(val))
        except (ValueError, TypeError):
            return str(val)
    else:
        num = float(val)

    if kind == MetricSemanticKind.PROPORTION:
        return f"{num * 100:.2f}%"
    if kind == MetricSemanticKind.PERCENTAGE:
        return f"{num:.2f}%"
    if kind == MetricSemanticKind.CORRELATION:
        return f"{num:.4f}"
    if kind == MetricSemanticKind.INTEGER_COUNT:
        return f"{round(num):,}"
    if kind == MetricSemanticKind.DECIMAL:
        if num.is_integer():
            return f"{int(num):,}"
        return f"{num:,.{max_decimals}f}"
    return str(val)
