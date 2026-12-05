"""Clarification Agent for resolving analytical ambiguities with schema grounding."""

from app.analysis.contracts import ColumnContext, DatasetAnalyticalContext
from app.orchestration.contracts import (
    ClarificationOption,
    ClarificationOutput,
    ClarificationType,
)
from app.orchestration.semantic_classifier import (
    ColumnSemanticRole,
    classify_column_semantics,
    format_binary_rate_label,
    humanize_column_name,
)
from app.orchestration.state import GroundingAnalysis


class ClarificationAgent:
    """Formulates clear, actionable, schema-grounded clarification prompts."""

    def formulate_clarification(
        self,
        question: str,
        context: DatasetAnalyticalContext,
        grounding: GroundingAnalysis,
    ) -> ClarificationOutput:
        """Construct structured clarification based on grounding findings."""
        ambiguity_type_val = (
            grounding.get("ambiguity_type") or ClarificationType.GENERAL_AMBIGUITY.value
        )
        ambiguity_type = ClarificationType(ambiguity_type_val)

        numeric_cols = grounding.get("candidate_metrics") or []
        all_col_names = [col.name for col in context.columns]

        if ambiguity_type == ClarificationType.MISSING_TARGET_METRIC:
            col_map: dict[str, ColumnContext] = {c.name: c for c in context.columns}
            ranked_candidates: list[tuple[int, ColumnContext]] = []
            for col_name in numeric_cols:
                col_obj = col_map.get(col_name)
                if not col_obj:
                    continue
                role = classify_column_semantics(col_obj, context.row_count)
                if role in (
                    ColumnSemanticRole.CONTINUOUS_MEASUREMENT,
                    ColumnSemanticRole.MONETARY,
                    ColumnSemanticRole.PERCENTAGE_PROPORTION,
                ):
                    priority = 0
                elif role == ColumnSemanticRole.BINARY_INDICATOR:
                    priority = 1
                elif role == ColumnSemanticRole.DISCRETE_COUNT:
                    priority = 2
                else:
                    priority = 3
                ranked_candidates.append((priority, col_obj))

            ranked_candidates.sort(key=lambda item: item[0])

            options: list[ClarificationOption] = []
            for _prio, col_obj in ranked_candidates[:4]:
                role = classify_column_semantics(col_obj, context.row_count)
                human_name = humanize_column_name(col_obj.name)
                if role == ColumnSemanticRole.BINARY_INDICATOR:
                    label = format_binary_rate_label(col_obj.name)
                    desc = (
                        f"Calculate the proportion of records where '{col_obj.name}' is positive."
                    )
                else:
                    label = f"Average {human_name}"
                    desc = f"Calculate the average {human_name} across records."
                options.append(
                    ClarificationOption(
                        key=f"avg_{col_obj.name.lower()}",
                        label=label,
                        description=desc,
                        suggested_column=col_obj.name,
                    )
                )

            q_text = (
                grounding.get("suggested_clarification")
                or "Which metric would you like to measure?"
            )
            return ClarificationOutput(
                clarification_type=ambiguity_type,
                question=q_text,
                options=options,
                available_columns=[c.name for _, c in ranked_candidates],
            )

        if ambiguity_type == ClarificationType.SUBJECTIVE_RANKING:
            options = [
                ClarificationOption(
                    key=f"rank_{col.lower()}",
                    label=f"Rank by {col}",
                    description=f"Rank records descending by '{col}'.",
                    suggested_column=col,
                )
                for col in numeric_cols[:3]
            ]
            q_text = (
                grounding.get("suggested_clarification")
                or "Please specify the criteria to determine the ranking."
            )
            return ClarificationOutput(
                clarification_type=ambiguity_type,
                question=q_text,
                options=options,
                available_columns=numeric_cols,
            )

        if ambiguity_type == ClarificationType.MISSING_TIME_GRAIN:
            date_col = next(
                (
                    c.name
                    for c in context.columns
                    if "date" in c.physical_type.lower() or "time" in c.physical_type.lower()
                ),
                None,
            )
            options = [
                ClarificationOption(
                    key="month",
                    label="Monthly Trend",
                    description=f"Aggregate metrics by month using '{date_col}'.",
                    suggested_column=date_col,
                    suggested_filter="date_trunc('month', ...)",
                ),
                ClarificationOption(
                    key="day",
                    label="Daily Trend",
                    description=f"Aggregate metrics daily using '{date_col}'.",
                    suggested_column=date_col,
                    suggested_filter="date_trunc('day', ...)",
                ),
                ClarificationOption(
                    key="year",
                    label="Yearly Trend",
                    description=f"Aggregate metrics yearly using '{date_col}'.",
                    suggested_column=date_col,
                    suggested_filter="date_trunc('year', ...)",
                ),
            ]
            q_text = (
                grounding.get("suggested_clarification")
                or "What time interval should be used for the trend?"
            )
            return ClarificationOutput(
                clarification_type=ambiguity_type,
                question=q_text,
                options=options,
                available_columns=[date_col] if date_col else [],
            )

        if ambiguity_type == ClarificationType.UNAVAILABLE_METRIC:
            candidates = grounding.get("candidate_metrics") or []
            options = [
                ClarificationOption(
                    key=f"analyze_{col.lower()}",
                    label=f"Analyze by {col}",
                    description=f"Use '{col}' as the primary metric.",
                    suggested_column=col,
                )
                for col in candidates[:3]
            ]
            q_text = (
                grounding.get("suggested_clarification")
                or "The requested metric is not present in this dataset."
            )
            return ClarificationOutput(
                clarification_type=ambiguity_type,
                question=q_text,
                options=options,
                available_columns=all_col_names,
            )

        # General ambiguity fallback
        q_text = (
            grounding.get("suggested_clarification") or "Could you please clarify your question?"
        )
        return ClarificationOutput(
            clarification_type=ClarificationType.GENERAL_AMBIGUITY,
            question=q_text,
            options=[],
            available_columns=all_col_names,
        )
