# CohortProof — Architecture

> *Brand note:* Previously developed under the working name *ClinTrace*. Internal package (`clintrace/`), CLI (`python -m clintrace.cli`), DB filenames (`clintrace_staging.duckdb`, `clintrace_clean.duckdb`), and env vars remain unchanged for compatibility.

> Status: Updated through Phase 10.2e (deployment readiness verified locally; cloud deployment not yet executed).

## Design Goals

1. **Correctness first:** Exact calendar-date semantics, zero silent row drops, unit-aware normalization.
2. **Privacy by construction:** Direct identifiers never persist into the analytical store, logs, API responses, or dashboard.
3. **Simplicity & explainability:** Single Python package + DuckDB file + FastAPI + Streamlit. No microservices, Redis, Docker orchestration, or LLM calls.
4. **Reproducibility:** One-command CLI pipeline accepting `--input-dir` and writing deterministic outputs given the same local secret key.

## Planned Component Responsibilities

| Component | Planned Module | Responsibility |
| --- | --- | --- |
| CLI Entrypoint | `clintrace/cli.py` | One-command pipeline execution with configurable `--input-dir`, `--output-dir`, `--db-path`. |
| Configuration | `clintrace/config.py` | Paths, constants, suppression threshold (`MIN_COHORT_SIZE = 10`), schema definitions. |
| Ingestion | `clintrace/ingestion.py` | Validate headers/schemas, load CSVs into DuckDB staging, check patient FK, detect exact duplicates, record all rejections with reasons. |
| Normalization | `clintrace/normalization.py` | Calendar-date standardization (`YYYY-MM-DD`), medication generic-name extraction, lab unit standardization, blank/`"null"` handling, rule-impact counts. |
| Privacy Engine | `clintrace/privacy.py` | Local secret key generation/loading (outside Git), HMAC-SHA256 stable pseudonymous patient IDs, dropping/replacing direct identifiers, leak-check scanner. |
| Research Engine | `clintrace/research.py` | Parameterized/maintainable DuckDB SQL for the exact T2D + Metformin + HbA1c question and safe aggregate breakdown counts. |
| Provenance Ledger | `clintrace/provenance.py` | Dataset SHA-256 fingerprint, pipeline version, timestamps, counts, normalization rules, rejection breakdown, validation checks -> JSON ledger. |
| Date-Shift Bonus | `clintrace/date_shift.py` | Per-patient consistent calendar-day offset across all 4 CSVs (including birth/death dates) to verify query invariance. |
| Query API | `clintrace/api.py` | FastAPI aggregate-only endpoints (diagnosis, lab, drug, provenance, research summary) enforcing `MIN_COHORT_SIZE = 10`. |
| Dashboard | `dashboard/app.py` | Streamlit + Plotly UI reading safe aggregate artifacts/API only. |

## Planned Data Flow

1. **Raw CSVs** (`patients.csv`, `conditions.csv`, `medications.csv`, `observations.csv`) stay untouched on disk.
2. **Staging Schema (`raw_*`)** exists only inside an ephemeral/in-memory or staging build step during transformation so direct identifiers are never kept in the final analytical database.
3. **Rejection Log Table (`rejected_records`)** stores table name, source row number, rejection reason, and non-PII diagnostic metadata (no names, addresses, SSNs, or raw patient IDs; uses pseudonymous or hashed trace token if needed).
4. **Clean Analytical Tables** (`patients`, `conditions`, `medications`, `observations`, `normalization_audit`, `ingestion_summary`) contain only `patient_pseudo_id` and non-identifying/safe analytical columns.
5. **Serving Layer**: FastAPI and Streamlit read **only** from the clean analytical DuckDB store and aggregate provenance JSON.

## Actual Storage Separation (Implemented through Phase 3)

| Store | Path (Git-ignored) | Contents | Classification |
| --- | --- | --- | --- |
| Raw Source CSVs | `coherent-clinical-data-csv/` | Unmodified original clinical CSVs | **Restricted** |
| Staging / Normalization DB | `outputs/clintrace_staging.duckdb` (`199M`) | `stg_*`, `norm_*`, ingestion/normalization audit tables (contains direct IDs & `birth_date`) | **Restricted (pre-privacy)** |
| Local HMAC Secret Key | `secrets/pseudonym.key` (mode `0600`) | 256-bit random hex key for stable HMAC-SHA256 pseudonymization | **Secret — never commit/export** |
| Clean Analytical DB | `outputs/clintrace_clean.duckdb` (`17M`) | `clean_patients`, `clean_conditions`, `clean_medications`, `clean_observations`, `privacy_metadata` (NO direct IDs, NO mapping table, NO `birth_date`, NO key) | **Pseudonymized (NOT anonymized)** — requires aggregate-only access + `< 10` suppression |

## Research Query Engine (Implemented in Phase 4)

