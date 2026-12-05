import React from "react";
import { describe, it, expect, vi } from "vitest";
import { render, screen, fireEvent } from "@testing-library/react";
import { AnalysisResponseCard } from "../components/analysis/analysis-response-card";
import { recommendChart } from "../lib/chart-recommender";
import type { WorkflowAnalysisResponse } from "../lib/analysis-types";

function makeBaseResponse(
  overrides: Partial<WorkflowAnalysisResponse> = {}
): WorkflowAnalysisResponse {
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

describe("M7.1 Final Corrections — Frontend Regression Suite", () => {
  it("renders failed/validation_rejected responses without 0-matching-records narrative and supports retry", () => {
    const onRetry = vi.fn();
    const failedResp = makeBaseResponse({
      status: "validation_rejected",
      question: "What is the relationship between age and fare?",
      error_message:
        "Unable to complete this analysis. The analytical query could not be prepared successfully.",
    });

    render(<AnalysisResponseCard response={failedResp} onRetry={onRetry} />);
    expect(screen.queryByText(/0 matching records/i)).not.toBeInTheDocument();
    expect(screen.getByText(/Failed/i)).toBeInTheDocument();
    expect(screen.getByText(/could not be prepared successfully/i)).toBeInTheDocument();

    const retryBtn = screen.getByRole("button", { name: /Retry analysis/i });
    fireEvent.click(retryBtn);
    expect(onRetry).toHaveBeenCalledTimes(1);
  });

  it("renders genuine empty completed results clearly", () => {
    const emptyResp = makeBaseResponse({
      status: "completed",
      question: "Show passengers older than 150.",
      columns: [{ name: "Name", type: "VARCHAR" }],
      rows: [],
      returned_row_count: 0,
    });

    render(<AnalysisResponseCard response={emptyResp} />);
    expect(
      screen.getByText(/No matching records were found for this query\./i)
    ).toBeInTheDocument();
  });

  it("renders accurate verification badges for verified, partially_verified, insufficient_evidence, and contradicted", () => {
    const statuses: Array<{
      status: NonNullable<WorkflowAnalysisResponse["verification"]>["status"];
      label: RegExp;
    }> = [
      { status: "verified", label: /^Verified$/i },
      { status: "partially_verified", label: /^Partially Verified$/i },
      { status: "insufficient_evidence", label: /^Insufficient Evidence$/i },
      { status: "contradicted", label: /^Not Verified$/i },
    ];

    for (const item of statuses) {
      const { unmount } = render(
        <AnalysisResponseCard
          response={makeBaseResponse({
            columns: [{ name: "total_sales", type: "DOUBLE" }],
            rows: [[1250.5]],
            returned_row_count: 1,
            verification: {
              status: item.status,
              total_claims_proposed: 1,
              verified_claims_count: item.status === "verified" ? 1 : 0,
              contradicted_claims_count: item.status === "contradicted" ? 1 : 0,
              unverifiable_claims_count: item.status === "insufficient_evidence" ? 1 : 0,
              verified_claims: [],
              contradicted_claims: [],
              unverifiable_claims: [],
            },
          })}
        />
      );
      expect(screen.getByText(item.label)).toBeInTheDocument();
      unmount();
    }
  });

  it("avoids duplicate aggregation words in precision-aware tie narratives", () => {
    const tiedAvgResp = makeBaseResponse({
      question: "What is the average price by category?",
      columns: [
        { name: "category", type: "VARCHAR" },
        { name: "average_price", type: "DOUBLE" },
      ],
      rows: [
        ["Electronics", 30.2727],
        ["Clothing", 30.2723],
      ],
      returned_row_count: 2,
    });

    render(<AnalysisResponseCard response={tiedAvgResp} />);
    const text = screen.getByText(/approximately the same/i).textContent || "";
    expect(text.toLowerCase()).not.toContain("average average");
    expect(text).toContain("30.27");
  });

  it("handles undefined correlation safely without treating null as 0.0000", () => {
    const undefCorrResp = makeBaseResponse({
      question: "What is the correlation between x and const_col?",
      columns: [
        { name: "correlation", type: "DOUBLE" },
        { name: "valid_pairs", type: "BIGINT" },
      ],
      rows: [[null, 5]],
      returned_row_count: 1,
    });

    render(<AnalysisResponseCard response={undefCorrResp} />);
    expect(screen.getByText(/Correlation is undefined/i)).toBeInTheDocument();
    expect(screen.queryByText(/0\.0000/)).not.toBeInTheDocument();
  });

  it("renders normalized missing-value summary and recommends horizontal bar chart", () => {
    const cols = [
      { name: "column_name", type: "VARCHAR", duckdb_type: "VARCHAR" },
      { name: "missing_count", type: "BIGINT", duckdb_type: "BIGINT" },
      { name: "missing_percentage", type: "DOUBLE", duckdb_type: "DOUBLE" },
    ];
    const rows = [
      ["warehouse_notes", 42, 42.0],
      ["supplier_code", 8, 8.0],
    ];

    const rec = recommendChart(cols, rows, 2, false, "Which columns contain missing values?");
    expect(rec.type).toBe("horizontal-bar");
    expect(rec.dimensionColumn).toBe("column_name");
    expect(rec.metricColumn).toBe("missing_percentage");

    const missingResp = makeBaseResponse({
      question: "Which columns contain missing values?",
      columns: cols,
      rows,
      returned_row_count: 2,
    });
    render(<AnalysisResponseCard response={missingResp} />);
    expect(
      screen.getByText(
        /2 columns contain missing values, with 50 missing cells in total\. warehouse_notes has the highest missing-value percentage at 42\.00%\./i
      )
    ).toBeInTheDocument();
  });

  it("selects chart metric based on user question across competing numeric columns", () => {
    const cols = [
      { name: "product_name", type: "VARCHAR", duckdb_type: "VARCHAR" },
      { name: "age_days", type: "INTEGER", duckdb_type: "INTEGER" },
      { name: "revenue", type: "DOUBLE", duckdb_type: "DOUBLE" },
      { name: "price", type: "DOUBLE", duckdb_type: "DOUBLE" },
    ];
    const rows = [
      ["Widget A", 120, 5000, 19.99],
      ["Widget B", 90, 3200, 49.99],
    ];

    const recPrice = recommendChart(cols, rows, 2, false, "Compare top products by price");
    expect(recPrice.metricColumn).toBe("price");

    const recRev = recommendChart(cols, rows, 2, false, "Compare top products by revenue");
    expect(recRev.metricColumn).toBe("revenue");
  });
});
