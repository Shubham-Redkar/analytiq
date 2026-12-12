# AnalytIQ — M8.3.5.1 Production Resource Profiling & Render Feasibility Benchmark

## 1. Executive Summary

- **Render Free Feasibility Verdict:** **FAIL** (Fails on both **CPU** (`0.1 vCPU`) and **Memory** (`512,000,000` bytes / `512 MB`)).
- **Minimum Demonstrated Reliable RAM:** **1 GiB (`1,073,741,824` bytes)** (`23/23` scenarios passed in `P2`, peaking at `571.79 MB` cgroup memory / `542.73 MB` RSS, leaving `~46.7%` memory headroom).
- **Minimum Demonstrated Reliable CPU:** **1 vCPU** for single-user workloads (`23/23` passed in `P2`), **2 vCPUs** for concurrent + heavy ingestion workloads (`P4` completed `E8` concurrency in `31.75s` vs `110.59s` on `P2` and `120.17s` `ReadTimeout` on `P3`).
- **Recommended Production Configuration (for AWS Assessment):** **2 GiB RAM, 2 vCPUs** (single Uvicorn worker, external PostgreSQL on Neon, persistent object/volume storage for `STORAGE_DIR`).
- **Live Cloud LLM Calls During Benchmark:** **0** (`provider_usage_attempts = 0`, `LLM_PROVIDER=mock`).

---

## 2. Environment & Benchmark Methodology

- **Baseline Git HEAD:** `3c4af870ed4c86946c2c198f4a24c97e172aa4e1` (branch `dev`, clean & synchronized with `origin/dev`).
- **Host Environment:** WSL2 Ubuntu 24.04 (`7,597 MiB` RAM, `2,048 MiB` swap, `16` logical CPUs), Docker Engine with `CgroupDriver=cgroupfs`, `CgroupVersion=2`.
- **Container Image (`backend/benchmark/Dockerfile`):** `python:3.12-slim` + `uv sync --locked --no-dev --no-install-project`, single Uvicorn worker (`--workers 1 --no-access-log`, reload disabled).
  - **Image Size:** `2,094,999,295` bytes (`~1.95 GiB` / `2.09 GB`).
  - **Clean Build Time:** `111.2s`.
- **Database Isolation:** Temporary `analytiq_bench_db` on `postgres:16-alpine` (`analytiq_default` Docker network), migrated via `alembic upgrade head`, dropped after run. Development `analytiq_db` was untouched.
- **Instrumentation (`backend/scripts/benchmark_m8_3_5_1/monitor.py`):** In-container cgroup v2 (`memory.current`, `memory.peak`, `memory.stat`, `memory.events`, `cpu.stat`) and `/proc/1/smaps_rollup` (`Rss`, `Pss`, `Private_Clean + Private_Dirty` USS) sampled every `150 ms` plus synchronous fallback snapshot for `<150 ms` scenarios.
- **Limitation Notice:** Local Docker cgroup v2 restrictions approximate Render's `512 MB / 0.1 vCPU` compute limits (`512,000,000` bytes conservative limit, `0` swap), but cannot reproduce Render's platform cold-start routing, multi-tenant host contention, or external Neon network latency.

---

## 3. Enforced Resource Profiles

| Profile | Memory Limit | Swap | CPU Limit | Scenarios Passed |
|---|---:|---:|---:|---:|
| **P0 — Baseline** | Unrestricted | Host default | Unrestricted | `23 / 23` |
| **P1 — Render Free** | `512,000,000` B (`512.0 MB`) | `0` (`--memory-swap=512000000`) | `0.1 vCPU` | `11 / 15` (aborted remaining E3/E4 after `ReadTimeout`) |
| **P2 — 1 GiB** | `1,073,741,824` B (`1073.74 MB`) | `0` | `1.0 vCPU` | `23 / 23` |
| **P3 — 2 GiB** | `2,147,483,648` B (`2147.48 MB`) | `0` | `1.0 vCPU` | `22 / 23` (`E8` hit `120.17s` `ReadTimeout` on `1 vCPU`) |
| **P4 — 4 GiB** | `4,294,967,296` B (`4294.97 MB`) | `0` | `2.0 vCPUs` | `23 / 23` |

---

## 4. Synthetic Dataset Inventory (`backend/scripts/benchmark_m8_3_5_1/datasets.py`)

| Key | Format | Rows | Columns | File Size |
|---|---|---:|---:|---:|
| `small_csv` | CSV | 1,000 | 10 | `0.07 MiB` |
| `small_xlsx` | XLSX | 1,000 | 10 | `0.05 MiB` |
| `medium_csv` | CSV | 25,000 | 20 | `2.55 MiB` |
| `medium_xlsx` | XLSX | 25,000 | 20 | `2.18 MiB` |
| `large_csv` | CSV | 100,000 | 30 | `12.98 MiB` |
| `max_rows_csv` | CSV | 250,000 | 10 | `18.78 MiB` |
| `wide_csv` | CSV | 10,000 | 200 | `5.99 MiB` |
| `wide_xlsx` | XLSX | 2,000 | 200 | `1.46 MiB` |
| `near_limit_csv` | CSV | 150,000 | 20 | `23.10 MiB` |
| `near_limit_xlsx` | XLSX | 60,000 | 20 | `5.29 MiB` |

*(Note: `250,000 x 20` CSV was `25.70 MiB`, exceeding the `25 MiB` upload cap, so `max_rows_csv` used `250,000 x 10` at `18.78 MiB`.)*

---

## 5. Key Measured Resource Findings

