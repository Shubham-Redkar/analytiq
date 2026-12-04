"""Schema-aware conservative semantic column classification for AnalytIQ."""

import re
from enum import StrEnum

from app.analysis.contracts import ColumnContext


class ColumnSemanticRole(StrEnum):
    """Conservative semantic role inferred from schema metadata and distributions."""

    IDENTIFIER = "identifier"
    BINARY_INDICATOR = "binary_indicator"
    CATEGORICAL_CODE = "categorical_code"
    MONETARY = "monetary"
    PERCENTAGE_PROPORTION = "percentage_proportion"
    TEMPORAL = "temporal"
    DISCRETE_COUNT = "discrete_count"
    CONTINUOUS_MEASUREMENT = "continuous_measurement"
    TEXT_ATTRIBUTE = "text_attribute"
    UNKNOWN = "unknown"


_ID_NAME_RE = re.compile(
    r"(^id$|_id$|id$|^uuid$|^guid$|_key$|^key$|_no$|_num$|_number$)", re.IGNORECASE
)
_CODE_NAME_RE = re.compile(
    r"(^pclass$|_class$|^class$|_code$|^code$|_tier$|^tier$|_level$|^level$|"
    r"_grade$|^grade$|_rank$|^rank$|_priority$|^priority$|_status$|^status$|"
    r"_type$|^type$|_category$|^category$|_bin$|_bucket$)",
    re.IGNORECASE,
)
_MONETARY_NAME_RE = re.compile(
    r"(price|cost|revenue|salary|wage|income|fare|amount|total_spend|spend|"
    r"profit|margin|budget|fee|tax|discount|payment|balance|sales)",
    re.IGNORECASE,
)
_PCT_NAME_RE = re.compile(r"(pct|percent|percentage|rate|ratio|proportion|share)", re.IGNORECASE)
_BINARY_NAME_RE = re.compile(
    r"(^is_|^has_|^can_|^should_|^was_|_flag$|^flag$|survived|survival|"
    r"returned|resolved|active|enabled|verified|churned|converted|completed|approved)",
    re.IGNORECASE,
)
_COUNT_NAME_RE = re.compile(
    r"(count|cnt|qty|quantity|units|items|num_|number_of|sibsp|parch|children|siblings)",
    re.IGNORECASE,
)

# Common verb/participle to noun-rate phrasing for natural binary rate labels
_RATE_NOUN_MAP: dict[str, str] = {
    "survived": "survival",
    "returned": "return",
    "resolved": "resolution",
    "converted": "conversion",
    "churned": "churn",
    "completed": "completion",
    "approved": "approval",
    "cancelled": "cancellation",
    "canceled": "cancellation",
}


def humanize_column_name(col_name: str) -> str:
    """Convert raw column identifiers into readable lowercase phrases."""
    # Split snake_case and camelCase boundaries
    spaced = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", col_name)
    spaced = spaced.replace("_", " ").replace("-", " ")
    spaced = re.sub(r"\s+", " ", spaced).strip()
    return spaced.lower()


def classify_column_semantics(
    col: ColumnContext,
    dataset_row_count: int | None = None,
) -> ColumnSemanticRole:
    """Conservatively classify a column's analytical role using type, name, and cardinality."""
    name = col.name.strip()
    phys = col.physical_type.lower()
    logical = col.logical_type.lower()
    distinct = col.distinct_count

    if logical in ("date", "datetime", "timestamp") or any(
        t in phys for t in ("date", "time", "timestamp")
    ):
        return ColumnSemanticRole.TEMPORAL

    is_int = logical == "integer" or any(
        t in phys for t in ("int", "bigint", "smallint", "tinyint")
    )
    is_float = logical == "float" or any(
        t in phys for t in ("float", "double", "decimal", "numeric", "real")
    )
    is_numeric = is_int or is_float or logical == "number"

    if logical == "boolean" or "bool" in phys:
        return ColumnSemanticRole.BINARY_INDICATOR

    if not is_numeric:
        if _ID_NAME_RE.search(name):
            return ColumnSemanticRole.IDENTIFIER
        return ColumnSemanticRole.TEXT_ATTRIBUTE

    # 1. Identifiers / keys: integer/numeric with ID naming or unique row-key cardinality
    if _ID_NAME_RE.search(name):
        if distinct is None or dataset_row_count is None or distinct > 10:
            return ColumnSemanticRole.IDENTIFIER
    if (
        is_int
        and distinct is not None
        and dataset_row_count is not None
        and dataset_row_count > 20
        and distinct == dataset_row_count
        and any(k in name.lower() for k in ("id", "key", "code", "num", "no", "ticket"))
    ):
        return ColumnSemanticRole.IDENTIFIER

    # 2. Binary indicators: 2 distinct values with binary naming or 0/1 samples
    if is_int and (distinct == 2 or _BINARY_NAME_RE.search(name)):
        if distinct == 2 or _BINARY_NAME_RE.search(name):
            # Confirm not a tiny 2-row dataset measuring e.g. salary
            if _BINARY_NAME_RE.search(name) or (
                distinct == 2 and (dataset_row_count is None or dataset_row_count >= 5)
            ):
                return ColumnSemanticRole.BINARY_INDICATOR

    # 3. Categorical numeric codes: low-cardinality integer with code/class/tier naming
    if is_int and _CODE_NAME_RE.search(name):
        if distinct is None or distinct <= 25:
            return ColumnSemanticRole.CATEGORICAL_CODE

    # 4. Percentage / proportion metrics
    if _PCT_NAME_RE.search(name):
        return ColumnSemanticRole.PERCENTAGE_PROPORTION

    # 5. Monetary metrics
    if _MONETARY_NAME_RE.search(name):
        return ColumnSemanticRole.MONETARY

    # 6. Discrete counts vs continuous measurements
    if is_int:
        if _COUNT_NAME_RE.search(name):
            return ColumnSemanticRole.DISCRETE_COUNT
        # Low-cardinality integer without clear measurement name may be categorical code
        if distinct is not None and distinct <= 10 and dataset_row_count and dataset_row_count > 25:
            return ColumnSemanticRole.DISCRETE_COUNT
        return ColumnSemanticRole.CONTINUOUS_MEASUREMENT

    if is_float:
        return ColumnSemanticRole.CONTINUOUS_MEASUREMENT

    return ColumnSemanticRole.UNKNOWN


def format_binary_rate_label(col_name: str) -> str:
    """Produce a natural rate label for a binary indicator column."""
    cleaned = humanize_column_name(col_name)
    # Strip common boolean prefixes like "is " or "has "
    cleaned = re.sub(r"^(is|has|was|can)\s+", "", cleaned).strip()
    noun = _RATE_NOUN_MAP.get(cleaned, cleaned)
    return f"Overall {noun} rate"
