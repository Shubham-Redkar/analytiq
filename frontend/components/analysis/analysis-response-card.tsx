"use client";

import React, { useState, useMemo } from "react";
import type { WorkflowAnalysisResponse } from "../../lib/analysis-types";
import { ResultTable } from "./result-table";
import { ChartContainer } from "./chart-container";
import { EvidencePanel } from "./evidence-panel";
import { ClarificationCard } from "./clarification-card";
import {
  CheckCircle2,
  AlertTriangle,
  ChevronDown,
  ChevronRight,
  BarChart2,
  Table as TableIcon,
  ShieldAlert,
  RotateCcw,
} from "lucide-react";
import { recommendChart } from "../../lib/chart-recommender";
import { formatSemanticMetricValue, inferMetricKind } from "../../lib/metric-formatter";
import { formatColumnLabel, formatDisplayHeader } from "../../lib/suggested-questions";

function capitalizeSentence(text: string): string {
  if (!text) return text;
  return text.charAt(0).toUpperCase() + text.slice(1);
}

function formatProviderName(provider?: string | null): string {
  if (!provider) return "Unknown";
  switch (provider.toLowerCase()) {
    case "gemini":
      return "Google Gemini";
    case "groq":
      return "Groq";
    case "ollama":
      return "Ollama (Local)";
    case "mock":
      return "Mock";
    default:
      return provider;
  }
}

function formatProviderProvenanceLabel(response: WorkflowAnalysisResponse): string | null {
  const prov = response.provenance ?? response.evidence?.provenance;
  if (prov) {
    const planProv = prov.planning_provider;
    const interpProv = prov.interpretation_provider;
    if (planProv && interpProv && planProv !== interpProv) {
      return `Planning: ${formatProviderName(planProv)} · Interpretation: ${formatProviderName(interpProv)}`;
    }
    if (planProv && prov.interpretation_deterministic) {
      return `AI provider: ${formatProviderName(planProv)} · Interpretation: Deterministic`;
    }
    const activeProv = planProv || interpProv;
    if (activeProv) {
      if (prov.failover_occurred) {
        return `AI provider: ${formatProviderName(activeProv)} · Automatically switched from ${formatProviderName(prov.configured_primary_provider)}`;
      }
      return `AI provider: ${formatProviderName(activeProv)}`;
    }
  }
  if (response.evidence?.provider) {
    return `AI provider: ${formatProviderName(response.evidence.provider)}`;
  }
  return null;
}

interface AnalysisResponseCardProps {
  response: WorkflowAnalysisResponse;
  onClarify?: (option: string) => void;
  onRetry?: () => void;
}

/**
 * Build a human-readable verified insight from deterministic result data.
 * Produces clear analytical findings (e.g. ranking comparisons, rate percentages, totals)
 * while keeping technical verification statements (row count match, exact claim proofs)
 * segregated inside the Evidence Panel.
 */
