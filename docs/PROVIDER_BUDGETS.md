# Persistent Global Provider Budgets & Abuse Protection (M8.3.4)

AnalytIQ enforces durable, cross-user global rate-limit and token-quota protection in PostgreSQL for cloud LLM providers (`Gemini` and `Groq`) while keeping local execution (`Ollama` / `mock`) unthrottled by cloud budgets.

> **Core Engineering Principle:** AI plans and interprets. Deterministic tools calculate. Evidence validates. AnalytIQ explains.

---

## Architecture Overview

Every cloud LLM call routed through `FailoverLLMRouter` or `DispatchGuardLLMProvider` passes through PostgreSQL-backed budget admission before making an external provider API call:

1. **Pre-dispatch token estimation (`app/llm/budgets/estimation.py`)**:
   - Conservatively estimates input tokens (messages + framing overhead + provider-adapted `response_schema`) multiplied by `LLM_BUDGET_SAFETY_MARGIN_RATIO` (default `1.15`). Note: this heuristic BPE estimator is a conservative safeguard, not a mathematically guaranteed upper bound; if actual provider usage exceeds the estimate, `reconcile_attempt` records full actual usage and flags `estimation_overrun = true`.
   - Adds `max_tokens` (`LLM_MAX_OUTPUT_TOKENS`) when using `total` accounting (`Groq`, and conservative default `Gemini`). Official Gemini documentation (`https://ai.google.dev/gemini-api/docs/rate-limits`) measures standard TPM on input tokens (`Tokens per minute (input)`); AnalytIQ's default `GEMINI_BUDGET_ACCOUNTING_MODE=total` acts as an independent stricter safeguard (set `input` to match upstream input-only TPM directly).
   - Rejects single requests larger than `TPM` or `TPD` (`ProviderRequestTooLargeError`) before acquiring locks or dispatching.