- **Module:** `clintrace/research.py` (`python -m clintrace.cli research --db-path outputs/clintrace_clean.duckdb --report-path outputs/research_report.json`)
- **Input:** `outputs/clintrace_clean.duckdb` **only**, opened strictly `read_only=True`. Rejects non-clean databases missing `clean_*` schemas.
- **Primary engine:** Parameterized 5-CTE DuckDB SQL (`t2d_patients` -> `first_metformin` -> `eligible_adults` -> `qualifying_hba1c` -> `final_qualifying_patients`).
- **Independent verifier:** Pure-Python evaluator over minimal single-table SELECT extracts (no shared SQL CTEs). Raises error and exits non-zero if counts disagree.
- **Output:** PII-free `outputs/research_report.json` with observational non-causal disclaimer and `< 10` suppression on diagnostic sub-counts.

## Aggregate Query API Endpoints (Implemented in Phases 5 & 10.2c)

- **Modules:** `clintrace/api.py`, `clintrace/api_security.py` (`uvicorn clintrace.api:get_default_app --factory --host 127.0.0.1 --port 8000` or `python -m clintrace.cli serve ...`)
- **Database mode:** Opens configured clean DuckDB (`CLINTRACE_CLEAN_DB_PATH`, default `outputs/clintrace_clean.duckdb`) strictly `read_only=True` per request; rejects symlinks, missing files, and staging DBs at startup.
- **Public hardening (`clintrace/api_security.py`):** Bounded HMAC-hashed sliding-window rate limiter (non-evicting active quotas, overflow bucket, opt-in trusted proxy CIDRs + rightmost `X-Forwarded-For` entry), race-free DuckDB query timeouts (`con.interrupt()` + lock/event coordination), memory/thread bounds, and `spawn` child-process deadline isolation for `/research/metformin-hba1c`.
- **Implemented endpoints:**
  - `GET /health` — Service status, DB read-only mode, `is_anonymized: false`, `min_cohort_size: 10`; returns `503` on DB failure/timeout.
  - `GET /privacy/policy` — Pseudonymization vs anonymization note, omitted sensitive fields, rate-limiting status, cumulative-query/differencing risk summary.
  - `GET /provenance` — Loads `CLINTRACE_PROVENANCE_PATH` (default `outputs/provenance_ledger.json`, 2 MiB safety cap, symlink rejected), verifies via `validate_ledger()`, and returns **only** the explicitly allowlisted public schema (`serialize_public_provenance()`). Fails closed with `503` (`PROVENANCE_UNAVAILABLE`) or `500` (`PROVENANCE_INVALID`).
  - `GET /research/metformin-hba1c` — Executes `run_research_query()` dynamically inside a killable `spawn` child process against clean DB; suppresses **every** final result `< min_cohort_size` (including `0`) with HTTP `403`; returns only the 8 public summary/verification fields (no `intermediate_diagnostics`, `primary_sql_count`, or `independent_verification_count`).
  - `GET /aggregate/diagnoses` — Aggregate diagnosis counts (`code`, `search`, `limit`); HTTP `403` `COHORT_SUPPRESSED` for targeted `< 10`; SQL `HAVING` omits `< 10` groups (zero metadata or `suppressed_groups` count leaked).
  - `GET /aggregate/medications` — Aggregate medication counts (`code`, `generic_name`, `search`, `limit`); HTTP `403` for targeted `< 10`; SQL `HAVING` omits `< 10` groups.
  - `GET /aggregate/labs` — Unit-safe lab summaries (`code`, `unit`, `gt`, `lt`, `limit`) returning `p25`/`median`/`p75`/`mean` (raw `min`/`max` omitted); SQL `HAVING` omits `< 10` groups; unit separation & generic warnings for `AMBIGUOUS_UNIT_LABEL` and `DISTINCT_CLINICAL_DEFINITION`.
  - `POST /demo/run-sample-pipeline` — Strictly rejects query parameters, file uploads, and non-empty request bodies via bounded streaming check; executes `clintrace/sample_demo.py` (fixed synthetic 4-CSV cohort, ephemeral in-memory key, isolated `spawn` child process with hard SIGTERM→SIGKILL+reap) via `run_in_threadpool()`, returning an explicitly allowlisted public summary (`serialize_public_sample_result()`).

## Deployment Artifact Retrieval & API-Only Frontend (Phases 10.2b & 10.2d)

- **Artifact downloader (`scripts/fetch_artifacts.py`):** Retrieves `clintrace_clean.duckdb` and `provenance_ledger.json` from a separate private GitHub repository using HTTPS-only `api.github.com`, fine-grained read-only PAT, redirect host allowlisting, `O_NOFOLLOW | O_EXCL` staging files, streaming SHA-256 verification (`hmac.compare_digest`), `0o444` mode, sanitized exceptions, and rollback-safe sequential `os.replace()` promotion with recovery backup preservation.
- **Dashboard (`dashboard/app.py`, `dashboard/data_loader.py`, `dashboard/charts.py`, `dashboard/theme.py`):** Connects **exclusively** to FastAPI endpoints (`CLINTRACE_API_URL` env → `st.secrets` → `http://127.0.0.1:8000`) with zero direct DuckDB, local ledger, or secret dependency. Enforces exact nested allowlists on `/provenance` and `/demo/run-sample-pipeline` responses (with `isinstance(v, str)` guards before enum checks and `OverflowError`-safe finite-number validation), defensive chart validation (`P25 <= median <= P75`, non-negative ints, no bools/NaN/Inf), and neutral `API SNAPSHOT` freshness labeling.