function buildHumanReadableInsight(response: WorkflowAnalysisResponse): string | null {
  if (response.status === "needs_clarification" || response.clarification?.needs_clarification) {
    return null; // ClarificationCard renders the actionable question and options
  }
  if (response.unsupported_reason || response.status === "unsupported") {
    return null; // Dedicated unsupported banner renders the reason
  }
  if (
    response.status === "failed" ||
    response.status === "validation_rejected" ||
    response.status === "timeout" ||
    response.status === "cancelled" ||
    Boolean(response.error_message)
  ) {
    return null; // Dedicated failure/cancelled banner renders sanitized message
  }

  const { columns, rows, returned_row_count } = response;
  if (!columns || columns.length === 0 || !rows || rows.length === 0) {
    return returned_row_count > 0
      ? "Results computed successfully from analytical query."
      : "No matching records were found for this query.";
  }

  // 1. Single scalar metric result (1 row, 1 column)
  if (rows.length === 1 && columns.length === 1) {
    const col = columns[0];
    const val = rows[0][0];
    const colNameLower = col.name.toLowerCase().replace(/[_\s\-()]/g, "");
    const kind = inferMetricKind(col, [val]);
    const formatted =
      typeof val === "number"
        ? formatSemanticMetricValue(val, kind, { maxDecimals: 4 })
        : String(val);

    if (colNameLower === "count*" || colNameLower === "countstar" || colNameLower === "count") {
      return `The dataset contains ${formatted} records.`;
    }
    const label = formatDisplayHeader(col.name);
    return `${label}: ${formatted}`;
  }

  // 2. Correlation / relationship result (e.g. correlation + valid_pairs)
  if (columns.length === 2 && rows.length === 1) {
    const col0Lower = columns[0].name.toLowerCase();
    const col1Lower = columns[1].name.toLowerCase();
    if (col0Lower.includes("corr") || col1Lower.includes("corr")) {
      const rawCorr = col0Lower.includes("corr") ? rows[0][0] : rows[0][1];
      const pairsVal = Number(col0Lower.includes("corr") ? rows[0][1] : rows[0][0]) || 0;
      if (
        rawCorr === null ||
        rawCorr === undefined ||
        Number.isNaN(Number(rawCorr)) ||
        pairsVal < 2
      ) {
        return `Correlation is undefined due to insufficient paired observations or zero variance across ${pairsVal} valid non-null pairs.`;
      }
      const corrVal = Number(rawCorr);
      const sign = corrVal > 0 ? "positive" : corrVal < 0 ? "negative" : "no";
      const strength =
        Math.abs(corrVal) > 0.7 ? "strong" : Math.abs(corrVal) > 0.3 ? "moderate" : "weak";
      return `The Pearson correlation coefficient is ${corrVal.toFixed(4)}, indicating a ${strength} ${sign} linear relationship (calculated across ${pairsVal} valid non-null pairs). Note that correlation does not imply causation.`;
    }
  }

  // 2b. Normalized missing-value overview (column_name, missing_count, missing_percentage)
  if (
    columns.length === 3 &&
    columns[0].name === "column_name" &&
    columns[1].name === "missing_count" &&
    columns[2].name === "missing_percentage"
  ) {
    const affectedRows = rows.filter((r) => Number(r[1] ?? 0) > 0);
    const affectedCount = affectedRows.length;
    const totalMissing = affectedRows.reduce((acc, r) => acc + Number(r[1] ?? 0), 0);
    if (affectedCount === 0) {
      return "No columns contain missing values.";
    }
    const topCol = String(affectedRows[0][0] ?? "");
    const topPct = Number(affectedRows[0][2] ?? 0);
    const colPhrase = affectedCount === 1 ? "column contains" : "columns contain";
    const cellPhrase = totalMissing === 1 ? "cell" : "cells";
    return `${affectedCount} ${colPhrase} missing values, with ${totalMissing} missing ${cellPhrase} in total. ${topCol} has the highest missing-value percentage at ${topPct.toFixed(2)}%.`;
  }

  // 3. Grouped Categorical Comparison (2 columns: Dimension + Metric, ≥ 2 rows)
  if (columns.length === 2 && rows.length >= 2) {
    const dimCol = columns[0];
    const metricCol = columns[1];
    const metricKind = inferMetricKind(
      metricCol,
      rows.map((r) => r[1])
    );

    // Format metric values consistently
    const formatMetricVal = (v: unknown): string => {
      if (typeof v === "number") {
        return formatSemanticMetricValue(v, metricKind, { maxDecimals: 2 });
      }
      return String(v ?? "");
    };

    // Format dimension values nicely (e.g. pclass: 1 -> "Class 1")
    const formatDimVal = (dimName: string, val: unknown): string => {
      const dLower = dimName.toLowerCase();
      const sVal = String(val ?? "");
      if (dLower === "pclass" || dLower === "class" || dLower === "passenger_class") {
        if (sVal === "1") return "Class 1";
        if (sVal === "2") return "Class 2";
        if (sVal === "3") return "Class 3";
        return `Class ${sVal}`;
      }
      return sVal;
    };

    // Sort rows descending by metric value
    const sorted = [...rows].sort((a, b) => {
      const va = typeof a[1] === "number" ? a[1] : Number(a[1]) || 0;
      const vb = typeof b[1] === "number" ? b[1] : Number(b[1]) || 0;
      return vb - va;
    });

    const metricLabel = formatColumnLabel(metricCol.name);
    const isClassDim = dimCol.name.toLowerCase().includes("class");
    const entitySuffix = isClassDim ? " passengers" : "";

    if (sorted.length === 2) {
      const [top, second] = sorted;
      const topDim = formatDimVal(dimCol.name, top[0]);
      const secDim = formatDimVal(dimCol.name, second[0]);
      const topVal = formatMetricVal(top[1]);
      const secVal = formatMetricVal(second[1]);

      if (top[1] === second[1] || topVal === secVal) {
        return capitalizeSentence(
          `${topDim} and ${secDim} have approximately the same ${metricLabel.toLowerCase()} at ${topVal}.`
        );
      }
      return capitalizeSentence(
        `${topDim}${entitySuffix} had the higher ${metricLabel.toLowerCase()} at ${topVal}, compared to ${secDim} at ${secVal}.`
      );
    }

    if (sorted.length >= 3) {
      const top = sorted[0];
      const topDim = formatDimVal(dimCol.name, top[0]);
      const topVal = formatMetricVal(top[1]);

      // Check if top is tied (either exact value or identical at display precision)
      const secVal = formatMetricVal(sorted[1][1]);
      if (sorted[0][1] === sorted[1][1] || topVal === secVal) {
        const tiedDims = sorted
          .filter((r) => r[1] === top[1] || formatMetricVal(r[1]) === topVal)
          .map((r) => formatDimVal(dimCol.name, r[0]));
        return `${tiedDims.join(" and ")} tied for the highest ${metricLabel} at ${topVal}.`;
      }

      // Format remaining items
      const rest = sorted
        .slice(1)
        .map((r) => `${formatDimVal(dimCol.name, r[0])} at ${formatMetricVal(r[1])}`);
      let restPhrase = "";
      if (rest.length === 2) {
        restPhrase = `${rest[0]} and ${rest[1]}`;
      } else {
        restPhrase = `${rest.slice(0, -1).join(", ")}, and ${rest[rest.length - 1]}`;
      }

      return `${topDim}${entitySuffix} had the highest ${metricLabel} at ${topVal}, followed by ${restPhrase}.`;
    }
  }

  // Fallback to interpretation or cleaned non-technical summary
  const raw = response.interpretation?.summary || response.verification?.verified_explanation;
  if (
    raw &&
    !raw.startsWith("Returned row count") &&
    !raw.startsWith("Analysis returned") &&
    !raw.includes("Verified ")
  ) {
    return raw.replace(/\b(0\.\d{4,})\b/g, (match) => {
      const val = parseFloat(match);
      return val >= 0 && val <= 1 ? `${(val * 100).toFixed(2)}%` : match;
    });
  }

  const rowWord = returned_row_count === 1 ? "record" : "records";
  return `Results computed successfully for ${returned_row_count} ${rowWord}.`;
}