2. **Atomic multi-dimensional reservation (`app/llm/budgets/service.py`)**:
   - Acquires a row-level `SELECT ... FOR UPDATE` lock on `provider_budget_scopes` (canonical pool scope key such as `groq:default_org` or `gemini:default_project`).
   - Uses PostgreSQL `clock_timestamp()` after lock acquisition as the single authoritative clock.
   - Enforces all configured windows simultaneously (`RPM`, `RPD`, `TPM`, `TPD`):
     - **Minute windows**: Rolling 60-second window (`clock_timestamp() - 60s`).
     - **Groq daily window**: Conservative rolling 24-hour window (`rolling_24h`, `clock_timestamp() - 24h`) because official Groq rate-limit documentation (`https://console.groq.com/docs/rate-limits`) does not guarantee a fixed 00:00 UTC calendar reset boundary across all daily limits (preventing midnight double-bursting; does not claim to match Groq's exact server-side reset timer).
     - **Gemini daily reset**: Pacific midnight via `America/Los_Angeles` DST-aware timezone math (`pacific_midnight`), per Google AI Studio documentation. TPD is non-applicable (`None`) for `gemini-3.5-flash-lite` on this account configuration.
   - Records a durable `ProviderUsageAttempt` ledger row (`status = "reserved"`) with zero prompt/dataset/credential storage and no user foreign key (user account deletion never erases global provider usage).
3. **Coordinated user-quota & provider-budget commit (`authorize_dispatch_and_charge_user`)**:
   - Always locks in deterministic order: **User row -> Provider scope row**.
   - Re-checks reservation expiry and charges both user query quota (`1` analytical query per workflow, charged at the first real LLM dispatch) and provider attempt transition (`reserved -> dispatched`) atomically before calling the upstream provider SDK.
   - If provider admission fails pre-dispatch, **0 user quota units** are charged and **0 upstream LLM calls** are made.
4. **Idempotent post-dispatch reconciliation (`reconcile_attempt`)**:
   - Reconciles actual provider usage (`input_tokens`, `output_tokens`, `total_tokens`).
   - Uses authoritative provider `total_tokens` when present so reasoning/thinking tokens are never double-counted.
   - Retains the conservative `reserved_token_units` when provider usage is unavailable (`usage_available = false`), never inventing zero.
   - Flags `estimation_overrun = true` when actual usage exceeds the pre-dispatch estimate.
5. **Failover & circuit-breaker coordination (`app/llm/routing/router.py`)**:
   - Primary budget exhaustion or oversized single-request denial routes seamlessly to the backup provider (`budget_exhausted`) without incrementing primary failure streaks or tripping the primary circuit breaker.
   - Releases half-open probe ownership cleanly (`release_probe`) if a primary budget check denies a probe.
   - When planning succeeds + DuckDB produces evidence, and only the Interpreter call is later denied by provider budget exhaustion, the Interpreter falls back deterministically so verified SQL evidence is preserved.

---

## Provider Quota Scope & Ceilings

| Provider | Model | Scope Key | Verified Account Ceilings | Conservative App Ceilings (80%) | Daily Policy | Status |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| **Gemini** | `gemini-3.5-flash-lite` | `gemini:default_project` | `15` RPM / `500` RPD / `250,000` TPM (TPD: N/A) | `12` RPM / `400` RPD / `200,000` TPM (`TPD=not_applicable`) | Pacific midnight (`America/Los_Angeles`) | Verified & Active |
| **Groq** | `openai/gpt-oss-20b` | `groq:default_org` | `30` RPM / `1,000` RPD / `8,000` TPM / `200,000` TPD | `24` RPM / `800` RPD / `6,400` TPM / `160,000` TPD | Conservative `rolling_24h` | Verified & Active |
| **Ollama / Mock** | `qwen2.5:7b` | `<provider>:local` | N/A | Excluded from cloud budgets | Rolling 24h | N/A |

### Illustrative Upper Capacity Estimates (Not Guaranteed Throughput)
- **Gemini:** `400` app RPD / `2` calls per typical answerable question gives ~`200` questions/day (upper bound).
- **Groq fallback:** `160,000` app TPD / ~`2,041` historical mean tokens per answerable question gives ~`78` questions/day (upper bound).
- **Important Caveat:** Actual capacity may be lower due to conservative `max_tokens` reservations, multi-step corrections, retries, unknown usage from failed requests, concurrent saturation, and upstream tier limits. Application-level budgets do not guarantee zero upstream 429s or zero external charges if paid billing is enabled on upstream accounts.

---

## Configuration Variables

- `LLM_GLOBAL_BUDGET_ENABLED` (`true` in production; validated on startup)
- `LLM_BUDGET_RESERVATION_TTL_SECONDS` (default `30`)
- `LLM_BUDGET_RETENTION_SECONDS` (default `604800`, 7 days)
- `LLM_BUDGET_SAFETY_MARGIN_RATIO` (default `1.15`)
- `GROQ_BUDGET_SCOPE_KEY`, `GROQ_BUDGET_RPM`, `GROQ_BUDGET_RPD`, `GROQ_BUDGET_TPM`, `GROQ_BUDGET_TPD`
- `GROQ_BUDGET_ACCOUNT_RPM`, `GROQ_BUDGET_ACCOUNT_RPD`, `GROQ_BUDGET_ACCOUNT_TPM`, `GROQ_BUDGET_ACCOUNT_TPD`
- `GEMINI_BUDGET_SCOPE_KEY`, `GEMINI_BUDGET_RPM`, `GEMINI_BUDGET_RPD`, `GEMINI_BUDGET_TPM`, `GEMINI_BUDGET_TPD` (`None`/non-applicable for `gemini-3.5-flash-lite`), `GEMINI_BUDGET_ACCOUNT_RPM`, `GEMINI_BUDGET_ACCOUNT_RPD`, `GEMINI_BUDGET_ACCOUNT_TPM`, `GEMINI_BUDGET_ACCOUNTING_MODE` (`total` conservative safeguard vs `input` upstream TPM)

Startup validation blocks `ENVIRONMENT=production` if `LLM_GLOBAL_BUDGET_ENABLED=false`, if active Groq/Gemini required limits are missing/unverified, or if any application ceiling exceeds the verified account ceiling. Note: circuit breakers (`CircuitBreaker`) and admission concurrency limits remain process-local, so single-worker backend deployment (`1` worker) is recommended prior to external state centralization. Use standard PostgreSQL short transactions for Neon transaction-pool compatibility.

---

## Operational Diagnostics & Error Contracts

Inspect live PostgreSQL budget counters across configured primary/fallback pools without invoking any LLM call:

```bash
make budget-status
# or JSON output:
cd backend && uv run --locked python -m app.llm.budgets.diagnostics --json
```

When all eligible providers are blocked by shared global budgets:
- `/api/v1/analysis/status` reports `analysis_available: false` and `availability: "capacity_limited"`.
- `/api/v1/datasets/{id}/analysis` and pre-stream `/analysis/stream` return HTTP `503` with sanitized payload:
  ```json
  {
    "detail": {
      "code": "AI_CAPACITY_UNAVAILABLE",
      "message": "AI analysis capacity is temporarily unavailable. Please try again later.",
      "retry_at": "2026-12-08T12:00:00Z",
      "user_quota_charged": false
    }
  }
  ```
- Deterministic preflight responses (e.g. prohibited SQL guardrails) remain operational even under shared capacity exhaustion.
- Existing datasets, historical analysis sessions, and reports remain accessible.
