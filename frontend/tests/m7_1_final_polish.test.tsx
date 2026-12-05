import React from "react";
import { describe, it, expect, vi } from "vitest";
import { render, screen, fireEvent } from "@testing-library/react";
import { AnalysisResponseCard } from "../components/analysis/analysis-response-card";
import { recommendChart } from "../lib/chart-recommender";
import { formatSemanticMetricValue, inferMetricKind } from "../lib/metric-formatter";
import type { WorkflowAnalysisResponse } from "../lib/analysis-types";

function makeResponse(overrides: Partial<WorkflowAnalysisResponse> = {}): WorkflowAnalysisResponse {
  return {
    request_id: "req-1",
    dataset_id: "ds-1",
    status: "completed",
    question: "Test question",
    intent: "Test intent",
    columns: [],
    rows: [],
    returned_row_count: 0,
    truncated: false,
    trace_events: [],
    total_llm_calls: 1,
    correction_attempts: 0,
    total_duration_ms: 100,
    ...overrides,
  };
}

describe("M7.1 Final Polish — Formatting, Narratives, Clarifications & Charts", () => {
  it("formats scalar proportions consistently as percentages while avoiding double scaling", () => {
    const kProp = inferMetricKind({ name: "survival_rate", type: "DOUBLE" }, [0.36363636]);
    expect(kProp).toBe("proportion");
    expect(formatSemanticMetricValue(0.36363636, kProp)).toBe("36.36%");

    const kPct = inferMetricKind(
      { name: "missing_percentage", type: "DOUBLE" },
      [78.23, 20.57, 0.24]
    );
    expect(kPct).toBe("percentage");
    expect(formatSemanticMetricValue(78.23, kPct)).toBe("78.23%");

    const kDiscount = inferMetricKind({ name: "discount", type: "DOUBLE" }, [0.25]);
    expect(kDiscount).toBe("decimal");
    expect(formatSemanticMetricValue(0.25, kDiscount)).toBe("0.25");

    const scalarRateResp = makeResponse({
      question: "Overall survival rate",
      columns: [{ name: "survival_rate", type: "DOUBLE", duckdb_type: "DOUBLE" }],
      rows: [[0.36363636363636365]],
      returned_row_count: 1,
      verification: {
        status: "verified",
        total_claims_proposed: 1,
        verified_claims_count: 1,
        contradicted_claims_count: 0,
        unverifiable_claims_count: 0,
        verified_claims: [],
        contradicted_claims: [],
        unverifiable_claims: [],
      },
    });

    render(<AnalysisResponseCard response={scalarRateResp} />);
    expect(screen.getAllByText(/36\.36%/).length).toBeGreaterThanOrEqual(1);
  });

  it("capitalizes precision-aware tie narratives cleanly", () => {
    const tiedAvgResp = makeResponse({
      question: "What is the average resolution minutes by region?",
      columns: [
        { name: "region", type: "VARCHAR" },
        { name: "average_resolution_minutes", type: "DOUBLE" },
      ],
      rows: [
        ["east", 42.154],
        ["west", 42.148],
      ],
      returned_row_count: 2,
    });

    render(<AnalysisResponseCard response={tiedAvgResp} />);
    const narrative = screen.getByText(/approximately the same/i).textContent || "";
    expect(narrative.startsWith("East and west")).toBe(true);
    expect(narrative.toLowerCase()).not.toContain("average average");
  });

  it("produces human-readable chart titles from analytical intent and columns", () => {
    const topCols = [
      { name: "customer_name", type: "VARCHAR", duckdb_type: "VARCHAR" },
      { name: "total_spend", type: "DOUBLE", duckdb_type: "DOUBLE" },
    ];
    const topRows = [
      ["Alice", 900],
      ["Bob", 750],
      ["Charlie", 600],
    ];
    const recTop = recommendChart(
      topCols,
      topRows,
      3,
      false,
      "Show the top 3 customers by total spend"
    );
    expect(recTop.title).toBe("Top 3 by total spend");

    const missCols = [
      { name: "column_name", type: "VARCHAR", duckdb_type: "VARCHAR" },
      { name: "missing_count", type: "BIGINT", duckdb_type: "BIGINT" },
      { name: "missing_percentage", type: "DOUBLE", duckdb_type: "DOUBLE" },
    ];
    const missRows = [["notes", 10, 20.0]];
    const recMiss = recommendChart(
      missCols,
      missRows,
      1,
      false,
      "Which columns contain missing values?"
    );
    expect(recMiss.title).toBe("Missing values by column (%)");
    expect(recMiss.metricKind).toBe("percentage");
  });

  it("submits selected clarification option via callback", () => {
    const onClarify = vi.fn();
    const clarResp = makeResponse({
      status: "needs_clarification",
      question: "What is the average?",
      clarification: {
        needs_clarification: true,
        question: "Please specify which metric to measure.",
        options: [
          {
            key: "avg_salary",
            label: "Average salary",
            description: "Calculate the average salary across records.",
          },
          {
            key: "avg_active",
            label: "Overall active rate",
            description: "Calculate the proportion of active records.",
          },
        ],
      },
    });

    render(<AnalysisResponseCard response={clarResp} onClarify={onClarify} />);
    fireEvent.click(screen.getByText("Overall active rate"));
    expect(onClarify).toHaveBeenCalledWith("Overall active rate");
  });
});
