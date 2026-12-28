# CohortProof — Final Submission Summary

> **Tagline:** *Every cohort. Every transformation. Every claim — traceable.*
> **Event:** Dumroo Hackathon 2026 — Problem 3: Mini Clinical Data Platform
> **Deployment Status:** **Cloud deployment is NOT yet complete.** All application code, hardening, documentation, and local verification (`280` passing tests on macOS Python `3.13.5`) are ready pending user commit/push, private GitHub artifact repository creation, and manual Render / Streamlit Community Cloud deployment.

---

## 1. Problem Statement

Transform four synthetic raw clinical CSV files (`patients.csv`, `conditions.csv`, `medications.csv`, `observations.csv` — `1,891,032` total rows, ~340 MB) into a clean, privacy-preserving analytical dataset that researchers can query safely, accurately answering:

> *"How many patients aged 18 or over when they started metformin, with type 2 diabetes, had at least one HbA1c above 5.7% after their first metformin date?"*

## 2. The CohortProof Solution

CohortProof combines reproducible clinical data engineering with cryptographic provenance and strict disclosure controls:

- Zero silent drops across ingestion and normalization (every rejection, nullified field, and anomaly is accounted for with PII-free reason codes).
- Strict storage separation between restricted source/staging data and the minimized, pseudonymized analytical DuckDB store.
- Dual-method research verification (parameterized 5-CTE DuckDB SQL cross-checked by an independent pure-Python evaluator).
- Aggregate-only FastAPI backend with immutable minimum cohort suppression (`>= 10`), rate limiting, query timeouts, and allowlisted provenance/demo endpoints.
- Read-only Streamlit + Plotly research command center connecting **exclusively** to the FastAPI backend (zero local DB, ledger, or secret dependency).

## 3. Architecture

```text
Raw Clinical CSVs (local restricted input folder)
  ├── 1. Ingestion (clintrace/ingestion.py)        → outputs/clintrace_staging.duckdb (restricted)
  ├── 2. Normalization (clintrace/normalization.py) → norm_* tables + rules_audit (restricted)
  ├── 3. Privacy Engine (clintrace/privacy.py)      → outputs/clintrace_clean.duckdb (pseudonymized)
  ├── 4. Research Engine (clintrace/research.py)    → SQL + independent Python verification
  ├── 5. Provenance Ledger (clintrace/provenance.py)→ outputs/provenance_ledger.json (schema v1.3.0)
  └── 6. Serving Layer
         ├── FastAPI (clintrace/api.py + clintrace/api_security.py) — read-only DuckDB, aggregate-only
         ├── Private Artifact Fetcher (scripts/fetch_artifacts.py)  — HTTPS GitHub API + SHA-256 verification
         ├── Synthetic Demo Runner (clintrace/sample_demo.py)       — isolated spawn process, ephemeral key
         └── Streamlit Dashboard (dashboard/app.py)                 — API-only client, strict allowlist validation
```

## 4. Data Pipeline Highlights

- **Ingestion (`clintrace/ingestion.py`):** Strict header/schema validation, binary UTF-8 handling, FK checks against `patients.Id`, removal/logging of `1,249` exact observation duplicates, preservation of semantic variants, and full row conservation (`1,891,032 = 1,889,783 + 1,249`).
- **Normalization (`clintrace/normalization.py`):** Literal `YYYY-MM-DD` calendar-date extraction (avoiding UTC→IST day shifts on `23.3%` of observations at `>= 18:30:00Z`), RxNorm generic drug mapping (`860975` metformin intact), `70` invalid medication `STOP < START` values nulled while preserving valid `START` dates, Globulin (`10834-0`) and eGFR (`33914-3`) kept strictly unpooled by unit/definition, `39` verified synonymous lab units normalized, and full HbA1c (`4548-4`) precision retained.
- **Provenance (`clintrace/provenance.py`):** Strict nested allowlist JSON ledger (`v1.3.0`) with SHA-256 fingerprints, UTC-only timestamps, 4-table reconciliation across ingestion/normalization/privacy, and `SUCCESS`/`PARTIAL`/`FAILED` status semantics.
- **Date-Shift Bonus (`clintrace/date_shift.py`):** Single-rename atomic synthetic date-shift harness with strict row-shape and FK checks; honestly documents the leap-day counterexample under exact calendar-birthday age eligibility (no universal invariance claim made).

## 5. Privacy & Security

