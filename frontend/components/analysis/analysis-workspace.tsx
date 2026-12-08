"use client";

import React, { useState, useEffect, useMemo, useRef } from "react";
import { useRouter } from "next/navigation";
import type { Dataset } from "../../lib/types";
import type {
  AnalysisQuotaStatus,
  WorkflowAnalysisResponse,
  AnalysisSessionSummary,
  AnalysisStatusResponse,
  StreamProgressEvent,
  ConversationTurn,
} from "../../lib/analysis-types";
import { api, ApiError } from "../../lib/api";
import { QuestionComposer } from "./question-composer";
import { QuotaIndicator, computeQuotaRestoreMs, formatCountdownDuration } from "./quota-indicator";
import { AnalysisResponseCard } from "./analysis-response-card";
import { WorkflowProgress } from "./workflow-progress";
import { AnalysisHistorySidebar } from "./analysis-history-sidebar";
import { generateSuggestedQuestions } from "../../lib/suggested-questions";
import {
  Database,
  PanelLeftClose,
  PanelLeftOpen,
  AlertCircle,
  RotateCcw,
  FileText,
  Cloud,
  Cpu,
  X,
} from "lucide-react";
import { cn } from "cn";
import {
  Select,
  SelectTrigger,
  SelectValue,
  SelectPortal,
  SelectPositioner,
  SelectPopup,
  SelectItem,
} from "../ui/select";

function mapErrorToUserFriendlyMessage(status: number, message: string): string {
  if (status === 401) {
    return "Your session has expired. Please sign in again.";
  }
  if (status === 404) {
    return "This dataset is no longer available for analysis.";
  }
  if (status === 429) {
    return "The analysis service is busy. Please try again shortly.";
  }
  if (status >= 500) {
    return "Unable to complete this analysis. Please try again.";
  }
  if (message.toLowerCase().includes("network") || message.toLowerCase().includes("connection")) {
    return "The connection to the analysis service was interrupted. Please try again.";
  }
  return message || "Unable to complete this analysis. Please try again.";
}

function formatCapacityRetryText(retryAt?: string | null): string | null {
  if (!retryAt) return null;
  const parsed = new Date(retryAt);
  if (Number.isNaN(parsed.getTime())) return null;
  const diffMs = parsed.getTime() - Date.now();
  if (diffMs > 0 && diffMs < 60 * 60 * 1000) {
    return `Estimated availability in about ${formatCountdownDuration(diffMs)}.`;
  }
  return `Estimated availability around ${parsed.toLocaleTimeString([], {
    hour: "2-digit",
    minute: "2-digit",
  })}.`;
}

interface SharedCapacityNotice {
  message: string;
  retryAt?: string | null;
  userQuotaCharged: boolean;
}

interface AnalysisWorkspaceProps {
  initialDatasets: Dataset[];
  selectedDatasetId?: string | null;
  initialSessionId?: string | null;
}

