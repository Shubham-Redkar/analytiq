/**
 * Shared Semantic Metric Formatting Utilities for AnalytIQ (Phase 3).
 *
 * Ensures consistent display formatting across scalar KPI cards, narratives,
 * chart axes/tooltips, and result tables without mutating raw verified values.
 */

import type { AnalyticalResultColumn } from "./analysis-types";

export type MetricSemanticKind =
  | "proportion" // 0..1 scale -> multiply by 100 and append %
  | "percentage" // 0..100 scale -> append % without multiplying
  | "correlation" // -1..1 -> 4 decimal places
  | "integer_count" // whole numbers -> integer formatting
  | "decimal" // general continuous measurements -> 2 decimal places
  | "text";

const PROPORTION_NAME_RE = /\b(rate|ratio|proportion|share)\b|_(rate|ratio|proportion|share)\b/i;
const PERCENTAGE_NAME_RE = /percent|percentage|\bpct\b|_pct\b/i;
const CORRELATION_NAME_RE = /\bcorr\b|correlation/i;

/**
 * Infer semantic metric kind from column name, type, and column values.
 * Conservative: never treats ordinary values in [0, 1] as percentages without
 * column-name evidence, and never double-multiplies 0..100 percentages.
 */
export function inferMetricKind(
  col: Pick<AnalyticalResultColumn, "name" | "type" | "duckdb_type">,
  sampleValues: unknown[] = []
): MetricSemanticKind {
  const name = col.name || "";
  const t = (col.duckdb_type || col.type || "").toLowerCase();

  if (CORRELATION_NAME_RE.test(name)) {
    return "correlation";
  }

  const numericSamples = sampleValues
    .map((v) => (typeof v === "number" ? v : Number(v)))
    .filter((n) => !Number.isNaN(n) && Number.isFinite(n));

  // Explicit percentage (0-100 scale) vs proportion (0-1 scale)
  if (PERCENTAGE_NAME_RE.test(name)) {
    // If column explicitly says percentage (e.g. missing_percentage) or has values > 1, it is 0-100
    if (/percentage/i.test(name) || numericSamples.some((n) => Math.abs(n) > 1)) {
      return "percentage";
    }
    return "proportion";
  }

  if (PROPORTION_NAME_RE.test(name)) {
    // If values exceed 1 (e.g. 46.73), treat as already-scaled percentage
    if (numericSamples.some((n) => Math.abs(n) > 1)) {
      return "percentage";
    }
    return "proportion";
  }

  if (t.includes("int") && !t.includes("interval")) {
    return "integer_count";
  }

  if (
    t.includes("float") ||
    t.includes("double") ||
    t.includes("decimal") ||
    t.includes("numeric") ||
    t.includes("real")
  ) {
    return "decimal";
  }

  if (numericSamples.length > 0 && numericSamples.every((n) => Number.isInteger(n))) {
    return "integer_count";
  }
  if (numericSamples.length > 0) {
    return "decimal";
  }

  return "text";
}

export function formatSemanticMetricValue(
  val: unknown,
  kind: MetricSemanticKind,
  options: { maxDecimals?: number } = {}
): string {
  if (val === null || val === undefined) {
    return "";
  }
  const num = typeof val === "number" ? val : Number(val);
  if (typeof val === "boolean" || Number.isNaN(num)) {
    return String(val);
  }

  switch (kind) {
    case "proportion":
      return `${(num * 100).toFixed(2)}%`;
    case "percentage":
      return `${num.toFixed(2)}%`;
    case "correlation":
      return num.toFixed(4);
    case "integer_count":
      return Math.round(num).toLocaleString();
    case "decimal": {
      const dec = options.maxDecimals ?? 2;
      if (Number.isInteger(num)) {
        return num.toLocaleString();
      }
      return num.toLocaleString(undefined, {
        minimumFractionDigits: 0,
        maximumFractionDigits: dec,
      });
    }
    default:
      return String(val);
  }
}

export function formatAxisTick(val: number, kind: MetricSemanticKind): string {
  if (kind === "proportion") {
    return `${(val * 100).toFixed(0)}%`;
  }
  if (kind === "percentage") {
    return `${val.toFixed(0)}%`;
  }
  if (Math.abs(val) >= 1000) {
    return `${(val / 1000).toFixed(1)}k`;
  }
  if (Number.isInteger(val)) {
    return String(val);
  }
  return val.toFixed(1);
}
