/// <reference types="vitest/globals" />
/// <reference types="@testing-library/jest-dom/vitest" />

import React from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import { AnalysisWorkspace } from "../components/analysis/analysis-workspace";
import { AnalysisResponseCard } from "../components/analysis/analysis-response-card";
import { WorkflowProgress } from "../components/analysis/workflow-progress";
import type { WorkflowAnalysisResponse } from "../lib/analysis-types";
import { api } from "../lib/api";

vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: vi.fn() }),
  usePathname: () => "/analysis",
  useSearchParams: () => ({ get: () => null }),
}));

vi.mock("../lib/api", () => ({
  api: {
    getAnalysisStatus: vi.fn(),
    listAnalysisSessions: vi.fn(),
  },
  ApiError: class ApiError extends Error {},
}));

function makeBaseResponse(
  overrides: Partial<WorkflowAnalysisResponse> = {}
): WorkflowAnalysisResponse {
  return {
    request_id: "req-1",
    dataset_id: "ds-1",
    status: "completed",
    question: "What is total revenue by region?",
    intent: "Grouped revenue sum",
    columns: [
      { name: "region", type: "VARCHAR" },
      { name: "total_revenue", type: "DOUBLE" },
    ],
    rows: [
      ["South", 2100],
      ["North", 2000],
    ],
    returned_row_count: 2,
    truncated: false,
    trace_events: [],
    total_llm_calls: 2,
    correction_attempts: 0,
    total_duration_ms: 850,
    ...overrides,
  };
}

describe("M8.3.2 — Automatic Provider Failover UI & Provenance", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.mocked(api.listAnalysisSessions).mockResolvedValue({
      items: [],
      total: 0,
      page: 1,
      page_size: 20,
      total_pages: 0,
    });
  });

  it("renders Cloud AI · Automatic indicator with dual-provider disclosure", async () => {
    vi.mocked(api.getAnalysisStatus).mockResolvedValue({
      analysis_available: true,
      provider: "gemini",
      model: "gemini-3.5-flash-lite",
      processing_mode: "cloud",
      status: "ready",
      timestamp: "2026-12-07T00:00:00Z",
      routing_mode: "automatic",
      availability: "available",
      primary: {
        provider: "gemini",
        model: "gemini-3.5-flash-lite",
        available: true,
        status: "ready",
        circuit_state: "closed",
      },
      fallback: {
        provider: "groq",
        model: "openai/gpt-oss-20b",
        available: true,
        status: "ready",
        circuit_state: "closed",
      },
    });

    render(
      <AnalysisWorkspace
        initialDatasets={[
          {
            id: "ds-1",
            name: "Sales Data",
            original_filename: "sales.csv",
            file_format: "CSV",
            file_size_bytes: 1024,
            row_count: 5,
            column_count: 4,
            status: "ready",
            created_at: "2026-12-07T00:00:00Z",
            updated_at: "2026-12-07T00:00:00Z",
          },
        ]}
      />
    );

    await waitFor(() => {
      const badge = screen.getByText("Cloud AI · Automatic");
      expect(badge).toBeInTheDocument();
      expect(badge.parentElement?.getAttribute("title")).toContain("Google Gemini");
      expect(badge.parentElement?.getAttribute("title")).toContain("Groq");
    });
  });

  it("renders WorkflowProgress provider_failover stage cleanly", () => {
    render(
      <WorkflowProgress
        startedAt={Date.now()}
        currentEvent={{
          request_id: "req-1",
          seq: 3,
          event_type: "provider_failover",
          stage: "routing",
          stage_name: "Switching to backup AI provider",
          status: "running",
          timestamp: "2026-12-07T00:00:00Z",
          elapsed_ms: 400,
        }}
      />
    );

    expect(screen.getByText("Switching to backup AI provider")).toBeInTheDocument();
    expect(screen.getByText(/temporarily unavailable/i)).toBeInTheDocument();
  });

  it("displays primary-only, failover, and mixed-provider provenance accurately", () => {
    const { rerender } = render(
      <AnalysisResponseCard
        response={makeBaseResponse({
          provenance: {
            configured_primary_provider: "gemini",
            configured_primary_model: "gemini-3.5-flash-lite",
            planning_provider: "gemini",
            planning_model: "gemini-3.5-flash-lite",
            interpretation_provider: "gemini",
            interpretation_model: "gemini-3.5-flash-lite",
            failover_occurred: false,
            actual_attempts: 2,
            logical_calls: 2,
          },
        })}
      />
    );
    expect(screen.getByText("AI provider: Google Gemini")).toBeInTheDocument();

    rerender(
      <AnalysisResponseCard
        response={makeBaseResponse({
          provenance: {
            configured_primary_provider: "gemini",
            configured_primary_model: "gemini-3.5-flash-lite",
            planning_provider: "groq",
            planning_model: "openai/gpt-oss-20b",
            interpretation_provider: "groq",
            interpretation_model: "openai/gpt-oss-20b",
            failover_occurred: true,
            fallback_reason: "quota_exhausted",
            actual_attempts: 3,
            logical_calls: 2,
          },
        })}
      />
    );
    expect(
      screen.getByText("AI provider: Groq · Automatically switched from Google Gemini")
    ).toBeInTheDocument();

    rerender(
      <AnalysisResponseCard
        response={makeBaseResponse({
          provenance: {
            configured_primary_provider: "gemini",
            configured_primary_model: "gemini-3.5-flash-lite",
            planning_provider: "gemini",
            planning_model: "gemini-3.5-flash-lite",
            interpretation_provider: "groq",
            interpretation_model: "openai/gpt-oss-20b",
            failover_occurred: true,
            fallback_reason: "rate_limit",
            actual_attempts: 3,
            logical_calls: 2,
          },
        })}
      />
    );
    expect(screen.getByText("Planning: Google Gemini · Interpretation: Groq")).toBeInTheDocument();
  });
});
