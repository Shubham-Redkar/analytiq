# Google Gemini Setup & Provider Guide for AnalytIQ

This guide explains how AnalytIQ integrates **Google Gemini** alongside **Ollama** through its provider-independent LLM layer, how to configure and switch providers safely, and how to run reproducible comparative evaluations.

---

## 1. Architecture Overview

AnalytIQ preserves the core architectural boundary across all LLM providers:

**AI plans and interprets. Deterministic tools calculate. Evidence validates. AnalytIQ explains.**

- **Provider abstraction (`app/llm/`):**
  - `OllamaProvider` (`app/llm/providers/ollama.py`): Local inference via Ollama (`/api/chat`).
  - `GeminiProvider` (`app/llm/providers/gemini.py`): Cloud inference via the official `google-genai` Python SDK (`client.aio.models.generate_content`).
  - `create_llm_provider` (`app/llm/factory.py`): Server-controlled factory selected via `LLM_PROVIDER` and `LLM_MODEL`.
- **No silent fallback:** If Gemini fails (authentication, quota, timeout, or model restriction), AnalytIQ does not silently route requests to Ollama or vice versa.
- **Deterministic authority:** Both providers generate SQL plans and narrative summaries only; DuckDB executes validated read-only SQL, and `EvidenceVerificationService` verifies all numerical claims against execution evidence.

---

## 2. Supported Model & SDK

- **Official SDK:** `google-genai` (v3.7.0+, async `client.aio` interface).
- **Recommended Model:** `gemini-3.5-flash-lite`
  - Supports `generateContent`, JSON Schema Structured Outputs (`response_json_schema`), `1,048,576` input tokens, `65,536` output tokens, and Free Tier access in Google AI Studio.
  - Note: Legacy `gemini-2.5-flash` may appear in `models.get()`/`models.list()` metadata while returning `404 NOT_FOUND` on `generate_content` for new users. AnalytIQ's `GeminiProvider.health_check()` tracks recent generation outcomes alongside `models.get()` so model restrictions are surfaced accurately without issuing billable generation requests on health checks.

---

## 3. Obtaining a Gemini API Key & Free-Tier Considerations