export function AnalysisResponseCard({ response, onClarify, onRetry }: AnalysisResponseCardProps) {
  // Determine default tab: show chart tab if data is chart-eligible, otherwise table
  const rec = useMemo(() => {
    if (!response.columns || !response.rows) return null;
    return recommendChart(
      response.columns,
      response.rows,
      response.returned_row_count,
      response.truncated ?? false,
      response.question
    );
  }, [response]);

  const [activeTab, setActiveTab] = useState<"visual" | "table">(
    rec?.isEligible ? "visual" : "table"
  );
  const [showEvidence, setShowEvidence] = useState(false);
  const [highlightCoords, setHighlightCoords] = useState<{ row: number; colName: string } | null>(
    null
  );

  const answer = buildHumanReadableInsight(response);

  const isUnsupported = Boolean(response.unsupported_reason) || response.status === "unsupported";
  const isClarification =
    response.status === "needs_clarification" ||
    Boolean(response.clarification?.needs_clarification);
  const isCancelled = response.status === "cancelled";
  const isFailed =
    !isUnsupported &&
    !isClarification &&
    !isCancelled &&
    (response.status === "failed" ||
      response.status === "validation_rejected" ||
      response.status === "timeout" ||
      Boolean(response.error_message));

  return (
    <div className="border rounded-2xl bg-card p-5 space-y-4 shadow-xs">
      {/* 1. Header with Status and Question */}
      <div className="flex items-start justify-between gap-3 border-b border-border pb-3.5">
        <div className="space-y-1.5">
          <div className="flex items-center gap-2">
            <span className="text-xs font-semibold uppercase tracking-wider text-muted-foreground">
              {isUnsupported
                ? "Request Notice"
                : isClarification
                  ? "Clarification Required"
                  : isCancelled
                    ? "Analysis Cancelled"
                    : isFailed
                      ? "Execution Notice"
                      : "Analytical Insight"}
            </span>
            {!isUnsupported &&
              !isClarification &&
              !isCancelled &&
              !isFailed &&
              response.verification?.status === "verified" && (
                <span className="flex items-center gap-1 text-xs px-2.5 py-0.5 rounded-full bg-emerald-500/10 text-emerald-600 dark:text-emerald-400 font-medium border border-emerald-500/20">
                  <CheckCircle2 className="h-3.5 w-3.5" /> Verified
                </span>
              )}
            {!isUnsupported &&
              !isClarification &&
              !isCancelled &&
              !isFailed &&
              response.verification?.status === "partially_verified" && (
                <span className="flex items-center gap-1 text-xs px-2.5 py-0.5 rounded-full bg-amber-500/10 text-amber-600 dark:text-amber-400 font-medium border border-amber-500/20">
                  <AlertTriangle className="h-3.5 w-3.5" /> Partially Verified
                </span>
              )}
            {!isUnsupported &&
              !isClarification &&
              !isCancelled &&
              !isFailed &&
              response.verification?.status === "insufficient_evidence" && (
                <span className="flex items-center gap-1 text-xs px-2.5 py-0.5 rounded-full bg-amber-500/10 text-amber-600 dark:text-amber-400 font-medium border border-amber-500/20">
                  <AlertTriangle className="h-3.5 w-3.5" /> Insufficient Evidence
                </span>
              )}
            {!isUnsupported &&
              !isClarification &&
              !isCancelled &&
              !isFailed &&
              (response.verification?.status === "contradicted" ||
                response.verification?.status === "invalid_reference" ||
                response.verification?.status === "unsupported" ||
                response.verification?.status === "unverified") && (
                <span className="flex items-center gap-1 text-xs px-2.5 py-0.5 rounded-full bg-rose-500/10 text-rose-600 dark:text-rose-400 font-medium border border-rose-500/20">
                  <ShieldAlert className="h-3.5 w-3.5" /> Not Verified
                </span>
              )}
            {isUnsupported && (
              <span className="text-xs px-2.5 py-0.5 rounded-full bg-muted text-muted-foreground font-medium">
                Unsupported
              </span>
            )}
            {isClarification && (
              <span className="text-xs px-2.5 py-0.5 rounded-full bg-blue-500/10 text-blue-600 dark:text-blue-400 font-medium border border-blue-500/20">
                Needs Clarification
              </span>
            )}
            {isFailed && (
              <span className="text-xs px-2.5 py-0.5 rounded-full bg-rose-500/10 text-rose-600 dark:text-rose-400 font-medium border border-rose-500/20">
                Failed
              </span>
            )}
          </div>
          <h3 className="text-base sm:text-lg font-semibold text-foreground leading-snug">
            {response.question}
          </h3>
          {(() => {
            const provLabel = formatProviderProvenanceLabel(response);
            return provLabel ? (
              <p className="text-[11px] text-muted-foreground pt-0.5">{provLabel}</p>
            ) : null;
          })()}
        </div>

        <button
          onClick={() => setShowEvidence(!showEvidence)}
          className={`flex items-center gap-1.5 text-xs font-medium px-3 py-1.5 rounded-lg border transition shrink-0 cursor-pointer ${
            showEvidence
              ? "bg-primary text-primary-foreground border-primary"
              : "bg-card hover:bg-muted text-foreground border-border"
          }`}
        >
          <span>Evidence</span>
          {showEvidence ? (
            <ChevronDown className="h-4 w-4" />
          ) : (
            <ChevronRight className="h-4 w-4" />
          )}
        </button>
      </div>

      {/* 2. Clarification Needed */}
      {isClarification && response.clarification && onClarify && (
        <ClarificationCard clarification={response.clarification} onSelectOption={onClarify} />
      )}

      {/* 3. Authoritative Verified Explanation (only for completed analyses, not unsupported/clarification) */}
      {!isUnsupported && !isClarification && answer && (
        <div className="text-[15px] text-foreground leading-relaxed bg-muted/20 p-4 rounded-xl border border-border/80">
          {answer}
        </div>
      )}

      {/* 4. Unsupported or Failure Notice */}
      {isUnsupported && (
        <div className="flex items-start gap-2.5 p-3.5 rounded-xl border border-amber-500/30 bg-amber-500/5 text-sm text-foreground">
          <AlertTriangle className="h-4 w-4 text-amber-500 shrink-0 mt-0.5" />
          <span>{response.unsupported_reason}</span>
        </div>
      )}

      {isCancelled && (
        <div className="flex items-center justify-between gap-2.5 p-3 rounded-xl border border-border bg-muted/30 text-xs text-muted-foreground">
          <span>This analysis was cancelled before completion.</span>
          {onRetry && (
            <button
              onClick={onRetry}
              className="inline-flex items-center gap-1 text-xs font-medium text-foreground hover:underline cursor-pointer"
            >
              <RotateCcw className="h-3 w-3" />
              <span>Retry</span>
            </button>
          )}
        </div>
      )}

      {isFailed && (
        <div className="space-y-2.5 p-3.5 rounded-xl border border-rose-500/30 bg-rose-500/5 text-xs text-rose-600 dark:text-rose-400">
          <div className="flex items-start gap-2.5">
            <ShieldAlert className="h-4 w-4 text-rose-500 shrink-0 mt-0.5" />
            <span>
              {response.error_message ||
                "Unable to complete this analysis. Please try again or rephrase your question."}
            </span>
          </div>
          {onRetry && (
            <div>
              <button
                onClick={onRetry}
                className="inline-flex items-center gap-1.5 text-xs font-medium px-3 py-1.5 rounded-lg border border-border bg-card hover:bg-muted text-foreground transition cursor-pointer"
              >
                <RotateCcw className="h-3.5 w-3.5" />
                <span>Retry analysis</span>
              </button>
            </div>
          )}
        </div>
      )}

      {/* 5. Result Viewers (Chart & Dynamic Table) */}
      {!isFailed && !isCancelled && response.rows && response.rows.length > 0 && (
        <div className="space-y-3 pt-2">
          {rec?.isEligible && (
            <div className="flex items-center gap-2 border-b pb-2">
              <button
                onClick={() => setActiveTab("visual")}
                className={`flex items-center gap-1.5 text-xs px-3 py-1 rounded-md transition font-medium cursor-pointer ${
                  activeTab === "visual"
                    ? "bg-accent text-foreground shadow-xs"
                    : "text-muted-foreground hover:text-foreground"
                }`}
              >
                <BarChart2 className="h-3.5 w-3.5" />
                <span>Chart</span>
              </button>
              <button
                onClick={() => setActiveTab("table")}
                className={`flex items-center gap-1.5 text-xs px-3 py-1 rounded-md transition font-medium cursor-pointer ${
                  activeTab === "table"
                    ? "bg-accent text-foreground shadow-xs"
                    : "text-muted-foreground hover:text-foreground"
                }`}
              >
                <TableIcon className="h-3.5 w-3.5" />
                <span>Table</span>
              </button>
            </div>
          )}

          {activeTab === "visual" && rec?.isEligible && (
            <ChartContainer
              columns={response.columns}
              rows={response.rows}
              returnedRowCount={response.returned_row_count}
              truncated={response.truncated}
              question={response.question}
            />
          )}

          {(activeTab === "table" || !rec?.isEligible) && (
            <ResultTable
              columns={response.columns}
              rows={response.rows}
              totalRowCount={response.total_row_count}
              datasetRowCount={response.dataset_row_count}
              truncated={response.truncated}
              highlightCoordinates={highlightCoords}
            />
          )}
        </div>
      )}

      {/* 6. Collapsible Evidence Inspection Drawer */}
      {showEvidence && (
        <div className="pt-3 border-t">
          <EvidencePanel
            evidence={response.evidence}
            verification={response.verification}
            executedSql={response.executed_sql}
            traceEvents={response.trace_events}
            onHighlightEvidence={(coords) => {
              setHighlightCoords(coords);
              setActiveTab("table");
            }}
          />
        </div>
      )}
    </div>
  );
}
