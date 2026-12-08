import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { render, screen, fireEvent, waitFor } from "@testing-library/react";
import React from "react";
import { AnalysisWorkspace } from "../components/analysis/analysis-workspace";
import { api } from "../lib/api";
import type { AnalysisQuotaStatus } from "../lib/analysis-types";
import type { Dataset } from "../lib/types";

vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: vi.fn(), replace: vi.fn() }),
  usePathname: () => "/analysis",
  useSearchParams: () => new URLSearchParams(),
}));

const sampleDataset: Dataset = {
  id: "ds-1",
  name: "sales.csv",
  original_filename: "sales.csv",
  file_format: "csv",
  file_size_bytes: 1024,
  row_count: 10,
  column_count: 2,
  status: "ready",
  schema_json: {
    row_count: 10,
    column_count: 2,
    columns: [
      { name: "region", duckdb_type: "VARCHAR", logical_type: "string", nullable: false },
      { name: "revenue", duckdb_type: "DOUBLE", logical_type: "float", nullable: false },
    ],
  },
  created_at: "2026-12-08T00:00:00Z",
  updated_at: "2026-12-08T00:00:00Z",
};

const sampleQuota: AnalysisQuotaStatus = {
  enabled: true,
  limit: 10,
  window_seconds: 21600,
  used: 2,
  reserved: 0,
  remaining: 8,
  next_available_at: null,
  server_time: "2026-12-08T10:00:00Z",
};

function makeSseResponse(events: unknown[]): Response {
  const payload = events.map((ev) => `data: ${JSON.stringify(ev)}\n\n`).join("");
  const encoder = new TextEncoder();
  const stream = new ReadableStream<Uint8Array>({
    start(controller) {
      controller.enqueue(encoder.encode(payload));
      controller.close();
    },
  });
  return new Response(stream, {
    status: 200,
    headers: { "Content-Type": "text/event-stream" },
  });
}