- **Honest classification:** `pseudonymized` (`is_anonymized: false`). Stable `HMAC-SHA256` pseudonyms (`PT_<32hex>`) remain linkable across tables with the same secret key and are **not** equivalent to anonymization.
- **Data minimization:** Local 256-bit secret key (`secrets/pseudonym.key`, Git-ignored, mode `0600`) never enters DuckDB, logs, or APIs; direct identifiers, birth/death dates (after deriving `age_at_first_metformin`), encounter/payer IDs, demographics, financial fields, and free-text columns are dropped.
- **Serving safeguards:**
  - Immutable `MIN_COHORT_SIZE = 10` threshold; suppressed groups omit codes, descriptions, units, counts, and suppressed-group totals.
  - `/research/metformin-hba1c` suppresses every final count `< 10` (including `0`) and omits intermediate/duplicate counts.
  - Lab summaries expose robust `p25`/`median`/`p75`/`mean` only (raw `min`/`max` omitted).
  - Bounded HMAC-hashed rate limiter (non-evicting active quotas, overflow bucket, strict opt-in `X-Forwarded-For`), race-free DuckDB timeouts, and killable `spawn` child-process isolation for both research queries and the synthetic demo.
  - No arbitrary public CSV upload, no arbitrary SQL execution, and no patient-level endpoints.

## 6. Research Capabilities

- **Official Cohort Result (supplied synthetic dataset):** **`66`** distinct qualifying patients (`primary_sql == independent_python == 66`, observational count only — does not imply clinical efficacy or causation).
- **Interactive Aggregate Explorer (`GET /aggregate/diagnoses|medications|labs`):** Filterable aggregate views with strict `< 10` suppression, finite-number input checks, unit-separation warnings, and IQR visualizations.

## 7. Testing Evidence

Verified locally on macOS (`darwin`), Python `3.13.5`, `.venv/bin/pytest -v`:

- **Total:** **`280 passed, 0 failed, 0 skipped, 1 pre-existing warning`** (`StarletteDeprecationWarning` from `fastapi/testclient.py`).
- **Breakdown:** `test_adversarial.py` (`79`), `test_provenance.py` (`47`), `test_dashboard.py` (`44`), `test_fetch_artifacts.py` (`41`), `test_date_shift.py` (`24`), `test_api_security.py` (`16`), `test_sample_demo.py` (`7`), `test_privacy.py` (`6`), `test_ingestion.py` (`5`), `test_api.py` (`4`), `test_normalization.py` (`4`), `test_research.py` (`3`).
- Additional checks: `py_compile`, API/dashboard imports, `git diff --check`, and `.gitignore` verification pass cleanly.

## 8. Demo Workflow

1. Start the local FastAPI backend (`clintrace.cli serve` or `uvicorn clintrace.api:get_default_app --factory`) and Streamlit dashboard (`streamlit run dashboard/app.py`).
2. Walk through all six dashboard sections: **Overview** (KPIs, Verification Chain, live synthetic demo), **Data Pipeline**, **Data Quality**, **Privacy Center**, **Research Explorer** (including rare-drug `403` suppression and Globulin/eGFR unit separation), and **Provenance Ledger** (copyable SHA-256 digests and 3 reconciliation tables).
3. Click **Run Synthetic Pipeline Demo** to execute a fixed 18-patient (`12` qualifying) synthetic cohort across all five real pipeline stages inside an isolated child process with an ephemeral in-memory key — visually separate from the reference dataset.

## 9. Limitations & Next Steps

- **Cloud deployment not yet complete:** Requires committing/pushing Phase 10.2 changes, provisioning a separate private GitHub artifact repository (`clintrace_clean.duckdb` + `provenance_ledger.json`) with a read-only fine-grained PAT, and deploying manually to Render Free + Streamlit Community Cloud.
- **Linux cloud runtime not yet verified:** Local tests ran on macOS Python `3.13.5`; Render `manylinux` wheel installation, live `$PORT` binding, and cold-start timing remain to be verified after deployment.
- **Differencing risk:** Single-query threshold suppression (`>= 10`) reduces direct small-cell disclosure but does not prevent all overlapping-query differencing attacks.
- **Artifact swap atomicity:** Sequential `os.replace()` calls in `scripts/fetch_artifacts.py` are rollback-safe on application errors, not a single power-loss-atomic multi-file OS transaction.
- **Calendar-birthday invariance:** Exact calendar-birthday age eligibility preserves clinical meaning and cannot guarantee universal invariance under arbitrary non-4-year-cycle leap-day date shifts.
