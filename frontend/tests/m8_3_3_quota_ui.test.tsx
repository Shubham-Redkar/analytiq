import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { render, screen, fireEvent, waitFor, act } from "@testing-library/react";
import React from "react";
import {
  QuotaIndicator,
  computeQuotaRestoreMs,
  formatCountdownDuration,
} from "../components/analysis/quota-indicator";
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
  created_at: "2026-12-07T00:00:00Z",
  updated_at: "2026-12-07T00:00:00Z",
};

describe("M8.3.3 Quota Indicator & Workspace Usage Management", () => {
  beforeEach(() => {
    vi.restoreAllMocks();
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it("renders remaining quota, countdown, and rolling-window explanation", () => {
    const quota: AnalysisQuotaStatus = {
      enabled: true,
      limit: 10,
      window_seconds: 21600,
      used: 3,
      reserved: 0,
      remaining: 7,
      next_available_at: "2026-12-07T17:30:00Z",
      server_time: "2026-12-07T15:00:00Z",
    };

    const now = Date.now();
    expect(formatCountdownDuration(9_000_000)).toBe("2h 30m");
    expect(computeQuotaRestoreMs(quota, now, now)).toBe(9_000_000);

    render(<QuotaIndicator quota={quota} fetchedAtMs={now} />);

    expect(screen.getByText("7 of 10 queries remaining")).toBeTruthy();
    expect(screen.getByText(/Restores in 2h 30m/)).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: "Explain rolling query limit" }));
    expect(screen.getByText(/Rolling 6-hour query allowance/i)).toBeTruthy();
    expect(
      screen.getByText(/Each used query becomes available again six hours after it was charged/i)
    ).toBeTruthy();
    expect(
      screen.getByText(/Internal AI retries and automatic provider switching do not consume/i)
    ).toBeTruthy();
  });

  it("renders neutral unavailable state with retry when quota API fails", () => {
    const onRetry = vi.fn();
    render(<QuotaIndicator quota={null} error={true} onRetry={onRetry} />);

    expect(screen.getByText("Usage unavailable")).toBeTruthy();
    expect(screen.queryByText(/10 of 10/)).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Retry loading query usage" }));
    expect(onRetry).toHaveBeenCalledTimes(1);
  });

  it("refreshes quota when countdown reaches zero", () => {
    vi.useFakeTimers();
    const onElapsed = vi.fn();
    const now = Date.now();
    vi.setSystemTime(now);

    const quota: AnalysisQuotaStatus = {
      enabled: true,
      limit: 10,
      window_seconds: 21600,
      used: 10,
      reserved: 0,
      remaining: 0,
      next_available_at: "2026-12-07T15:00:02Z",
      server_time: "2026-12-07T15:00:00Z",
    };

    render(<QuotaIndicator quota={quota} fetchedAtMs={now} onCountdownElapsed={onElapsed} />);
    act(() => {
      vi.advanceTimersByTime(3000);
    });
    expect(onElapsed).toHaveBeenCalledTimes(1);
  });

  it("preserves draft and avoids failed turn on ANALYSIS_QUOTA_EXCEEDED 429", async () => {
    const initialQuota: AnalysisQuotaStatus = {
      enabled: true,
      limit: 10,
      window_seconds: 21600,
      used: 9,
      reserved: 0,
      remaining: 1,
      next_available_at: "2026-12-07T17:30:00Z",
      server_time: "2026-12-07T15:00:00Z",
    };
    const exhaustedQuota: AnalysisQuotaStatus = {
      ...initialQuota,
      used: 10,
      remaining: 0,
    };

    vi.spyOn(api, "getAnalysisStatus").mockResolvedValue({
      analysis_available: true,
      provider: "gemini",
      model: "gemini-3.5-flash-lite",
      processing_mode: "cloud",
      status: "ready",
      timestamp: "2026-12-07T15:00:00Z",
      routing_mode: "automatic",
      availability: "available",
    });
    vi.spyOn(api, "getAnalysisQuota").mockResolvedValue(initialQuota);
    vi.spyOn(api, "listAnalysisSessions").mockResolvedValue({
      items: [],
      total: 0,
      page: 1,
      page_size: 20,
      total_pages: 1,
    });

    const fetchMock = vi.fn().mockResolvedValue(
      new Response(
        JSON.stringify({
          detail: {
            code: "ANALYSIS_QUOTA_EXCEEDED",
            message: "You have used all 10 analysis queries in your rolling 6-hour window.",
            quota: exhaustedQuota,
          },
        }),
        { status: 429, headers: { "Content-Type": "application/json" } }
      )
    );
    vi.stubGlobal("fetch", fetchMock);

    render(<AnalysisWorkspace initialDatasets={[sampleDataset]} selectedDatasetId="ds-1" />);

    await waitFor(() => {
      expect(screen.getByText("1 of 10 queries remaining")).toBeTruthy();
    });

    const textarea = screen.getByPlaceholderText(
      /Ask a question about your dataset/i
    ) as HTMLTextAreaElement;
    fireEvent.change(textarea, { target: { value: "What is total revenue by region?" } });
    fireEvent.click(screen.getByRole("button", { name: "Submit analytical question" }));

    await waitFor(() => {
      expect(screen.getByText("Analysis limit reached")).toBeTruthy();
    });

    // Draft is preserved and no failed turn card was created
    expect(textarea.value).toBe("What is total revenue by region?");
    expect(screen.queryByText("Unable to complete analysis")).toBeNull();
    expect(screen.getByText("0 of 10 queries remaining")).toBeTruthy();
    expect(
      screen.getByText(/Your datasets, previous analyses and reports remain accessible/i)
    ).toBeTruthy();

    // Send button is now disabled due to exhausted quota
    const submitBtn = screen.getByRole("button", {
      name: /used all 10 analysis queries/i,
    }) as HTMLButtonElement;
    expect(submitBtn.disabled).toBe(true);
  });

  it("distinguishes non-quota 429 rate-limit from user quota exhaustion and sends idempotency key", async () => {
    const initialQuota: AnalysisQuotaStatus = {
      enabled: true,
      limit: 10,
      window_seconds: 21600,
      used: 2,
      reserved: 0,
      remaining: 8,
      next_available_at: "2026-12-07T17:30:00Z",
      server_time: "2026-12-07T15:00:00Z",
    };

    vi.spyOn(api, "getAnalysisStatus").mockResolvedValue({
      analysis_available: true,
      provider: "gemini",
      model: "gemini-3.5-flash-lite",
      processing_mode: "cloud",
      status: "ready",
      timestamp: "2026-12-07T15:00:00Z",
      routing_mode: "automatic",
      availability: "available",
    });
    vi.spyOn(api, "getAnalysisQuota").mockResolvedValue(initialQuota);
    vi.spyOn(api, "listAnalysisSessions").mockResolvedValue({
      items: [],
      total: 0,
      page: 1,
      page_size: 20,
      total_pages: 1,
    });

    const fetchMock = vi.fn().mockResolvedValue(
      new Response(JSON.stringify({ detail: "The analytical engine is busy." }), {
        status: 429,
        headers: { "Content-Type": "application/json" },
      })
    );
    vi.stubGlobal("fetch", fetchMock);

    render(<AnalysisWorkspace initialDatasets={[sampleDataset]} selectedDatasetId="ds-1" />);

    await waitFor(() => {
      expect(screen.getByText("8 of 10 queries remaining")).toBeTruthy();
    });

    const textarea = screen.getByPlaceholderText(/Ask a question about your dataset/i);
    fireEvent.change(textarea, { target: { value: "Revenue by region?" } });
    fireEvent.click(screen.getByRole("button", { name: "Submit analytical question" }));

    await waitFor(() => {
      expect(
        screen.getByText("The analysis service is busy. Please try again shortly.")
      ).toBeTruthy();
    });
    expect(screen.queryByText("Analysis limit reached")).toBeNull();

    // Idempotency key was sent in header and reused on Retry
    expect(fetchMock).toHaveBeenCalledTimes(1);
    const firstHeaders = fetchMock.mock.calls[0][1].headers as Record<string, string>;
    const firstKey = firstHeaders["X-Idempotency-Key"];
    expect(firstKey).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: /Retry analysis/i }));
    await waitFor(() => {
      expect(fetchMock).toHaveBeenCalledTimes(2);
    });
    const secondHeaders = fetchMock.mock.calls[1][1].headers as Record<string, string>;
    expect(secondHeaders["X-Idempotency-Key"]).toBe(firstKey);
  });
});