describe("M8.3.4 Shared Provider Capacity & Personal Quota Separation UI", () => {
  beforeEach(() => {
    vi.restoreAllMocks();
    vi.spyOn(api, "listAnalysisSessions").mockResolvedValue({
      items: [],
      total: 0,
      page: 1,
      page_size: 20,
      total_pages: 1,
    });
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it("renders Cloud AI · Capacity limited badge and proactive banner distinct from personal quota", async () => {
    vi.spyOn(api, "getAnalysisStatus").mockResolvedValue({
      analysis_available: false,
      provider: "gemini",
      model: "gemini-3.5-flash-lite",
      processing_mode: "cloud",
      status: "unavailable",
      timestamp: "2026-12-08T10:00:00Z",
      routing_mode: "automatic",
      availability: "capacity_limited",
    });
    vi.spyOn(api, "getAnalysisQuota").mockResolvedValue(sampleQuota);

    render(<AnalysisWorkspace initialDatasets={[sampleDataset]} selectedDatasetId="ds-1" />);

    await waitFor(() => {
      expect(screen.getByText("Cloud AI · Capacity limited")).toBeTruthy();
    });
    expect(screen.getByText("AI analysis is temporarily unavailable")).toBeTruthy();
    expect(screen.getByText(/Shared AI capacity is currently limited/i)).toBeTruthy();
    expect(
      screen.getByText(/Your datasets, previous analyses and reports remain accessible/i)
    ).toBeTruthy();
    expect(screen.getByText("8 of 10 queries remaining")).toBeTruthy();
    expect(screen.queryByText("Analysis limit reached")).toBeNull();
  });

  it("handles HTTP 503 AI_CAPACITY_UNAVAILABLE by preserving draft, avoiding failed turn, and showing uncharged notice", async () => {
    vi.spyOn(api, "getAnalysisStatus")
      .mockResolvedValueOnce({
        analysis_available: true,
        provider: "gemini",
        model: "gemini-3.5-flash-lite",
        processing_mode: "cloud",
        status: "ready",
        timestamp: "2026-12-08T10:00:00Z",
        routing_mode: "automatic",
        availability: "available",
      })
      .mockResolvedValue({
        analysis_available: false,
        provider: "gemini",
        model: "gemini-3.5-flash-lite",
        processing_mode: "cloud",
        status: "unavailable",
        timestamp: "2026-12-08T10:00:05Z",
        routing_mode: "automatic",
        availability: "capacity_limited",
      });
    vi.spyOn(api, "getAnalysisQuota").mockResolvedValue(sampleQuota);

    const retryAt = new Date(Date.now() + 90_000).toISOString();
    const fetchMock = vi.fn().mockResolvedValue(
      new Response(
        JSON.stringify({
          detail: {
            code: "AI_CAPACITY_UNAVAILABLE",
            message: "AI analysis capacity is temporarily unavailable. Please try again later.",
            retry_at: retryAt,
            user_quota_charged: false,
          },
        }),
        { status: 503, headers: { "Content-Type": "application/json" } }
      )
    );
    vi.stubGlobal("fetch", fetchMock);

    render(<AnalysisWorkspace initialDatasets={[sampleDataset]} selectedDatasetId="ds-1" />);

    await waitFor(() => {
      expect(screen.getByText("Cloud AI · Automatic")).toBeTruthy();
    });

    const textarea = screen.getByPlaceholderText(
      /Ask a question about your dataset/i
    ) as HTMLTextAreaElement;
    fireEvent.change(textarea, { target: { value: "Which region led revenue?" } });
    fireEvent.click(screen.getByRole("button", { name: "Submit analytical question" }));

    await waitFor(() => {
      expect(screen.getByText("AI analysis is temporarily unavailable")).toBeTruthy();
    });

    expect(screen.getByText(/This request did not use one of your analysis queries/i)).toBeTruthy();
    expect(screen.getByText(/Estimated availability in about/i)).toBeTruthy();
    expect(textarea.value).toBe("Which region led revenue?");
    expect(screen.queryByText("Unable to complete analysis")).toBeNull();
    expect(screen.queryByText("Analysis limit reached")).toBeNull();
    expect(screen.getByText("8 of 10 queries remaining")).toBeTruthy();
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it("handles SSE mid-stream capacity_limited error and recovers on user-initiated retry", async () => {
    vi.spyOn(api, "getAnalysisStatus").mockResolvedValue({
      analysis_available: true,
      provider: "gemini",
      model: "gemini-3.5-flash-lite",
      processing_mode: "cloud",
      status: "ready",
      timestamp: "2026-12-08T10:00:00Z",
      routing_mode: "automatic",
      availability: "available",
    });
    vi.spyOn(api, "getAnalysisQuota").mockResolvedValue(sampleQuota);

    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(
        makeSseResponse([
          {
            request_id: "req-1",
            seq: 1,
            event_type: "accepted",
            stage: "admission",
            stage_name: "Acquiring analytical execution permit",
            status: "queued",
            timestamp: "2026-12-08T10:00:01Z",
            elapsed_ms: 1,
          },
          {
            request_id: "req-1",
            seq: 2,
            event_type: "error",
            status: "capacity_limited",
            timestamp: "2026-12-08T10:00:02Z",
            elapsed_ms: 50,
            payload: {
              code: "AI_CAPACITY_UNAVAILABLE",
              detail: "AI analysis capacity is temporarily unavailable. Please try again later.",
              retry_at: new Date(Date.now() + 60_000).toISOString(),
              user_quota_charged: false,
            },
          },
        ])
      )
      .mockResolvedValueOnce(
        makeSseResponse([
          {
            request_id: "req-2",
            seq: 1,
            event_type: "result",
            status: "completed",
            timestamp: "2026-12-08T10:02:00Z",
            elapsed_ms: 120,
            session_id: "sess-1",
            result: {
              request_id: "req-2",
              dataset_id: "ds-1",
              session_id: "sess-1",
              status: "completed",
              question: "Which region led revenue?",
              intent: "aggregation",
              executed_sql: "SELECT region, SUM(revenue) FROM t GROUP BY 1",
              columns: [{ name: "region", duckdb_type: "VARCHAR" }],
              rows: [["North"]],
              returned_row_count: 1,
              truncated: false,
              trace_events: [],
              total_llm_calls: 1,
              correction_attempts: 0,
              total_duration_ms: 120,
            },
          },
        ])
      );
    vi.stubGlobal("fetch", fetchMock);

    render(<AnalysisWorkspace initialDatasets={[sampleDataset]} selectedDatasetId="ds-1" />);

    await waitFor(() => {
      expect(screen.getByText("Cloud AI · Automatic")).toBeTruthy();
    });

    const textarea = screen.getByPlaceholderText(
      /Ask a question about your dataset/i
    ) as HTMLTextAreaElement;
    fireEvent.change(textarea, { target: { value: "Which region led revenue?" } });
    fireEvent.click(screen.getByRole("button", { name: "Submit analytical question" }));

    await waitFor(() => {
      expect(screen.getByText("AI analysis is temporarily unavailable")).toBeTruthy();
    });
    expect(screen.getByText(/This request did not use one of your analysis queries/i)).toBeTruthy();
    expect(textarea.value).toBe("Which region led revenue?");
    expect(screen.queryByText("Unable to complete analysis")).toBeNull();

    // User manually retries later and succeeds; shared-capacity banner clears
    fireEvent.click(screen.getByRole("button", { name: "Submit analytical question" }));
    await waitFor(() => {
      expect(screen.queryByText("AI analysis is temporarily unavailable")).toBeNull();
    });
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it("handles charged post-dispatch SSE capacity_limited failure and supports dismissing banner", async () => {
    vi.spyOn(api, "getAnalysisStatus").mockResolvedValue({
      analysis_available: true,
      provider: "gemini",
      model: "gemini-3.5-flash-lite",
      processing_mode: "cloud",
      status: "ready",
      timestamp: "2026-12-08T10:00:00Z",
      routing_mode: "automatic",
      availability: "available",
    });
    vi.spyOn(api, "getAnalysisQuota").mockResolvedValue(sampleQuota);

    const fetchMock = vi.fn().mockResolvedValueOnce(
      makeSseResponse([
        {
          request_id: "req-charged",
          seq: 1,
          event_type: "error",
          status: "capacity_limited",
          timestamp: "2026-12-08T10:00:02Z",
          elapsed_ms: 80,
          payload: {
            code: "AI_CAPACITY_UNAVAILABLE",
            detail: "Shared AI capacity ran out before synthesis.",
            retry_at: null,
            user_quota_charged: true,
          },
        },
      ])
    );
    vi.stubGlobal("fetch", fetchMock);

    render(<AnalysisWorkspace initialDatasets={[sampleDataset]} selectedDatasetId="ds-1" />);

    await waitFor(() => {
      expect(screen.getByText("Cloud AI · Automatic")).toBeTruthy();
    });

    const textarea = screen.getByPlaceholderText(
      /Ask a question about your dataset/i
    ) as HTMLTextAreaElement;
    fireEvent.change(textarea, { target: { value: "Revenue summary?" } });
    fireEvent.click(screen.getByRole("button", { name: "Submit analytical question" }));

    await waitFor(() => {
      expect(screen.getByText("Unable to complete analysis")).toBeTruthy();
    });
    expect(screen.getByText("AI analysis is temporarily unavailable")).toBeTruthy();
    expect(screen.queryByText(/This request did not use one of your analysis queries/i)).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "Dismiss shared capacity notice" }));
    expect(screen.queryByText("AI analysis is temporarily unavailable")).toBeNull();
  });
});
