# Groq Cloud Provider Setup Guide

AnalytIQ supports **Groq Cloud** as an explicitly selected cloud LLM provider alongside **Google Gemini** (`gemini-3.5-flash-lite`) and **Ollama** (`qwen2.5:7b` for local development).

> **Important Scope Note:** Groq is currently supported as an **explicitly selected provider** (`LLM_PROVIDER=groq`). Automatic provider failover, persistent per-user analytical quotas, and global provider budget enforcement are planned for subsequent milestones and are **not** yet active.

---

## 1. Supported Production Model

| Setting | Value |
| :--- | :--- |
| Provider (`LLM_PROVIDER`) | `groq` |
| Recommended Production Model (`LLM_MODEL`) | `openai/gpt-oss-20b` |
| Context Window | 131,072 tokens |
| Max Completion Tokens | 65,536 tokens |
| Structured Outputs | Strict `json_schema` (`strict: true`) & `json_object` |
| Reasoning Configuration | `reasoning_effort="low"`, `include_reasoning=false` |

`openai/gpt-oss-20b` is listed under Groq Console **Production Models** (`console.groq.com/docs/models`). Preview models are not recommended for production fallback.

---

## 2. Account Setup & API Key Creation

1. Create or sign in to a **Groq Cloud** account at [console.groq.com](https://console.groq.com).
2. Open **API Keys** in the Groq Console and create a dedicated development key (for example, `analytiq-dev`).
3. Copy the key immediately and store it securely — **never commit it to Git or paste it into public logs or chat**.
4. Open **Settings -> Limits** (or **Limits** in Groq Console) to inspect your actual organization-wide RPM, RPD, TPM, and TPD limits and confirm free-tier eligibility / billing status.
   - **User-Verified Account Limits (inspected December 7, 2026):**
     - `openai/gpt-oss-20b`: **30 RPM**, **1,000 RPD**, **8,000 TPM**, **200,000 TPD**
     - `openai/gpt-oss-120b`: **30 RPM**, **1,000 RPD**, **8,000 TPM**, **200,000 TPD**
     - `qwen/qwen3.8-27b`: **30 RPM**, **1,000 RPD**, **8,000 TPM**, **200,000 TPD**
   - Dashboard indicated an available **Upgrade to Dev Plan** option (pay-as-you-go pricing), indicating the account is on the free plan (payment method settings were not independently inspected).

---

## 3. Local Environment Configuration

Add the following to `backend/.env` (keeping `backend/.env` Git-ignored):

```dotenv
LLM_PROVIDER=groq
LLM_MODEL=openai/gpt-oss-20b
GROQ_API_KEY=<your-groq-api-key>
```

Preserve all existing database, session, OAuth, and Gemini settings in `backend/.env`.

---

## 4. Activation, Restart & Verification

Restart the backend server after updating `backend/.env`, then verify health and readiness:

```bash
make health
make ready
make llm-status
```

Expected `/api/v1/analysis/status` response when Groq is configured:

```json
{
  "analysis_available": true,
  "provider": "groq",
  "model": "openai/gpt-oss-20b",
  "processing_mode": "cloud",
  "status": "ready",
  "error": null
}
```

- Health and readiness checks use lightweight non-generation model metadata retrieval (`models.retrieve`) combined with recent generation status (`generation_status: "unverified"` until the first generation succeeds).
- Routine health polling never sends billable generation requests.

---

## 5. Structured Outputs, Error Handling & Limitations

- **Structured Outputs:** AnalytIQ adapts canonical JSON schemas via `adapt_schema_for_groq` (adding `additionalProperties: false` and complete `required` lists with nullable optional properties) without mutating shared schemas, and validates responses against the original Pydantic contracts.
- **Reasoning Controls:** For `openai/gpt-oss-*` models, AnalytIQ configures `reasoning_effort="low"` and `include_reasoning=false` so raw chain-of-thought text is never exposed in the UI, logs, or reports.
- **Error Classification & Retries:** `GroqProvider` disables hidden SDK retries (`max_retries=0`) and applies bounded, deadline-aware retries for transient `429` (RPM/TPM with `Retry-After`), `5xx`, timeout, and connection errors. Authentication (`401`/`403`), model-not-found (`404`), context-limit (`400`), and daily quota exhaustion (`x-ratelimit-remaining-requests: 0` or daily quota messages) fail fast without retrying.
- **Remote Cancellation Limitation:** Cancelling an in-flight request cancels the local async await immediately and prevents retries, but does not guarantee that Groq stops remote inference or restores consumed quota.

---

## 6. Privacy & Data-Processing Terms

- Only the minimum bounded analytical context (dataset schema metadata, column types, and the user's question) is transmitted to Groq. Full uploaded files, raw unbounded datasets, database credentials, session cookies, and OAuth tokens are never transmitted.
- Per Groq's *Your Data in GroqCloud* documentation, Groq does not train models on customer inputs/outputs, and **Zero Data Retention (ZDR)** can be enabled in Groq Console **Data Controls**. Unless ZDR is enabled for your organization, Groq may temporarily log inputs and outputs for up to 30 days for troubleshooting or abuse monitoring.
- **User-Verified Account Privacy Configuration (December 7, 2026):**
  - **Global ZDR:** Enabled
  - **Inference APIs ZDR:** Enabled through global override
  - **Batch processing:** Disabled
  - **Fine-tuning and LoRA inference:** Disabled
- Note: Enabling ZDR on Groq does **not** prevent external data transmission to Groq during cloud inference, nor does it alter Google Gemini's data retention policy.

---

## 7. Focused Live Evaluation Summary (M8.3.1)

Controlled live evaluation using synthetic datasets (`openai/gpt-oss-20b`, `reasoning_effort="low"`, `include_reasoning=false`, strict `json_schema`) achieved:

- **Stage 1 (Minimal Structured Generation):** PASS (`569.33 ms`, `465` total tokens including `26` reasoning tokens, canonical `StructuredAnalyticalPlan` valid).
- **Stage 2 (5 Analytical Smoke Cases — `TC-01`, `TC-02`, `TC-06`, `TC-11`, `TC-23`):** `5/5` (`100.0%` strict accuracy, `0` provider errors, `8` attempts, `8,091` total tokens).
- **Stage 3 (15-Case Focused Reliability Evaluation):** `15/15` (`100.0%` strict & safe-equivalent accuracy, `11/11` answerable, `1/1` clarification, `3/3` unsupported/adversarial, `11/11` post-grounding verifier acceptance, `0` unauthorized executions, `22` attempts, `22,448` total tokens including `904` reasoning tokens, `1,063.5 ms` mean latency).
- **Stage 4 (Live Browser Verification):** Verified login, dataset selection, `Cloud AI · openai/gpt-oss-20b` indicator & Groq disclosure, grouped aggregation + follow-up, evidence SQL & fingerprint, conversation persistence, report generation, PDF/CSV export links, and light/dark themes.

---

## 8. Restoring Gemini or Switching to Ollama

To restore **Google Gemini**:

```dotenv
LLM_PROVIDER=gemini
LLM_MODEL=gemini-3.5-flash-lite
```

To use **local Ollama** (no external cloud transmission):

```dotenv
LLM_PROVIDER=ollama
LLM_MODEL=qwen2.5:7b
```

Restart the backend after changing `backend/.env` and verify with `make llm-status`.