Full scenario-by-scenario telemetry is stored in:
- [m8_3_5_1_resource_benchmark.json](../backend/scripts/results/m8_3_5_1_resource_benchmark.json)
- [m8_3_5_1_resource_summary.csv](../backend/scripts/results/m8_3_5_1_resource_summary.csv)

### Summary Metrics Across Profiles

1. **Startup & Idle (`E1`):**
   - `P0`: `4.61s` startup-to-ready, `212.98 MB` max RSS (`145.47 MB` anon).
   - `P1 (Render)`: **`61.09s`** startup-to-ready, `616` CPU-throttled periods (`83,054 ms` throttled), `213.59 MB` max RSS (`145.35 MB` anon), `155.12 MB` cgroup peak.
   - `P2`: `2.94s` startup-to-ready, `212.95 MB` max RSS.
2. **Maximum Ingestion Memory (`E3`/`E4`):**
   - `near_limit_csv` (`150k x 20`, `23.10 MiB`):
     - `P2`: **`571.79 MB`** cgroup peak, `542.73 MB` max RSS, `440.36 MB` max anon (`23.70s`).
     - `P3`: **`572.42 MB`** cgroup peak, `544.19 MB` max RSS, `441.42 MB` max anon (`21.04s`).
     - `P4`: **`608.72 MB`** cgroup peak, `540.59 MB` max RSS, `439.58 MB` max anon (`9.13s`).
     - `P0`: `861.45 MB` cgroup peak (with `368.19 MB` file cache), **`561.12 MB` max RSS**, **`459.14 MB` max anon** (`7.54s`).
3. **Render Free (`P1`) Failures:**
   - `E3_ingest_large_csv` (`100k x 30`): **FAILED** (`ReadTimeout` at `120.09s`, `1,149` throttled periods, `510,739 ms` throttled).
   - `E4_ingest_medium_xlsx` (`25k x 20`): **FAILED** (`ReadTimeout` at `120.02s`, `1,185` throttled periods).
   - `E8_concurrency_and_saturation`: **FAILED** (`ReadTimeout` at `120.23s`, `1,165` throttled periods).
   - `E9_repeated_10_cycles`: **FAILED** (`ReadTimeout` at `120.03s`, `1,129` throttled periods).
   - In an earlier unconstrained-timeout P1 run where background timed-out ingestion accumulated, anonymous memory reached `502.01 MB` and triggered a kernel **OOM kill (`OOMKilled=true`)**.
4. **Analytical Queries (`E5`) & Workflows (`E6`):**
   - Under `P2`/`P3`/`P4`, DuckDB queries across up to `250k` rows completed in `0.17s–4.81s` with `334–389 MB` RSS (`234–287 MB` anon).
5. **Report Generation & Export (`E7`):**
   - `0.10s` (`P0`), `5.85s` (`P1`), `1.38s` (`P2`), `2.06s` (`P3`), `0.24s` (`P4`), peaking at `~342 MB` RSS.
6. **Concurrency (`E8`) & Repeated Cycles (`E9`):**
   - `E8` completed in `9.07s` (`P0`, `310.7%` CPU), `31.75s` (`P4`, `2 vCPU`), `110.59s` (`P2`, `1 vCPU`), and timed out at `120.17s` (`P3`, `1 vCPU`).
   - `E9` (10 consecutive cycles) retained `343–350 MB` RSS in `P0`/`P2`/`P4` with no unbounded memory leak.

---

## 6. Hosting Compatibility Review (No Changes Implemented)

- **Ephemeral Filesystem:** Render's local filesystem resets on deploy/restart, which would wipe `STORAGE_DIR` (`uploads/` and normalized `parquet/` files). Production requires persistent object storage (S3/R2) or a persistent disk volume.
- **Container Image Size:** The current `python:3.12-slim` image is `~1.95 GiB`; multi-stage wheel/artifact pruning would speed up pulls.
- **SSE & 120s Deadline:** Proxy/load-balancer idle timeouts must exceed `120s` and disable response buffering for `/analysis/stream`.
- **Security & Auth:** Production requires `COOKIE_SECURE=true`, explicit `CORS_ORIGINS` and `TRUSTED_HOSTS`, HTTPS `GOOGLE_OAUTH_REDIRECT_URI`, and `FRONTEND_BASE_URL`.
- **Database:** Neon PostgreSQL transaction-pooled connections must be tested with `pool_size=5`, `max_overflow=10`, and cold-start latency tolerance.
- **Single-Worker Limits:** In-process admission control (`1` active + `2` pending) and in-process circuit breakers assume a single backend worker.

---

## 7. Ranked Optimization Recommendations (Not Implemented)

1. **Stream CSV/XLSX to PyArrow in row batches** (High impact, Medium risk): `DatasetParser` currently buffers full `columns_data: dict[str, list[Any]]` in Python lists before building PyArrow arrays, causing `440–460 MB` anon spikes on `150k–250k` rows. Streaming batches into `pq.ParquetWriter` would cut peak RSS dramatically.
2. **Multi-stage Docker build / slim runtime** (Medium impact, Low risk): Exclude build caches (`UV_CACHE_DIR`) and unnecessary wheel artifacts to shrink the `~1.95 GiB` image.
3. **Offload heavy ingestion to async/background job or worker** (Medium impact, High risk): Prevents large `25k+` XLSX or `100k+` CSV uploads from blocking HTTP request timeouts.

---

## 8. Reproducing the Benchmark

```bash
# 1. Build the isolated benchmark image
cd backend
docker build -f benchmark/Dockerfile -t analytiq-bench-backend:m8351 .

# 2. Run the full P0-P4 suite (requires running analytiq_db container on port 5433)
cd scripts/benchmark_m8_3_5_1
../../.venv/bin/python runner.py
```