export function AnalysisWorkspace({
  initialDatasets,
  selectedDatasetId: defaultDatasetId,
  initialSessionId,
}: AnalysisWorkspaceProps) {
  const router = useRouter();
  const [datasets] = useState<Dataset[]>(initialDatasets);
  const [activeDatasetId, setActiveDatasetId] = useState<string>(
    defaultDatasetId || (initialDatasets.find((d) => d.status === "ready")?.id ?? "")
  );

  const [sessions, setSessions] = useState<AnalysisSessionSummary[]>([]);
  const [activeSessionId, setActiveSessionId] = useState<string | null>(initialSessionId || null);
  const activeSessionIdRef = useRef<string | null>(initialSessionId || null);
  const [isCreatingReport, setIsCreatingReport] = useState(false);
  const [turns, setTurns] = useState<ConversationTurn[]>([]);
  const [providerStatus, setProviderStatus] = useState<AnalysisStatusResponse | null>(null);
  const [quotaStatus, setQuotaStatus] = useState<AnalysisQuotaStatus | null>(null);
  const [quotaFetchedAtMs, setQuotaFetchedAtMs] = useState<number | undefined>(undefined);
  const [quotaLoading, setQuotaLoading] = useState<boolean>(true);
  const [quotaError, setQuotaError] = useState<boolean>(false);
  const [isRunning, setIsRunning] = useState<boolean>(false);
  const [currentProgressEvent, setCurrentProgressEvent] = useState<StreamProgressEvent | null>(
    null
  );
  const [activeTurnId, setActiveTurnId] = useState<string | null>(null);
  const [showHistory, setShowHistory] = useState<boolean>(true);
  const [showMobileHistory, setShowMobileHistory] = useState<boolean>(false);

  useEffect(() => {
    if (!showMobileHistory) return;
    const handleKeyDown = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        setShowMobileHistory(false);
      }
    };
    window.addEventListener("keydown", handleKeyDown);
    return () => window.removeEventListener("keydown", handleKeyDown);
  }, [showMobileHistory]);
  const [generalError, setGeneralError] = useState<string | null>(null);
  const [sharedCapacityNotice, setSharedCapacityNotice] = useState<SharedCapacityNotice | null>(
    null
  );

  const activeDataset = useMemo(() => {
    return datasets.find((d) => d.id === activeDatasetId);
  }, [datasets, activeDatasetId]);

  const refreshProviderStatus = React.useCallback(async () => {
    const probe = api.getAnalysisStatus?.();
    if (!probe) {
      return;
    }
    try {
      const res = await probe;
      if (res && typeof res.provider === "string") {
        setProviderStatus(res);
      }
    } catch {
      // Non-blocking status probe
    }
  }, []);

  useEffect(() => {
    let active = true;
    const probe = api.getAnalysisStatus?.();
    if (!probe) {
      return;
    }
    probe
      .then((res) => {
        if (active && res && typeof res.provider === "string") {
          setProviderStatus(res);
        }
      })
      .catch(() => {
        // Non-blocking status probe
      });
    return () => {
      active = false;
    };
  }, []);

  const suggestedQuestions = useMemo(() => {
    const submittedQuestions = turns
      .map((t) => t.question)
      .filter((q): q is string => typeof q === "string");
    return generateSuggestedQuestions(
      activeDataset?.schema_json,
      activeDataset?.name,
      submittedQuestions
    );
  }, [activeDataset, turns]);

  const activeRequestIdRef = useRef<string | null>(null);
  const abortControllerRef = useRef<AbortController | null>(null);
  const idempotencyKeysRef = useRef<Map<string, string>>(new Map());

  const refreshQuota = React.useCallback(async () => {
    const fetcher = api.getAnalysisQuota;
    if (!fetcher) {
      setQuotaLoading(false);
      return;
    }
    try {
      setQuotaError(false);
      const q = await fetcher();
      setQuotaStatus(q);
      setQuotaFetchedAtMs(Date.now());
    } catch {
      setQuotaError(true);
    } finally {
      setQuotaLoading(false);
    }
  }, []);

  useEffect(() => {
    let active = true;
    const fetcher = api.getAnalysisQuota;
    if (fetcher) {
      fetcher()
        .then((q) => {
          if (active) {
            setQuotaStatus(q);
            setQuotaFetchedAtMs(Date.now());
            setQuotaError(false);
          }
        })
        .catch(() => {
          if (active) {
            setQuotaError(true);
          }
        })
        .finally(() => {
          if (active) {
            setQuotaLoading(false);
          }
        });
    } else {
      Promise.resolve().then(() => {
        if (active) setQuotaLoading(false);
      });
    }
    const handleFocus = () => {
      void refreshQuota();
    };
    window.addEventListener("focus", handleFocus);
    return () => {
      active = false;
      window.removeEventListener("focus", handleFocus);
    };
  }, [refreshQuota]);

  // Load sessions for active dataset
  const loadSessions = React.useCallback(async () => {
    try {
      const res = await api.listAnalysisSessions(activeDatasetId || undefined);
      setSessions(res.items);
    } catch {
      // Non-blocking history load
    }
  }, [activeDatasetId]);

  useEffect(() => {
    let ignore = false;
    async function fetchSessions() {
      try {
        const res = await api.listAnalysisSessions(activeDatasetId || undefined);
        if (!ignore) {
          setSessions(res.items);
        }
      } catch {
        // Non-blocking
      }
    }
    if (activeDatasetId) {
      fetchSessions();
    }
    return () => {
      ignore = true;
    };
  }, [activeDatasetId]);

  // Load historical session runs
  const handleSelectSession = React.useCallback(
    async (sessionId: string) => {
      try {
        setIsRunning(false);
        setGeneralError(null);
        setCurrentProgressEvent(null);
        setActiveTurnId(null);
        const session = await api.getAnalysisSession(sessionId);
        activeSessionIdRef.current = session.id;
        setActiveSessionId(session.id);
        if (typeof window !== "undefined") {
          const url = new URL(window.location.href);
          url.searchParams.set("session_id", session.id);
          window.history.replaceState({}, "", url.toString());
        }
        if (session.dataset_id !== activeDatasetId) {
          setActiveDatasetId(session.dataset_id);
        }

        // Reconstruct ConversationTurn array from saved runs
        const reconstructed: ConversationTurn[] = session.runs.map((r) => {
          const resp: WorkflowAnalysisResponse = {
            request_id: r.request_id,
            dataset_id: session.dataset_id,
            session_id: session.id,
            status: r.status,
            question: r.question,
            intent: r.intent,
            executed_sql: r.executed_sql,
            columns: r.columns,
            rows: r.rows,
            returned_row_count: r.returned_row_count,
            dataset_row_count: r.dataset_row_count,
            total_row_count: r.total_row_count,
            truncated: r.truncated,
            unsupported_reason: r.unsupported_reason,
            error_message: r.error_message,
            evidence: r.evidence,
            verification: r.verification,
            clarification: r.clarification,
            trace_events: [],
            total_llm_calls: 0,
            correction_attempts: 0,
            total_duration_ms: 0,
          };
          return {
            id: r.request_id || r.id,
            question: r.question,
            status: r.status === "failed" ? "failed" : "completed",
            response: resp,
            errorMessage: r.error_message,
          };
        });
        setTurns(reconstructed);
      } catch (e: unknown) {
        setGeneralError(e instanceof Error ? e.message : "Failed to load session history.");
      }
    },
    [activeDatasetId]
  );

  // If initialSessionId is provided (e.g. from URL / browser refresh), load that session
  useEffect(() => {
    let ignore = false;
    async function loadInitialSession() {
      if (!initialSessionId) return;
      try {
        const session = await api.getAnalysisSession(initialSessionId);
        if (ignore) return;
        activeSessionIdRef.current = session.id;
        setActiveSessionId(session.id);
        if (session.dataset_id !== activeDatasetId) {
          setActiveDatasetId(session.dataset_id);
        }
        const reconstructed: ConversationTurn[] = session.runs.map((r) => {
          const resp: WorkflowAnalysisResponse = {
            request_id: r.request_id,
            dataset_id: session.dataset_id,
            session_id: session.id,
            status: r.status,
            question: r.question,
            intent: r.intent,
            executed_sql: r.executed_sql,
            columns: r.columns,
            rows: r.rows,
            returned_row_count: r.returned_row_count,
            dataset_row_count: r.dataset_row_count,
            total_row_count: r.total_row_count,
            truncated: r.truncated,
            unsupported_reason: r.unsupported_reason,
            error_message: r.error_message,
            evidence: r.evidence,
            verification: r.verification,
            clarification: r.clarification,
            trace_events: [],
            total_llm_calls: 0,
            correction_attempts: 0,
            total_duration_ms: 0,
          };
          return {
            id: r.request_id || r.id,
            question: r.question,
            status: r.status === "failed" ? "failed" : "completed",
            response: resp,
            errorMessage: r.error_message,
          };
        });
        setTurns(reconstructed);
      } catch (e: unknown) {
        if (!ignore) {
          setGeneralError(e instanceof Error ? e.message : "Failed to load session history.");
        }
      }
    }
    void loadInitialSession();
    return () => {
      ignore = true;
    };
  }, [initialSessionId, activeDatasetId]);

  const handleNewSession = () => {
    activeSessionIdRef.current = null;
    setActiveSessionId(null);
    setTurns([]);
    setCurrentProgressEvent(null);
    setActiveTurnId(null);
    setGeneralError(null);
    if (typeof window !== "undefined") {
      const url = new URL(window.location.href);
      url.searchParams.delete("session_id");
      window.history.replaceState({}, "", url.toString());
    }
  };

  const handleRenameSession = async (sessionId: string, title: string) => {
    try {
      await api.updateAnalysisSession(sessionId, title);
      loadSessions();
    } catch {
      // Ignored
    }
  };

  const handleDeleteSession = async (sessionId: string) => {
    try {
      // If the session being deleted is currently active and running, abort active request
      if (activeSessionId === sessionId) {
        if (abortControllerRef.current) {
          abortControllerRef.current.abort();
        }
        setIsRunning(false);
      }
      await api.deleteAnalysisSession(sessionId);
      if (activeSessionId === sessionId) {
        handleNewSession();
      }
      await loadSessions();
      setGeneralError(null);
      return true;
    } catch (err: unknown) {
      const msg = err instanceof Error ? err.message : "Failed to delete analysis session.";
      setGeneralError(msg);
      return false;
    }
  };

  // Submit analytical question via SSE Streaming with optimistic user message
  const handleSubmitQuestion = React.useCallback(
    async (question: string, retryTurnId?: string): Promise<boolean> => {
      if (!activeDatasetId) {
        setGeneralError("Please select a ready dataset before submitting questions.");
        return false;
      }

      if (quotaStatus?.enabled && quotaStatus.remaining <= 0) {
        return false;
      }

      const turnId = retryTurnId || `turn_${Date.now()}`;
      let idempotencyKey = idempotencyKeysRef.current.get(turnId);
      if (!idempotencyKey) {
        idempotencyKey =
          typeof crypto !== "undefined" && typeof crypto.randomUUID === "function"
            ? crypto.randomUUID()
            : `req_${Date.now()}_${Math.random().toString(36).slice(2, 10)}`;
        idempotencyKeysRef.current.set(turnId, idempotencyKey);
      }
      const startTime = Date.now();

      if (retryTurnId) {
        setTurns((prev) =>
          prev.map((t) =>
            t.id === retryTurnId
              ? { ...t, status: "processing", errorMessage: null, startedAt: startTime }
              : t
          )
        );
      } else {
        const newTurn: ConversationTurn = {
          id: turnId,
          question,
          status: "processing",
          startedAt: startTime,
        };
        setTurns((prev) => [...prev, newTurn]);
      }

      setIsRunning(true);
      setActiveTurnId(turnId);
      setGeneralError(null);
      setCurrentProgressEvent({
        request_id: "init",
        seq: 0,
        event_type: "accepted",
        stage: "supervisor",
        stage_name: "Submitting analytical question to workflow...",
        status: "queued",
        timestamp: new Date().toISOString(),
        elapsed_ms: 0,
      });

      const abortController = new AbortController();
      abortControllerRef.current = abortController;
      let quotaUpdatedFromError = false;
      let rejectedPreDispatchCapacity = false;
      let handledTerminalError = false;

      try {
        // Fetch authenticated SSE stream
        const response = await fetch(`/api/v1/datasets/${activeDatasetId}/analysis/stream`, {
          method: "POST",
          headers: {
            "Content-Type": "application/json",
            "X-Idempotency-Key": idempotencyKey,
          },
          credentials: "include",
          signal: abortController.signal,
          body: JSON.stringify({
            question,
            session_id: activeSessionIdRef.current || activeSessionId || undefined,
            idempotency_key: idempotencyKey,
          }),
        });

        if (!response.ok) {
          const errJson = await response.json().catch(() => ({}));
          const detailObj =
            errJson?.detail && typeof errJson.detail === "object" ? errJson.detail : null;
          if (response.status === 429 && detailObj?.code === "ANALYSIS_QUOTA_EXCEEDED") {
            if (detailObj.quota) {
              setQuotaStatus(detailObj.quota as AnalysisQuotaStatus);
              setQuotaFetchedAtMs(Date.now());
              quotaUpdatedFromError = true;
            } else {
              void refreshQuota();
            }
            if (!retryTurnId) {
              setTurns((prev) => prev.filter((t) => t.id !== turnId));
              idempotencyKeysRef.current.delete(turnId);
            }
            return false;
          }
          if (
            response.status === 503 &&
            (detailObj?.code === "AI_CAPACITY_UNAVAILABLE" ||
              detailObj?.code === "AI_BUDGET_EXHAUSTED")
          ) {
            const userQuotaCharged = Boolean(detailObj.user_quota_charged);
            setSharedCapacityNotice({
              message:
                typeof detailObj.message === "string" && detailObj.message
                  ? detailObj.message
                  : "Shared AI capacity is currently limited.",
              retryAt: typeof detailObj.retry_at === "string" ? detailObj.retry_at : null,
              userQuotaCharged,
            });
            if (!retryTurnId && !userQuotaCharged) {
              setTurns((prev) => prev.filter((t) => t.id !== turnId));
              idempotencyKeysRef.current.delete(turnId);
            } else {
              setTurns((prev) =>
                prev.map((t) =>
                  t.id === turnId
                    ? {
                        ...t,
                        status: "failed",
                        errorMessage:
                          "Shared AI capacity is temporarily unavailable. Please try again later.",
                      }
                    : t
                )
              );
            }
            void refreshProviderStatus();
            void refreshQuota();
            quotaUpdatedFromError = true;
            return !userQuotaCharged && !retryTurnId ? false : true;
          }
          const detailMsg =
            typeof errJson?.detail === "string"
              ? errJson.detail
              : detailObj?.message || `Server error ${response.status}`;
          const userMsg = mapErrorToUserFriendlyMessage(response.status, detailMsg);
          throw new ApiError(
            userMsg,
            response.status,
            undefined,
            detailObj?.code,
            undefined,
            typeof detailObj?.retry_at === "string" ? detailObj.retry_at : null,
            typeof detailObj?.user_quota_charged === "boolean"
              ? detailObj.user_quota_charged
              : undefined
          );
        }

        if (!response.body) {
          throw new Error("No readable response stream received.");
        }

        const reader = response.body.getReader();
        const decoder = new TextDecoder("utf-8");
        let buffer = "";
        let receivedResult: WorkflowAnalysisResponse | null = null;

        while (true) {
          const { value, done } = await reader.read();
          if (done) break;

          buffer += decoder.decode(value, { stream: true });
          const lines = buffer.split("\n\n");
          buffer = lines.pop() || "";

          for (const line of lines) {
            const trimmed = line.trim();
            if (trimmed.startsWith("data:")) {
              const jsonStr = trimmed.replace(/^data:\s*/, "");
              try {
                const event: StreamProgressEvent = JSON.parse(jsonStr);
                activeRequestIdRef.current = event.request_id;
                setCurrentProgressEvent(event);

                if (
                  event.session_id &&
                  (!activeSessionIdRef.current || activeSessionIdRef.current !== event.session_id)
                ) {
                  activeSessionIdRef.current = event.session_id;
                  setActiveSessionId(event.session_id);
                  // Update URL with session_id without full page reload
                  if (typeof window !== "undefined") {
                    const url = new URL(window.location.href);
                    url.searchParams.set("session_id", event.session_id);
                    window.history.replaceState({}, "", url.toString());
                  }
                }

                if (event.event_type === "result" && event.result) {
                  receivedResult = event.result;
                  setSharedCapacityNotice(null);
                  if (event.result.session_id) {
                    activeSessionIdRef.current = event.result.session_id;
                    setActiveSessionId(event.result.session_id);
                  }
                  setTurns((prev) =>
                    prev.map((t) =>
                      t.id === turnId
                        ? {
                            ...t,
                            status: "completed",
                            response: event.result!,
                            errorMessage: null,
                          }
                        : t
                    )
                  );
                  loadSessions();
                  void refreshProviderStatus();
                } else if (event.event_type === "cancelled") {
                  handledTerminalError = true;
                  setTurns((prev) =>
                    prev.map((t) =>
                      t.id === turnId
                        ? { ...t, status: "cancelled", errorMessage: "Analysis cancelled by user." }
                        : t
                    )
                  );
                } else if (event.event_type === "error") {
                  handledTerminalError = true;
                  const isCapacityError =
                    event.status === "capacity_limited" ||
                    event.payload?.code === "AI_CAPACITY_UNAVAILABLE";
                  if (isCapacityError) {
                    const userQuotaCharged = Boolean(event.payload?.user_quota_charged);
                    const retryAt =
                      typeof event.payload?.retry_at === "string" ? event.payload.retry_at : null;
                    const msg =
                      typeof event.payload?.detail === "string" && event.payload.detail
                        ? event.payload.detail
                        : "Shared AI capacity is temporarily unavailable. Please try again later.";
                    setSharedCapacityNotice({
                      message: msg,
                      retryAt,
                      userQuotaCharged,
                    });
                    if (!userQuotaCharged && !retryTurnId) {
                      rejectedPreDispatchCapacity = true;
                      setTurns((prev) => prev.filter((t) => t.id !== turnId));
                      idempotencyKeysRef.current.delete(turnId);
                    } else {
                      setTurns((prev) =>
                        prev.map((t) =>
                          t.id === turnId ? { ...t, status: "failed", errorMessage: msg } : t
                        )
                      );
                    }
                    void refreshProviderStatus();
                  } else {
                    const msg =
                      (event.payload?.detail as string) || "Workflow encountered an error.";
                    setTurns((prev) =>
                      prev.map((t) =>
                        t.id === turnId ? { ...t, status: "failed", errorMessage: msg } : t
                      )
                    );
                  }
                }
              } catch {
                // Parse error
              }
            }
          }
        }

        // If stream ended without error and without receiving result (unexpected termination)
        if (!receivedResult && !handledTerminalError) {
          setTurns((prev) =>
            prev.map((t) => {
              if (t.id === turnId && t.status === "processing") {
                return {
                  ...t,
                  status: "failed",
                  errorMessage: "The connection was interrupted before the analysis completed.",
                };
              }
              return t;
            })
          );
        }
      } catch (err: unknown) {
        if (err instanceof Error && err.name === "AbortError") {
          setTurns((prev) =>
            prev.map((t) =>
              t.id === turnId
                ? { ...t, status: "cancelled", errorMessage: "Analysis cancelled by user." }
                : t
            )
          );
        } else {
          const errorMsg =
            err instanceof ApiError
              ? err.message
              : err instanceof Error
                ? mapErrorToUserFriendlyMessage(0, err.message)
                : "Unable to complete this analysis. Please try again.";
          setTurns((prev) =>
            prev.map((t) =>
              t.id === turnId ? { ...t, status: "failed", errorMessage: errorMsg } : t
            )
          );
        }
      } finally {
        setIsRunning(false);
        setCurrentProgressEvent(null);
        setActiveTurnId(null);
        activeRequestIdRef.current = null;
        abortControllerRef.current = null;
        if (!quotaUpdatedFromError) {
          void refreshQuota();
        }
      }
      return !rejectedPreDispatchCapacity;
    },
    [
      activeDatasetId,
      activeSessionId,
      loadSessions,
      quotaStatus,
      refreshProviderStatus,
      refreshQuota,
    ]
  );

  const handleCancel = async () => {
    if (activeRequestIdRef.current && activeDatasetId) {
      try {
        await api.cancelAnalysis(activeDatasetId, activeRequestIdRef.current);
      } catch {
        // Ignored
      }
    }
    if (abortControllerRef.current) {
      abortControllerRef.current.abort();
    }
    if (activeTurnId) {
      setTurns((prev) =>
        prev.map((t) =>
          t.id === activeTurnId
            ? { ...t, status: "cancelled", errorMessage: "Analysis cancelled by user." }
            : t
        )
      );
    }
    setIsRunning(false);
    setCurrentProgressEvent(null);
    setActiveTurnId(null);
    activeRequestIdRef.current = null;
    abortControllerRef.current = null;
  };

  const handleCreateReport = async () => {
    if (!activeSessionId) return;
    try {
      setIsCreatingReport(true);
      const report = await api.createReport({
        analysis_session_id: activeSessionId,
      });
      router.push(`/reports/${report.id}`);
    } catch {
      setGeneralError("Unable to create report from this session. Please try again.");
    } finally {
      setIsCreatingReport(false);
    }
  };

  return (
    <div className="relative flex h-full min-w-0 overflow-hidden bg-background">
      {/* Desktop Left Sidebar: Analysis Sessions & History */}
      {showHistory && (
        <aside className="hidden lg:block w-64 xl:w-72 border-r p-4 bg-muted/10 shrink-0">
          <AnalysisHistorySidebar
            sessions={sessions}
            currentSessionId={activeSessionId}
            onSelectSession={handleSelectSession}
            onNewSession={handleNewSession}
            onRenameSession={handleRenameSession}
            onDeleteSession={handleDeleteSession}
          />
        </aside>
      )}

      {/* Mobile & Tablet History Drawer */}
      {showMobileHistory && (
        <div
          className="fixed inset-0 z-[60] flex lg:hidden"
          role="dialog"
          aria-modal="true"
          aria-label="Analysis history"
        >
          <div
            className="fixed inset-0 bg-background/80 backdrop-blur-xs"
            onClick={() => setShowMobileHistory(false)}
          />
          <aside className="relative z-50 flex h-full w-72 max-w-[85vw] flex-col border-r border-border bg-card p-4 shadow-lg">
            <div className="mb-2 flex items-center justify-between">
              <span className="text-xs font-semibold uppercase tracking-wider text-muted-foreground">
                Session History
              </span>
              <button
                type="button"
                onClick={() => setShowMobileHistory(false)}
                aria-label="Close history drawer"
                className="inline-flex h-8 w-8 items-center justify-center rounded-md border border-border text-muted-foreground hover:bg-muted hover:text-foreground cursor-pointer"
              >
                <X className="h-4 w-4" aria-hidden="true" />
              </button>
            </div>
            <div className="min-h-0 flex-1 overflow-y-auto">
              <AnalysisHistorySidebar
                sessions={sessions}
                currentSessionId={activeSessionId}
                onSelectSession={(id) => {
                  handleSelectSession(id);
                  setShowMobileHistory(false);
                }}
                onNewSession={() => {
                  handleNewSession();
                  setShowMobileHistory(false);
                }}
                onRenameSession={handleRenameSession}
                onDeleteSession={handleDeleteSession}
              />
            </div>
          </aside>
        </div>
      )}

      {/* Main Workspace */}
      <main className="flex-1 min-w-0 flex flex-col h-full min-h-0 overflow-hidden">
        {/* Workspace Top Header */}
        <header className="border-b px-3 py-2.5 sm:px-6 sm:py-3 flex flex-wrap items-center justify-between gap-2 sm:gap-3 bg-card/50 shrink-0">
          <div className="flex min-w-0 w-full sm:w-auto items-center gap-2 sm:gap-3">
            <button
              type="button"
              onClick={() => setShowHistory(!showHistory)}
              className="p-2 rounded-lg border hover:bg-muted text-muted-foreground transition hidden lg:flex items-center cursor-pointer shrink-0"
              title={showHistory ? "Collapse history" : "Expand history"}
              aria-label={showHistory ? "Collapse history" : "Expand history"}
              aria-expanded={showHistory}
            >
              {showHistory ? (
                <PanelLeftClose className="h-4 w-4" />
              ) : (
                <PanelLeftOpen className="h-4 w-4" />
              )}
            </button>
            <button
              type="button"
              onClick={() => setShowMobileHistory(true)}
              className="p-2 rounded-lg border hover:bg-muted text-muted-foreground transition flex lg:hidden items-center cursor-pointer shrink-0"
              title="Open session history"
              aria-label="Open session history"
              aria-expanded={showMobileHistory}
            >
              <PanelLeftOpen className="h-4 w-4" />
            </button>

            <div className="flex min-w-0 flex-1 sm:flex-initial items-center gap-2">
              <Select
                value={activeDatasetId}
                onValueChange={(val: string | null) => {
                  if (val && val !== activeDatasetId) {
                    setActiveDatasetId(val);
                    handleNewSession();
                  }
                }}
              >
                <SelectTrigger className="h-9 w-full min-w-0 sm:w-auto sm:min-w-[200px] max-w-full sm:max-w-[300px] font-medium text-sm">
                  <Database className="h-4 w-4 text-primary shrink-0" />
                  <SelectValue
                    placeholder="Select dataset..."
                    className="truncate text-left font-medium"
                  >
                    {activeDataset?.name || "Select dataset..."}
                  </SelectValue>
                </SelectTrigger>
                <SelectPortal>
                  <SelectPositioner>
                    <SelectPopup className="min-w-[280px]">
                      {datasets.map((d) => (
                        <SelectItem key={d.id} value={d.id} disabled={d.status !== "ready"}>
                          <div className="flex flex-col gap-0.5">
                            <span className="font-medium text-sm text-foreground">{d.name}</span>
                            <span className="text-xs text-muted-foreground">
                              {d.status === "ready"
                                ? `${d.row_count?.toLocaleString() ?? 0} rows · ${d.column_count ?? 0} columns`
                                : `Status: ${d.status}`}
                            </span>
                          </div>
                        </SelectItem>
                      ))}
                    </SelectPopup>
                  </SelectPositioner>
                </SelectPortal>
              </Select>
            </div>
          </div>

          {activeDataset && (
            <div className="flex flex-wrap items-center gap-2 sm:gap-3 min-w-0">
              <QuotaIndicator
                quota={quotaStatus}
                fetchedAtMs={quotaFetchedAtMs}
                loading={quotaLoading}
                error={quotaError}
                onRetry={() => void refreshQuota()}
                onCountdownElapsed={() => void refreshQuota()}
              />
              {providerStatus && (
                <div
                  className={cn(
                    "inline-flex max-w-[200px] sm:max-w-none items-center gap-1.5 px-2 sm:px-2.5 py-1 rounded-md border text-[11px] font-medium whitespace-nowrap shrink-0",
                    providerStatus.analysis_available
                      ? providerStatus.processing_mode === "cloud"
                        ? "border-sky-500/30 bg-sky-500/10 text-sky-700 dark:text-sky-300"
                        : "border-border bg-muted/50 text-muted-foreground"
                      : "border-amber-500/40 bg-amber-500/10 text-amber-700 dark:text-amber-300"
                  )}
                  title={
                    providerStatus.routing_mode === "automatic"
                      ? "AnalytIQ uses Google Gemini as its primary AI provider and may automatically use Groq when the primary provider is temporarily unavailable. Schema and question context are sent to the active cloud provider; calculations run locally in DuckDB."
                      : providerStatus.processing_mode === "cloud"
                        ? `Cloud-assisted planning via ${providerStatus.provider} (${providerStatus.model}). Schema and question context are sent to ${
                            providerStatus.provider === "groq"
                              ? "Groq"
                              : providerStatus.provider === "gemini"
                                ? "Google"
                                : "an external cloud provider"
                          }; calculations run locally in DuckDB.`
                        : `Local AI planning via ${providerStatus.provider} (${providerStatus.model}).`
                  }
                >
                  {providerStatus.processing_mode === "cloud" ? (
                    <Cloud className="h-3 w-3 shrink-0" />
                  ) : (
                    <Cpu className="h-3 w-3 shrink-0" />
                  )}
                  <span className="truncate">
                    {providerStatus.routing_mode === "automatic"
                      ? !providerStatus.analysis_available
                        ? providerStatus.availability === "capacity_limited"
                          ? "Cloud AI · Capacity limited"
                          : "Cloud AI · Unavailable"
                        : providerStatus.availability === "degraded"
                          ? `Cloud AI · Backup (${
                              providerStatus.fallback?.provider === "groq"
                                ? "Groq"
                                : providerStatus.fallback?.provider || "Backup"
                            })`
                          : "Cloud AI · Automatic"
                      : !providerStatus.analysis_available &&
                          providerStatus.availability === "capacity_limited"
                        ? `${
                            providerStatus.processing_mode === "cloud" ? "Cloud AI" : "Local AI"
                          } · Capacity limited`
                        : `${
                            providerStatus.processing_mode === "cloud" ? "Cloud AI" : "Local AI"
                          } · ${providerStatus.model}`}
                  </span>
                </div>
              )}
              <div className="hidden sm:flex text-[13px] text-muted-foreground items-center gap-2 whitespace-nowrap shrink-0">
                <span>{activeDataset.row_count?.toLocaleString() ?? 0} rows</span>
                <span>·</span>
                <span>{activeDataset.column_count ?? 0} columns</span>
              </div>
              {turns.length > 0 && activeSessionId && (
                <button
                  onClick={handleCreateReport}
                  disabled={isCreatingReport}
                  className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg border border-border bg-card text-xs font-semibold text-foreground hover:bg-muted transition cursor-pointer shadow-2xs whitespace-nowrap shrink-0"
                  title="Generate a verified report from this session"
                >
                  <FileText className="h-3.5 w-3.5 text-primary shrink-0" />
                  <span>{isCreatingReport ? "Generating..." : "Create Report"}</span>
                </button>
              )}
            </div>
          )}
        </header>

        {/* Conversation Feed */}
        <div
          className={cn(
            "flex-1 min-h-0 overflow-y-auto p-3 sm:p-6",
            turns.length === 0 && !isRunning
              ? "flex flex-col justify-center items-center pb-8 sm:pb-12"
              : "space-y-4 sm:space-y-6"
          )}
        >
          {generalError && (
            <div className="w-full max-w-2xl mx-auto p-4 mb-4 rounded-xl border border-rose-500/30 bg-rose-500/10 text-xs text-rose-500 flex items-center justify-between gap-2">
              <div className="flex items-center gap-2">
                <AlertCircle className="h-4 w-4 shrink-0" />
                <span>{generalError}</span>
              </div>
              <button
                onClick={() => setGeneralError(null)}
                className="p-1 hover:text-foreground text-rose-400 cursor-pointer"
              >
                Dismiss
              </button>
            </div>
          )}

          {turns.length === 0 && !isRunning && (
            <div className="w-full max-w-2xl mx-auto text-center space-y-6">
              <div className="h-14 w-14 rounded-2xl bg-primary/10 text-primary flex items-center justify-center mx-auto mb-2 shadow-2xs">
                <Database className="h-7 w-7" />
              </div>
              <div className="space-y-2">
                <h2 className="text-2xl font-semibold tracking-tight text-foreground">
                  What would you like to explore?
                </h2>
                <p className="text-[15px] text-muted-foreground leading-relaxed max-w-lg mx-auto">
                  {activeDataset
                    ? `Ask questions about ${activeDataset.name}, explore your data, and discover insights backed by evidence.`
                    : "Select an uploaded dataset to begin exploring insights backed by deterministic evidence."}
                </p>
              </div>

              {suggestedQuestions.length > 0 && (
                <div className="pt-2 text-left space-y-3">
                  <h3 className="text-sm font-medium text-foreground/80">Suggested questions</h3>
                  <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
                    {suggestedQuestions.map((q, idx) => (
                      <button
                        key={idx}
                        onClick={() => handleSubmitQuestion(q)}
                        className="text-left text-sm p-3.5 min-h-[52px] rounded-xl border border-border bg-card hover:bg-muted/50 hover:border-primary/40 focus-visible:ring-2 focus-visible:ring-ring transition-all text-card-foreground shadow-2xs group flex items-start justify-between gap-2.5 cursor-pointer"
                      >
                        <span className="line-clamp-2 leading-relaxed font-normal">{q}</span>
                        <span className="text-primary opacity-0 group-hover:opacity-100 transition-opacity text-base shrink-0 mt-0.5">
                          &rarr;
                        </span>
                      </button>
                    ))}
                  </div>
                </div>
              )}
            </div>
          )}

          {/* Conversation turns */}
          {turns.map((turn) => (
            <div key={turn.id} className="space-y-4 max-w-4xl mx-auto min-w-0">
              {/* User question bubble */}
              <div className="flex justify-end">
                <div className="max-w-[90%] sm:max-w-[75%] rounded-2xl bg-primary text-primary-foreground px-4 py-3 text-[15px] leading-relaxed shadow-2xs font-normal break-words">
                  {turn.question}
                </div>
              </div>

              {/* Turn states */}
              {turn.status === "processing" && (
                <WorkflowProgress currentEvent={currentProgressEvent} startedAt={turn.startedAt} />
              )}

              {turn.status === "completed" && turn.response && (
                <AnalysisResponseCard
                  response={turn.response}
                  onClarify={(opt) => handleSubmitQuestion(opt)}
                  onRetry={() => handleSubmitQuestion(turn.question, turn.id)}
                />
              )}

              {turn.status === "failed" && (
                <div className="border border-border/80 rounded-2xl bg-card p-5 space-y-3.5 shadow-xs">
                  <div className="flex items-center gap-2 text-rose-500 font-medium text-sm">
                    <AlertCircle className="h-4 w-4 shrink-0" />
                    <span>Unable to complete analysis</span>
                  </div>
                  <p className="text-sm text-muted-foreground leading-relaxed">
                    {turn.errorMessage || "The connection was interrupted. Please try again."}
                  </p>
                  <div>
                    <button
                      onClick={() => handleSubmitQuestion(turn.question, turn.id)}
                      disabled={isRunning}
                      className="inline-flex items-center gap-1.5 text-xs font-medium px-3 py-1.5 rounded-lg border border-border bg-card hover:bg-muted text-foreground transition cursor-pointer disabled:opacity-50"
                    >
                      <RotateCcw className="h-3.5 w-3.5" />
                      <span>Retry analysis</span>
                    </button>
                  </div>
                </div>
              )}

              {turn.status === "cancelled" && (
                <div className="border border-border/80 rounded-2xl bg-card/60 p-4 text-xs text-muted-foreground flex items-center justify-between gap-2 shadow-2xs">
                  <span>Analysis cancelled by user.</span>
                  <button
                    onClick={() => handleSubmitQuestion(turn.question, turn.id)}
                    disabled={isRunning}
                    className="inline-flex items-center gap-1 text-xs text-foreground hover:underline cursor-pointer"
                  >
                    <RotateCcw className="h-3 w-3" />
                    <span>Retry</span>
                  </button>
                </div>
              )}
            </div>
          ))}
        </div>

        {/* Sticky Question Composer Footer */}
        <footer className="border-t p-3 sm:p-4 bg-background/95 backdrop-blur-xs shrink-0 max-w-4xl w-full mx-auto space-y-2.5">
          {(sharedCapacityNotice || providerStatus?.availability === "capacity_limited") && (
            <div
              role="status"
              aria-live="polite"
              className="rounded-xl border border-amber-500/35 bg-amber-500/10 px-3.5 py-2.5 text-xs text-foreground space-y-1"
            >
              <div className="flex items-center justify-between gap-2">
                <div className="font-semibold text-amber-800 dark:text-amber-300">
                  AI analysis is temporarily unavailable
                </div>
                {sharedCapacityNotice && (
                  <button
                    type="button"
                    onClick={() => setSharedCapacityNotice(null)}
                    aria-label="Dismiss shared capacity notice"
                    className="text-muted-foreground hover:text-foreground cursor-pointer text-[11px]"
                  >
                    Dismiss
                  </button>
                )}
              </div>
              <p className="text-muted-foreground">
                Shared AI capacity is currently limited.{" "}
                {sharedCapacityNotice && !sharedCapacityNotice.userQuotaCharged
                  ? "This request did not use one of your analysis queries. "
                  : ""}
                {formatCapacityRetryText(sharedCapacityNotice?.retryAt) ??
                  "Please try again shortly."}
              </p>
              <p className="text-muted-foreground">
                Your datasets, previous analyses and reports remain accessible.
              </p>
            </div>
          )}
          {quotaStatus?.enabled && quotaStatus.remaining <= 0 && (
            <div
              role="status"
              aria-live="polite"
              className="rounded-xl border border-rose-500/30 bg-rose-500/10 px-3.5 py-2.5 text-xs text-foreground space-y-1"
            >
              <div className="font-semibold text-rose-700 dark:text-rose-300">
                Analysis limit reached
              </div>
              <p className="text-muted-foreground">
                You&apos;ve used all {quotaStatus.limit} queries in your rolling six-hour window.
                {quotaStatus.next_available_at && (
                  <>
                    {" "}
                    Next query available in{" "}
                    <span className="font-medium text-foreground">
                      {formatCountdownDuration(
                        computeQuotaRestoreMs(
                          quotaStatus,
                          quotaFetchedAtMs ?? 0,
                          quotaFetchedAtMs
                        ) ?? 0
                      )}
                    </span>
                    .
                  </>
                )}
              </p>
              <p className="text-muted-foreground">
                Your datasets, previous analyses and reports remain accessible.
              </p>
            </div>
          )}
          <QuestionComposer
            onSubmit={handleSubmitQuestion}
            onCancel={handleCancel}
            isRunning={isRunning}
            disabled={!activeDataset || activeDataset.status !== "ready"}
            quotaExhausted={Boolean(quotaStatus?.enabled && quotaStatus.remaining <= 0)}
            quotaExhaustedReason={
              quotaStatus?.enabled && quotaStatus.remaining <= 0
                ? `You have used all ${quotaStatus.limit} analysis queries in your rolling six-hour window.`
                : undefined
            }
            suggestedQuestions={turns.length === 0 ? [] : suggestedQuestions}
          />
        </footer>
      </main>
    </div>
  );
}
