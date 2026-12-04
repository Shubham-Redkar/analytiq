"""AnalytIQ Reports - Deterministic, evidence-grounded chart specification builder."""

from typing import Any

from app.reports.contracts import ChartBlock, ChartSeriesSpec, ChartSpec, ChartType
from app.reports.formatter import MetricSemanticKind, infer_metric_kind


class ChartBuilder:
    """Builds typed chart specifications strictly grounded in actual execution rows."""

    @staticmethod
    def recommend_chart_type(
        columns: list[dict[str, Any]],
        rows: list[list[Any]],
        intent: str = "aggregation",
    ) -> ChartType:
        """Deterministically recommend suitable visualization from computed result dimensions."""
        col_count = len(columns)
        row_count = len(rows)

        # 1x1 scalar result
        if row_count == 1 and col_count == 1:
            return ChartType.KPI_CARD

        # Normalized missing-value overview
        if (
            col_count == 3
            and [str(c.get("name", "")) for c in columns]
            == ["column_name", "missing_count", "missing_percentage"]
            and row_count >= 1
        ):
            return ChartType.HORIZONTAL_BAR

        # 2 columns (e.g. Category + Numeric Metric, or Time series)
        if col_count == 2:
            dim_type = str(columns[0].get("type", "")).upper()
            dim_name = str(columns[0].get("name", "")).lower()
            # If temporal by type or name, line chart
            if any(t in dim_type for t in ["DATE", "TIME", "TIMESTAMP", "YEAR"]) or any(
                n in dim_name
                for n in ["date", "time", "timestamp", "year", "month", "quarter", "day"]
            ):
                return ChartType.LINE
            # Scatter for continuous numeric pairs (not discrete integer groups/codes)
            int_types = ["INT", "BIGINT", "SMALLINT", "TINYINT"]
            float_types = ["FLOAT", "DOUBLE", "DECIMAL", "NUMERIC", "REAL"]
            num_types = int_types + float_types
            metric_type = str(columns[1].get("type", "")).upper()
            discrete_dim_tokens = (
                "id",
                "key",
                "pclass",
                "class",
                "code",
                "tier",
                "level",
                "grade",
                "rating",
                "group",
                "bucket",
                "category",
                "status",
                "type",
            )
            dim_is_int_only = any(t in dim_type for t in int_types) and not any(
                t in dim_type for t in float_types
            )
            if any(t in dim_type for t in num_types) and any(t in metric_type for t in num_types):
                if row_count == 1 and (
                    "corr" in dim_name or "corr" in str(columns[1].get("name", "")).lower()
                ):
                    return ChartType.KPI_CARD
                if not any(k in dim_name for k in discrete_dim_tokens) and not (
                    dim_is_int_only and row_count <= 20
                ):
                    return ChartType.SCATTER
            max_label_len = max((len(str(r[0] or "")) for r in rows[:25]), default=0)
            if max_label_len > 15:
                return ChartType.HORIZONTAL_BAR
            return ChartType.BAR

        # Single row multiple columns
        if row_count == 1 and col_count > 1:
            return ChartType.BAR

        # Multi-column or complex: table
        return ChartType.TABLE

    @classmethod
    def build_chart_block(
        cls,
        title: str,
        columns: list[dict[str, Any]],
        rows: list[list[Any]],
        preferred_type: ChartType | None = None,
        evidence_fingerprint: str | None = None,
        truncated: bool = False,
        source_run_id: str | None = None,
    ) -> ChartBlock:
        """Construct a validated ChartBlock from computed tabular rows."""
        chart_type = preferred_type or cls.recommend_chart_type(columns, rows)
        col_names = [str(c.get("name", f"col_{i}")) for i, c in enumerate(columns)]

        data_points: list[dict[str, Any]] = []
        for r in rows[:200]:  # Bound data points to 200
            row_dict: dict[str, Any] = {}
            for i, name in enumerate(col_names):
                val = r[i] if i < len(r) else None
                row_dict[name] = val
            data_points.append(row_dict)

        x_key = col_names[0] if col_names else None
        if col_names == ["column_name", "missing_count", "missing_percentage"]:
            y_key = "missing_percentage"
        else:
            y_key = col_names[1] if len(col_names) > 1 else None

        y_units: str | None = None
        if y_key:
            y_idx = col_names.index(y_key)
            y_type = str(columns[y_idx].get("type", ""))
            y_vals = [r[y_idx] for r in rows[:50] if y_idx < len(r)]
            kind = infer_metric_kind(y_key, y_type, y_vals)
            if kind in (MetricSemanticKind.PROPORTION, MetricSemanticKind.PERCENTAGE):
                y_units = "%"

        series: list[ChartSeriesSpec] = []
        if y_key:
            series.append(ChartSeriesSpec(data_key=y_key, name=y_key))
        elif len(col_names) == 1:
            series.append(ChartSeriesSpec(data_key=col_names[0], name=col_names[0]))

        spec = ChartSpec(
            chart_type=chart_type,
            title=title,
            x_axis_key=x_key,
            y_axis_key=y_key,
            series=series,
            data=data_points,
            units=y_units,
            truncated=truncated,
            evidence_fingerprint=evidence_fingerprint,
        )

        return ChartBlock(
            spec=spec,
            source_run_id=source_run_id,
        )
