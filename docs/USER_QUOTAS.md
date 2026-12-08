# AnalytIQ — Persistent Per-User Analytical Query Quotas (M8.3.3)

AnalytIQ enforces a persistent, server-authoritative, rolling-window analytical query quota for every authenticated user account.

---

## 1. Policy Summary

| Property | Value |
|---|---|
| **Maximum chargeable questions** | `10` |
| **Quota window** | Rolling `6 hours` (`21,600` seconds) |
| **Scope** | Authenticated user account (`users.id`) |
| **Persistence** | PostgreSQL (`analysis_quota_reservations`) |
| **Environment configuration** | `ANALYSIS_USER_QUOTA_ENABLED=true`, `ANALYSIS_USER_QUOTA_LIMIT=10`, `ANALYSIS_USER_QUOTA_WINDOW_SECONDS=21600` |

Each charged question expires **independently** exactly 6 hours after its `charged_at` timestamp (no fixed midnight reset or batch reset).

### Chargeable vs. Non-Chargeable Operations

- **1 unit**: Any analytical question (`/query`, `/analysis`, `/analysis/stream`, or follow-up) that reaches first AI provider dispatch.
- **No additional unit**: Internal retries, SQL correction attempts, multi-stage LangGraph calls (`supervisor`, `planner`, `interpreter`), or automatic Gemini-to-Groq failover within the same question.
- **0 units**:
  - Invalid requests, unauthorized dataset access, or quota exhaustion rejected before dispatch.
  - Both providers unavailable (circuit breakers `OPEN`) before dispatch.
  - Requests cancelled before the first provider dispatch.
  - Deterministic clarification or unsupported-question handling without provider dispatch.
  - Dataset upload, preview, profiling, data quality inspection, historical session viewing, deterministic report generation, PDF/CSV export, `/api/v1/analysis/status`, and `/api/v1/analysis/quota`.
- **Retained charge (`1` unit)**: Questions cancelled, timed out, or encountering provider/validation failures **after** the first provider generation attempt has been dispatched.

---

## 2. Reservation Lifecycle & Dispatch Boundary

1. **Admission (`RESERVED`)**: After authentication, request validation, and dataset ownership/readiness checks, `QuotaService.reserve_or_check_idempotency` atomically reserves a slot (`reservation_expires_at = db_now + 180s`, exceeding `LLM_REQUEST_TIMEOUT_SECONDS=120s` with a 60s margin).
2. **First-Dispatch Charge (`CHARGED`)**: Right before the first actual provider generation call (`FailoverLLMRouter` or `DispatchGuardLLMProvider` via `RoutingContext.notify_before_dispatch`), `QuotaService.charge_reservation_on_dispatch` atomically transitions the reservation to `CHARGED` and records `charged_at = db_now`. Subsequent LLM stages or failover attempts within the same question reuse this charge.
3. **Release (`RELEASED`)**: If a workflow completes deterministically, is cancelled, or fails before any provider dispatch, `release_reservation_if_unspent` releases the `RESERVED` slot immediately.
4. **Expiration (`EXPIRED`)**: Undispatched reservations past `reservation_expires_at` are marked `EXPIRED` and can never be transitioned to `CHARGED`.

### Crash-Consistency & Fail-Closed Behavior

- A PostgreSQL transaction cannot atomically commit an external LLM HTTP request. AnalytIQ commits `CHARGED` **before** transmitting the first external provider call; if the backend crashes between commit and network transmission, the charge is conservatively retained.
- If PostgreSQL is unavailable during reservation or dispatch charging, AnalytIQ **fails closed** (`503 ANALYSIS_QUOTA_UNAVAILABLE`) and never falls back to an in-memory counter or dispatches unrecorded LLM calls.

---

## 3. PostgreSQL Concurrency & Neon Compatibility

- **Serialization**: Admission acquires a short transaction-scoped `SELECT id FROM users WHERE id = :user_id FOR UPDATE` row lock, reads authoritative `func.now()`, expires stale reservations for that user, checks idempotency, verifies `used + reserved < limit`, inserts the reservation, and commits immediately (<5 ms).
- **No Long-Lived Locks**: Database transactions are never held open during LLM calls, DuckDB queries, admission queue waits, or SSE streaming.
- **Neon Compatibility**: Uses standard PostgreSQL row locks, UTC `TIMESTAMP WITH TIME ZONE` columns, and B-tree indexes—fully compatible with Neon pooled transaction-mode runtime connections and direct Alembic migrations (`42fac75084ca_add_analysis_quota_reservations`).

---

## 4. Idempotency & Duplicate Execution Protection

- Clients submit a UUID idempotency key via `X-Idempotency-Key` (or `idempotency_key` in the request body).
- The ledger stores a canonical SHA-256 `request_fingerprint` (never raw question text).
- **Same key + different fingerprint**: `409 ANALYSIS_IDEMPOTENCY_CONFLICT`.
- **Same key while running**: `409 ANALYSIS_REQUEST_IN_PROGRESS` (prevents double-click or duplicate execution).
- **Same key after completed `/analysis` or `/analysis/stream`**: Safely replays the persisted `AnalysisRun` from `AnalysisSession` without additional quota or LLM calls.
- **Explicit new attempt**: Generates a new idempotency key and is evaluated as a new logical question.

---

## 5. Quota API & Frontend Usage Management

- `GET /api/v1/analysis/quota` (`Cache-Control: no-store, private`) returns `limit`, `window_seconds`, `used`, `reserved`, `remaining`, `next_available_at`, and `server_time`.
- Quota exhaustion returns HTTP `429` with `detail.code = "ANALYSIS_QUOTA_EXCEEDED"`, structured `quota` payload, and `Retry-After` header (before opening SSE streams on `/analysis/stream`).
- The workspace header displays remaining queries, a server-synchronized restoration countdown, and an accessible policy popover, while preserving the user's draft and keeping datasets, history, and reports accessible when exhausted.

---

## 6. Retention, Limitations & M8.3.4 Global Budget Readiness

- **Retention**: `QuotaService.purge_expired_ledger_records` supports bounded cleanup of terminal ledger entries older than `ANALYSIS_USER_QUOTA_RETENTION_SECONDS` (`604800s` / 7 days) without affecting historical `AnalysisSession` or `AnalysisRun` records.
- **Multi-Account Limitation**: Per-user quotas prevent individual account monopolization across endpoints, datasets, devices, and restarts, but do not prevent multi-account abuse or enforce shared upstream provider ceilings.
- **Global Provider Budgets (`docs/PROVIDER_BUDGETS.md`)**: In M8.3.4, persistent global provider RPM/RPD/TPM/TPD budgets operate alongside per-user quotas. Locking order is strictly deterministic (`User row -> Provider scope row`), reserving provider requests and conservative token estimates inside `FailoverLLMRouter` and `DispatchGuardLLMProvider` and atomically committing both user dispatch charging and provider dispatch state together. If all eligible providers fail shared global budget admission pre-dispatch, the user's `RESERVED` slot is released uncharged (`user_quota_charged: false`). User quota units (`1` per question) and provider usage units (`requests` / `tokens`) remain strictly separate concepts.
