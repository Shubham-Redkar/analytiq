# Automatic Cloud Provider Failover & Circuit Breaker

AnalytIQ supports bounded, observable automatic cloud failover from **Google Gemini** (`gemini-3.5-flash-lite`) to **Groq** (`openai/gpt-oss-20b`) when Gemini experiences an eligible availability failure or quota exhaustion.

> **Scope Note:** Automatic failover improves availability during transient outages or primary quota exhaustion, but does **not** provide unlimited analytical capacity. Persistent per-user quotas (10 analytical queries per user per 6-hour rolling window) and global provider budget enforcement belong to subsequent milestones and are **not** yet implemented.

---

## 1. Supported Routing Chain

```text
Gemini (Primary)  --->  Groq (Fallback)
```

- **No cyclic routing:** Never routes `Gemini -> Groq -> Gemini` or `Groq -> Gemini`.
- **No implicit local-to-cloud or cloud-to-local fallback:** Local `ollama` (`qwen2.5:7b`) remains explicitly selectable and isolated.
- **Server-controlled:** End users cannot override providers or inject test failures.

---

## 2. Configuration

In `backend/.env` (disabled by default in `.env.example`):

```dotenv
LLM_PROVIDER=gemini
LLM_MODEL=gemini-3.5-flash-lite

LLM_FAILOVER_ENABLED=true
LLM_FALLBACK_PROVIDER=groq
LLM_FALLBACK_MODEL=openai/gpt-oss-20b

LLM_CIRCUIT_FAILURE_THRESHOLD=3
LLM_CIRCUIT_INITIAL_COOLDOWN_SECONDS=30.0
LLM_CIRCUIT_MAX_COOLDOWN_SECONDS=300.0
LLM_CIRCUIT_UNKNOWN_RATE_LIMIT_COOLDOWN_SECONDS=60.0
```

Startup validation (`Settings.validate_production_security`) fails fast if primary and fallback providers are identical, required API keys are missing, `ollama` enables cloud failover, or `mock` is configured in production.

---

## 3. Failure Classification & Circuit Breaker

- **Fallback-Eligible Failures:** Confirmed quota exhaustion (`429` / RPD), transient rate limits (`429` RPM/TPM), provider overload (`5xx`), connection/network errors, `404` model unavailable, and per-request timeouts when sufficient workflow deadline remains.
- **Non-Fallback Failures:** Authentication/permission errors (`401`/`403`), context-limit exhaustion (`400`), invalid request/structured output errors, safety blocks, SQL validation failures, and user cancellation (`asyncio.CancelledError`).
- **Circuit Breaker (`CircuitBreaker`):**
  - **States:** `CLOSED`, `OPEN`, `HALF_OPEN`.
  - **Rate-limit opening:** Opens immediately on `LLMRateLimitError`, honoring `Retry-After` or documented `x-ratelimit-reset-*` durations (daily resets are not capped to the 300s transient ceiling).
  - **Transient opening:** Opens after `3` consecutive availability failures with exponential cooldown (`30s` -> `300s`).
  - **Half-Open Probe:** Admits **at most 1** concurrent recovery attempt after cooldown; cancellation releases probe ownership without corrupting failure counters.
  - **Process-Local Limitation:** Circuit state is held in-memory per backend worker and resets on process restart (not a distributed quota system).

---

## 4. Budgets, Deadlines, Workflow Preservation & Provenance

- **No Retry Multiplication:** Under `FailoverLLMRouter`, underlying providers are instantiated with `max_retries=0` (`AsyncGroq` / `google-genai`), and each logical LLM call allows at most **1** provider transition.
- **Shared Workflow Deadline:** Remaining `WorkflowBudgetTracker` deadline is propagated to every primary and fallback call.
- **Workflow Preservation & Affinity:** Failover occurs at the individual LLM operation boundary (e.g., interpretation-stage failover reuses already-executed DuckDB SQL and evidence). Once a workflow switches to Groq, subsequent operations in that workflow stay on Groq (`RoutingContext.preferred_provider`).
- **Provenance & Accounting:** `ProviderProvenance` records `planning_provider`, `interpretation_provider`, `failover_occurred`, `fallback_reason`, `actual_attempts`, `logical_calls`, and per-attempt token usage (`input_tokens`, `output_tokens`, `reasoning_tokens`, `total_tokens`, preserving `None` when unavailable) in `ExecutionEvidence` and persisted `analysis_runs`.
- **Cancellation Limitation:** Cancelling a local await stops retries and blocks failover immediately, but does not guarantee that the remote provider halts in-flight compute or restores consumed quota.
- **Per-User Quota Integration (`docs/USER_QUOTAS.md`):** `FailoverLLMRouter` integrates with the M8.3.3 per-user rolling quota boundary via `RoutingContext.notify_before_dispatch()`. At most `1` user quota unit is charged before the first actual provider dispatch, regardless of Gemini-to-Groq transitions or retries; if both providers are blocked or unavailable before dispatch, the user's reservation is released uncharged.
- **Persistent Global Provider Budgets (`docs/PROVIDER_BUDGETS.md`):** M8.3.4 enforces PostgreSQL-backed per-provider RPM/RPD/TPM/TPD budgets (`provider_budget_scopes` / `provider_usage_attempts`) inside `FailoverLLMRouter` and `DispatchGuardLLMProvider`. Primary budget exhaustion routes cleanly to fallback without incrementing failure streaks or tripping the primary circuit breaker (releasing any half-open probe cleanly). If both providers exhaust shared capacity before dispatch, the request fails closed (`503 AI_CAPACITY_UNAVAILABLE`) with `0` user quota charged.