1. Open [Google AI Studio](https://aistudio.google.com/apikey) and create an API key in a Free Tier project.
2. **Free-tier quotas:** Subject to per-project RPM (Requests Per Minute), TPM (Tokens Per Minute), and RPD (Requests Per Day) limits that reset at midnight Pacific Time. Check your project's live limits in Google AI Studio.
3. **Data usage & privacy terms:** On the Gemini API **Free Tier**, Google may use submitted prompts and responses to improve its products. For sensitive or regulated datasets, use **Ollama** locally or a **Paid Tier** project with appropriate enterprise data terms.

---

## 4. Environment Configuration & Provider Switching

Configure `backend/.env` (never commit `.env` files or API keys):

### Cloud Processing (Gemini)

```dotenv
LLM_PROVIDER=gemini
LLM_MODEL=gemini-3.5-flash-lite
GEMINI_API_KEY=<your-gemini-api-key>
```

### Local Processing (Ollama)

```dotenv
LLM_PROVIDER=ollama
LLM_MODEL=qwen2.5:7b
OLLAMA_BASE_URL=http://127.0.0.1:11434
```

### Mandatory Backend Restart

`uvicorn --reload` watches Python source files rather than `backend/.env`, and AnalytIQ caches `get_settings()` and the initialized `LLMProvider` per worker process. **Always perform a full backend restart** after changing `LLM_PROVIDER`, `LLM_MODEL`, or `GEMINI_API_KEY`.

Verify the active provider without generating billable tokens:

```bash
make health
make ready
make llm-status
```

`GET /api/v1/analysis/status` returns `provider`, `model`, `processing_mode` (`"cloud"` or `"local"`), `analysis_available`, and `status`.

---

## 5. Cloud Privacy & Context Boundaries

When `LLM_PROVIDER=gemini`, AnalytIQ transmits only bounded planning and interpretation context:
- System instructions and the user's analytical question.
- Bounded dataset schema metadata (column names, types, row/column counts, up to 5 sample values per column, capped at `max_input_tokens=2048`).
- Bounded conversation context and up to 10 result rows for interpretation.

AnalytIQ **never** transmits full uploaded files, raw unpruned datasets, passwords, OAuth tokens, session cookies, API keys, database URLs, or internal filesystem paths. Dataset ownership checks execute before any LLM call.

---

## 6. Structured Output, Retries, Timeouts & Cancellation

- **Structured outputs:** `adapt_schema_for_gemini()` removes unsupported JSON Schema keywords (`$schema`, `$id`, `additionalProperties`) before passing `response_json_schema`, while canonical Pydantic validation (`StructuredAnalyticalPlan`) remains strictly enforced.
- **Retries & deadlines:** SDK internal retries are disabled (`HttpRetryOptions(attempts=1)`). `GeminiProvider` retries only transient 5xx/network errors and non-daily 429 rate limits (respecting `Retry-After` when compatible with the remaining request deadline). Authentication (`401`/`403`), model restrictions (`404`), safety blocks, and confirmed daily quota (`RPD`) errors are never retried.
- **Usage accounting:** Extracts `prompt_token_count`, `candidates_token_count`, `thoughts_token_count`, and `total_token_count` from `usage_metadata` without fabricating missing values or double-counting thinking tokens.
- **Cancellation:** Local HTTP/SSE cancellation propagates `asyncio.CancelledError`, stops retries, cancels pending SQL execution, and releases admission permits. Local cancellation does not guarantee that Google's remote inference or billing for an already-dispatched request stops immediately.

---

## 7. Comparative Evaluation & Cost Considerations

- **Offline automated tests (mocked SDK, no network or key required):**
  ```bash
  cd backend && uv run --locked pytest tests/test_m8_2_gemini_provider.py -v
  ```
- **Reproducible synthetic Ollama vs. Gemini comparison:**
  ```bash
  cd backend && uv run --locked python scripts/compare_providers.py --stage stage3 --gemini-delay 7.5
  ```
  Results are saved as sanitized JSON under `backend/scripts/results/`.
- **Operational cost distinctions:**
  - **Ollama:** Incurs no external model API fees, while consuming local CPU/GPU compute, memory, electricity, and hosting resources.
  - **Gemini:** Incurs no API charges for verified eligible Free Tier usage, subject to per-project RPM/TPM/RPD quotas, provider terms, and potential future pricing changes.
- **Benchmark metric definitions:** Post-grounding formal verifier acceptance (`post_grounding_verifier_acceptance_pct`: `30/30 = 100.0%` for Ollama `qwen2.5:7b` vs `25/30 = 83.33%` for Gemini `gemini-3.5-flash-lite` on the 40-case synthetic workload, where some cases underwent pre-verifier grounding fallback) is reported separately from final answerable task correctness (`final_answerable_task_correctness_pct`: `30/30 = 100.0%` and `40/40 = 100.0%` overall strict task accuracy via deterministic DuckDB execution).

---

## 8. Troubleshooting

- **`make llm-status` still shows `ollama` after editing `backend/.env`:** Perform a full backend process restart; `uvicorn --reload` does not reload `.env` changes.
- **`LLM_MODEL 'qwen2.5:7b' is not a valid Gemini model identifier`:** Update `LLM_MODEL` to a valid Gemini model ID (such as `gemini-3.5-flash-lite`) when `LLM_PROVIDER=gemini`.
- **`404 NOT_FOUND` on generation despite `models.get()` succeeding:** Some legacy model IDs remain readable in metadata while restricted for new-user generation; switch to `gemini-3.5-flash-lite` and restart the backend.
- **`429 RESOURCE_EXHAUSTED`:** Free-tier RPM/RPD limits were reached; pace requests or wait for the quota window to reset.

