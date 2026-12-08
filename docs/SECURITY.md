# AnalytIQ Security & Production Readiness

## 1. Architecture & Trust Boundaries

AnalytIQ enforces strict separation between AI planning/interpretation and deterministic execution:

> **AI plans and interprets. Deterministic tools calculate. Evidence validates. AnalytIQ explains.**

### Trust Boundaries

1. **Public Browser ↔ Next.js Frontend:** Serves static/SSR UI with security headers (`Content-Security-Policy`, `X-Frame-Options: DENY`, `X-Content-Type-Options: nosniff`, `Referrer-Policy`, `Permissions-Policy`) and proxies `/api/v1/*` to FastAPI.
2. **Frontend / Client ↔ FastAPI API:** Enforces `TrustedHostMiddleware`, explicit CORS origins, `X-Request-ID` correlation, sliding-window rate limiting, HTTP-only session cookies, and Origin/Referer CSRF validation on cookie-authenticated state changes.
3. **FastAPI ↔ PostgreSQL:** Async SQLAlchemy with bounded connection pooling (`pool_size=5`, `max_overflow=10`, `pool_pre_ping=True`) storing users, SHA-256-hashed opaque sessions, dataset metadata, analysis history, and report documents.
4. **FastAPI ↔ Local Dataset Storage:** Server-generated UUID storage paths validated against `storage_path` root with symlink rejection; streaming upload size enforcement (`25 MiB` default).
5. **Untrusted LLM Output ↔ SQLGlot Validator ↔ DuckDB:** All LLM-generated SQL is treated as untrusted, parsed in DuckDB dialect via deny-by-default AST allowlists, and executed in an ephemeral `:memory:` DuckDB connection with `enable_external_access = false`, `lock_configuration = true`, memory/thread ceilings, and timer interruption.
6. **Backend ↔ Ollama Runtime:** Server-controlled endpoint (`127.0.0.1:11434`) and model (`qwen2.5:7b`) with bounded connect/request timeouts and structured output validation.

---

## 2. Production Configuration Requirements

When `ENVIRONMENT=production`, FastAPI startup fails fast if any of the following are violated:

- `DEBUG` must be `false`
- `POSTGRES_PASSWORD` must be non-empty
- `COOKIE_SECURE` must be `true` (HTTPS required)
- `LLM_PROVIDER` must not be `mock`
- `CORS_ORIGINS` must be explicit (no `*`)
- `TRUSTED_HOSTS` must be explicit (no `*`)
- OpenAPI `/docs`, `/redoc`, and `/openapi.json` are disabled unless `ENABLE_API_DOCS=true`

See [.env.example](../.env.example) for safe configuration placeholders.

---

## 3. Resource Limits & Operational Controls

- **Uploads:** `25 MiB` max size, `250,000` max rows, `200` max columns, `100 MiB` XLSX decompression ceiling, macro/external-link rejection.
- **Analytical Admission Control:** `1` active workflow and `2` queued pending workflows per worker (HTTP `429` when saturated), `120s` overall deadline, `4` logical LLM calls, `1` correction attempt, `20` graph transitions.
- **DuckDB Execution:** `15s` query timeout, `512MB` memory limit, `2` threads, `1,000` max rows, `2 MiB` max serialized payload.
- **Rate Limiting:** Process-local bounded sliding-window limiter (`max_keys=10,000`) on registration, login, dataset upload, report creation, and PDF/CSV exports.

---

## 4. Known Security Limitations & Deployment Assumptions

- **In-Process Rate Limiting & Admission Control:** Rate limits and analytical concurrency tickets are enforced per worker process. Multi-worker or multi-instance deployments should enforce sticky sessions or reverse-proxy rate limiting (to be configured in M8.3).
- **In-Process DuckDB Isolation:** DuckDB runs in-process with `enable_external_access = false` and `lock_configuration = true` rather than as an OS-level container sandbox per query.
- **Dependency Audit Baseline:** Verified zero known vulnerabilities in locked Python production packages (`pip-audit`) and zero vulnerabilities in Node.js packages (`npm audit --omit=dev`).

---

## 5. Backup, Recovery & Troubleshooting

- **Database Backups:** Back up PostgreSQL (`analytiq_db`) alongside the `storage/uploads` and `storage/parquet` directories atomically so dataset metadata and Parquet files remain consistent.
- **Readiness Endpoint (`/api/v1/ready`):** Reports PostgreSQL readiness independently of LLM availability so non-AI dataset management and historical report access remain operational if Ollama is temporarily offline.
- **Persistent Per-User Analytical Quotas (`docs/USER_QUOTAS.md`):** Enforces a PostgreSQL-backed rolling 6-hour limit of 10 chargeable analytical questions per authenticated account (`analysis_quota_reservations`) using short `SELECT ... FOR UPDATE` transactions and SHA-256 request fingerprints (never storing raw question text or provider credentials). Fails closed (`503 ANALYSIS_QUOTA_UNAVAILABLE`) if quota storage is unreachable.
- **Persistent Global Provider Budgets (`docs/PROVIDER_BUDGETS.md`):** Enforces PostgreSQL-backed cross-user global RPM/RPD/TPM/TPD ceilings for configured cloud providers (`provider_budget_scopes` and `provider_usage_attempts`, using `SELECT ... FOR UPDATE` and `clock_timestamp()`), storing zero prompt/dataset/credential payloads and no user foreign key so account deletion cannot erase global usage accounting. Fails closed (`503 AI_CAPACITY_UNAVAILABLE`, `user_quota_charged: false`) if shared provider capacity is exhausted or budget storage is unavailable.
