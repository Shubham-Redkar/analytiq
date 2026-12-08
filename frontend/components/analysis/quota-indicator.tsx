"use client";

import React, { useEffect, useRef, useState } from "react";
import { Gauge, Info, RefreshCw } from "lucide-react";
import type { AnalysisQuotaStatus } from "../../lib/analysis-types";
import { cn } from "../../lib/utils";

interface QuotaIndicatorProps {
  quota: AnalysisQuotaStatus | null;
  fetchedAtMs?: number;
  loading?: boolean;
  error?: boolean;
  onRetry?: () => void;
  onCountdownElapsed?: () => void;
}

export function formatCountdownDuration(msRemaining: number): string {
  if (msRemaining <= 0) return "shortly";
  const totalSeconds = Math.ceil(msRemaining / 1000);
  const hours = Math.floor(totalSeconds / 3600);
  const minutes = Math.floor((totalSeconds % 3600) / 60);
  const seconds = totalSeconds % 60;
  if (hours > 0) {
    return `${hours}h ${minutes}m`;
  }
  if (minutes > 0) {
    return `${minutes}m`;
  }
  return `${seconds}s`;
}

export function computeQuotaRestoreMs(
  quota: AnalysisQuotaStatus | null,
  nowMs: number,
  fetchedAtMs?: number
): number | null {
  if (!quota?.next_available_at) return null;
  const nextTs = Date.parse(quota.next_available_at);
  const serverTs = Date.parse(quota.server_time);
  if (Number.isNaN(nextTs) || Number.isNaN(serverTs)) return null;
  const elapsedSinceFetch = fetchedAtMs !== undefined ? Math.max(0, nowMs - fetchedAtMs) : 0;
  return nextTs - (serverTs + elapsedSinceFetch);
}

export function QuotaIndicator({
  quota,
  fetchedAtMs,
  loading = false,
  error = false,
  onRetry,
  onCountdownElapsed,
}: QuotaIndicatorProps) {
  const [showInfo, setShowInfo] = useState(false);
  const [nowMs, setNowMs] = useState<number>(() => Date.now());
  const elapsedTriggeredForRef = useRef<string | null>(null);
  const containerRef = useRef<HTMLDivElement>(null);

  const remainingRestoreMs = computeQuotaRestoreMs(quota, nowMs, fetchedAtMs);

  useEffect(() => {
    if (!quota?.next_available_at) {
      elapsedTriggeredForRef.current = null;
      return;
    }
    const nextIso = quota.next_available_at;

    const tick = () => {
      const current = Date.now();
      setNowMs(current);
      const diff = computeQuotaRestoreMs(quota, current, fetchedAtMs);
      if (diff !== null && diff <= 0) {
        if (elapsedTriggeredForRef.current !== nextIso) {
          elapsedTriggeredForRef.current = nextIso;
          onCountdownElapsed?.();
        }
      }
    };

    const initialDiff = computeQuotaRestoreMs(quota, Date.now(), fetchedAtMs);
    const intervalMs = initialDiff !== null && initialDiff <= 60_000 ? 1_000 : 30_000;
    const id = window.setInterval(tick, intervalMs);
    return () => window.clearInterval(id);
  }, [quota, fetchedAtMs, onCountdownElapsed]);

  useEffect(() => {
    if (!showInfo) return;
    const handleOutside = (e: MouseEvent) => {
      if (containerRef.current && !containerRef.current.contains(e.target as Node)) {
        setShowInfo(false);
      }
    };
    const handleKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") setShowInfo(false);
    };
    document.addEventListener("mousedown", handleOutside);
    document.addEventListener("keydown", handleKey);
    return () => {
      document.removeEventListener("mousedown", handleOutside);
      document.removeEventListener("keydown", handleKey);
    };
  }, [showInfo]);

  if (loading && !quota) {
    return (
      <div
        className="inline-flex items-center gap-1.5 px-2.5 py-1 rounded-md border border-border bg-muted/40 text-[11px] text-muted-foreground whitespace-nowrap shrink-0"
        aria-live="polite"
      >
        <Gauge className="h-3 w-3 shrink-0" />
        <span>Checking usage...</span>
      </div>
    );
  }

  if (error || !quota) {
    return (
      <div
        className="inline-flex items-center gap-1.5 px-2.5 py-1 rounded-md border border-border bg-muted/40 text-[11px] text-muted-foreground whitespace-nowrap shrink-0"
        aria-live="polite"
      >
        <Gauge className="h-3 w-3 shrink-0" />
        <span>Usage unavailable</span>
        {onRetry && (
          <button
            type="button"
            onClick={onRetry}
            className="inline-flex items-center gap-0.5 text-foreground hover:underline cursor-pointer focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring rounded"
            aria-label="Retry loading query usage"
          >
            <RefreshCw className="h-3 w-3" />
            <span>Retry</span>
          </button>
        )}
      </div>
    );
  }

  if (!quota.enabled) {
    return null;
  }

  const isExhausted = quota.remaining <= 0;
  const isLow = !isExhausted && quota.remaining <= 2;

  return (
    <div ref={containerRef} className="relative inline-flex items-center shrink-0">
      <div
        className={cn(
          "inline-flex items-center gap-1.5 px-2 sm:px-2.5 py-1 rounded-md border text-[11px] font-medium whitespace-nowrap",
          isExhausted
            ? "border-rose-500/40 bg-rose-500/10 text-rose-700 dark:text-rose-300"
            : isLow
              ? "border-amber-500/40 bg-amber-500/10 text-amber-700 dark:text-amber-300"
              : "border-border bg-muted/40 text-foreground/85"
        )}
        aria-live="polite"
      >
        <Gauge className="h-3 w-3 shrink-0" />
        <span>
          {quota.remaining} of {quota.limit} queries remaining
        </span>
        {remainingRestoreMs !== null && remainingRestoreMs > 0 && (
          <span className="hidden md:inline text-muted-foreground font-normal">
            · Restores in {formatCountdownDuration(remainingRestoreMs)}
          </span>
        )}
        <button
          type="button"
          onClick={() => setShowInfo((prev) => !prev)}
          aria-expanded={showInfo}
          aria-label="Explain rolling query limit"
          className="ml-0.5 p-0.5 rounded hover:bg-background/60 text-muted-foreground hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring cursor-pointer"
        >
          <Info className="h-3 w-3" />
        </button>
      </div>

      {showInfo && (
        <div
          role="dialog"
          aria-label="Analytical query quota policy"
          className="absolute right-0 top-full mt-1.5 z-50 w-72 sm:w-80 rounded-xl border border-border bg-popover p-3.5 text-xs text-popover-foreground shadow-lg space-y-2"
        >
          <div className="font-semibold text-foreground">
            Rolling 6-hour query allowance ({quota.remaining} / {quota.limit} left)
          </div>
          <p className="text-muted-foreground leading-relaxed">
            You can run up to {quota.limit} AI-assisted analytical questions in any rolling six-hour
            period.
          </p>
          <p className="text-muted-foreground leading-relaxed">
            Each used query becomes available again six hours after it was charged.
          </p>
          <p className="text-muted-foreground leading-relaxed">
            Internal AI retries and automatic provider switching do not consume additional queries.
          </p>
          <p className="text-muted-foreground leading-relaxed">
            Questions cancelled after AI processing starts still count toward your limit.
          </p>
          {remainingRestoreMs !== null && remainingRestoreMs > 0 && (
            <div className="pt-1 border-t border-border/60 text-foreground font-medium">
              Next query restores in {formatCountdownDuration(remainingRestoreMs)}
            </div>
          )}
        </div>
      )}
    </div>
  );
}
