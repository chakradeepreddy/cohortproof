<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="dashboard/assets/cohortproof_logo_dark.svg" />
    <source media="(prefers-color-scheme: light)" srcset="dashboard/assets/cohortproof_logo_light.svg" />
    <img alt="CohortProof" src="dashboard/assets/cohortproof_logo_light.svg" width="260" />
  </picture>
</p>

<h3 align="center">Every cohort. Every transformation. Every claim — traceable.</h3>

<p align="center">
  Privacy-first clinical data engineering, verifiable provenance, and aggregate-only research intelligence.<br />
  Built for Dumroo Hackathon 2026 — Problem 3: Mini Clinical Data Platform.
</p>

<p align="center">
  <a href="https://youtu.be/X6qUqy-r94k"><img alt="Demo Video" src="https://img.shields.io/badge/Demo_Video-Watch-DC2626?style=flat-square" /></a>
  <a href="https://cohortproof.streamlit.app/"><img alt="Live Dashboard" src="https://img.shields.io/badge/Dashboard-Live_App-0D7C7B?style=flat-square" /></a>
  <a href="https://cohortproof.onrender.com/docs"><img alt="API Docs" src="https://img.shields.io/badge/API_Docs-OpenAPI-0B1220?style=flat-square" /></a>
  <img alt="Python 3.13.5" src="https://img.shields.io/badge/Python-3.13.5-0B1220?style=flat-square" />
  <img alt="DuckDB 2.0.1" src="https://img.shields.io/badge/DuckDB-2.0.1-0D7C7B?style=flat-square" />
  <img alt="FastAPI 0.169.0" src="https://img.shields.io/badge/FastAPI-0.169.0-0D7C7B?style=flat-square" />
  <img alt="Streamlit 1.69.0" src="https://img.shields.io/badge/Streamlit-1.69.0-0B1220?style=flat-square" />
</p>

> **Compatibility note:** Originally started under the working name *ClinTrace*. The internal Python package (`clintrace/`), CLI entrypoint (`python -m clintrace.cli`), database filenames (`clintrace_staging.duckdb`, `clintrace_clean.duckdb`), and environment variables (`CLINTRACE_*`) intentionally keep those identifiers for compatibility.

---

## Table of Contents

- [Live Demo](#live-demo)
- [Problem Statement](#problem-statement)
- [Our Solution](#our-solution)
- [Architecture](#architecture)
- [Technology Stack](#technology-stack)
- [Privacy and Security](#privacy-and-security)
- [Research Demonstration](#research-demonstration)
- [Dataset and Pipeline Results](#dataset-and-pipeline-results)
- [Dashboard Features](#dashboard-features)
- [CLI Usage](#cli-usage)
- [API Documentation](#api-documentation)
- [Installation and Local Setup](#installation-and-local-setup)
- [Deployment Overview](#deployment-overview)
- [Testing](#testing)
- [Limitations and Future Improvements](#limitations-and-future-improvements)
- [Project Status and Documentation](#project-status-and-documentation)

---

## Live Demo

| Surface | URL | Purpose |
| --- | --- | --- |
| **Demo Video** | [youtu.be/X6qUqy-r94k](https://youtu.be/X6qUqy-r94k) | Walkthrough of CohortProof pipeline, privacy safeguards, and dashboard |
| **Research Dashboard** | [cohortproof.streamlit.app](https://cohortproof.streamlit.app/) | Six-page interactive command center backed exclusively by the public API |
| **Query API** | [cohortproof.onrender.com](https://cohortproof.onrender.com) | Read-only, aggregate-only FastAPI service (`MIN_COHORT_SIZE = 10`) |
| **OpenAPI Docs** | [cohortproof.onrender.com/docs](https://cohortproof.onrender.com/docs) | Interactive schema explorer for all public endpoints |

**What you can explore live:**
- Review row conservation, data-quality flags, and rejection accounting across `1,891,032` synthetic clinical rows.
- Inspect the verified reference cohort result (**`66`** distinct qualifying patients) alongside SQL + Python cross-check status.
- Run aggregate diagnosis, medication, and laboratory queries — including rare-cohort `HTTP 403 COHORT_SUPPRESSED` refusals and separated Globulin/eGFR units.
- Trigger **Run Synthetic Pipeline Demo** (`POST /demo/run-sample-pipeline`) to execute a fixed 18-patient fictional cohort through all five real pipeline stages inside an isolated process with an ephemeral key.
- Inspect and download the allowlisted public provenance JSON with SHA-256 fingerprints.

> **Free-tier notice:** The API runs on Render's free tier and may sleep after periods of inactivity. The first request after idle can take roughly 30–60 seconds to wake up; the dashboard surfaces a retryable wake-up banner automatically when a remote service is starting. No uptime or latency guarantees are implied.

---

## Problem Statement

Clinical research datasets routinely fail on trustworthiness long before a model or statistic is computed:

- **Heterogeneous raw exports:** Dates mix plain calendar strings and UTC timestamps (where naive timezone conversion shifts dates by a day), medications mix generic and branded descriptions, and lab codes carry ambiguous or conflicting units.
- **Silent data loss:** Dropping malformed rows, invalid stop dates, or duplicates without a reconciliation ledger makes cohort counts impossible to audit.
- **Direct identifier exposure:** Names, SSNs, addresses, birthdates, encounter/payer IDs, and free-text notes cannot safely persist into researcher-facing stores or APIs.
- **Non-reproducible claims:** A single headline cohort number without an independent verifier, pinned configuration, or cryptographic artifact hash cannot be audited or reproduced.
- **Unsafe analytics APIs:** Returning patient rows, raw `min`/`max` values, small-cell counts, or metadata for suppressed groups enables re-identification and inference attacks.

CohortProof addresses these challenges as one cohesive, testable engineering pipeline — strictly on **synthetic clinical data**.

---

## Our Solution

CohortProof separates raw/restricted staging from researcher-facing analytical serving and enforces explicit invariants at every stage:

1. **Ingestion and accounting (`clintrace/ingestion.py`)** — Validates headers/schemas, handles UTF-8 errors explicitly (header and mid-file), verifies patient foreign keys against `patients.Id`, removes and logs exact observation duplicates, preserves semantic variants with flags, and enforces row conservation (`rows_read = rows_accepted + rows_rejected`).
2. **Normalization (`clintrace/normalization.py`)** — Extracts literal `YYYY-MM-DD` calendar dates with zero timezone conversion, maps medications to generic names with RxNorm rules, preserves valid `START` dates when `STOP < START` (nullifying only the invalid `STOP`), keeps incompatible lab units/definitions strictly separated (Globulin `10834-0`, eGFR `33914-3`), normalizes verified synonymous units, and records `rules_audit` counts.
3. **Privacy-preserving pseudonymization (`clintrace/privacy.py`)** — Generates stable `HMAC-SHA256` pseudonyms (`PT_<32hex>`) using a separate 256-bit local secret key (never stored in DuckDB or Git), derives `age_at_first_metformin`, strips direct identifiers, dates, demographics, financial fields, and free-text columns into a separate minimized DuckDB store, and runs schema/value/secret/reproducibility leak scans.
4. **Research query execution (`clintrace/research.py`)** — Evaluates the cohort question solely against `clean_*` tables using a parameterized 5-CTE DuckDB SQL query cross-checked by an independent pure-Python evaluator. Fails loudly if counts disagree.
5. **Provenance generation and verification (`clintrace/provenance.py`)** — Produces a schema `v1.3.0` strict-allowlist JSON ledger with SHA-256 fingerprints of inputs, non-secret config, and the clean database (`clean_database` logical label), UTC-only timestamps, and independent three-stage table reconciliation (`SUCCESS` / `PARTIAL` / `FAILED`).
6. **Aggregate-only API and dashboard (`clintrace/api.py`, `clintrace/api_security.py`, `dashboard/`)** — Serves read-only aggregate queries with immutable `< 10` suppression, rate limiting, query timeouts, allowlisted `GET /provenance`, and an isolated synthetic demo endpoint (`POST /demo/run-sample-pipeline`), consumed by a six-page Streamlit dashboard with zero direct database or secret dependency.

---

## Architecture

### Local Pipeline vs. Deployed Public Architecture

```mermaid
flowchart TB
    subgraph LOCAL["Local Data Pipeline (Restricted Environment)"]
        CSV["Synthetic Clinical CSVs\n(patients, conditions, medications, observations)"]
        ING["1. Ingestion Engine\n(clintrace/ingestion.py)"]
        NORM["2. Normalization Engine\n(clintrace/normalization.py)"]
        STG[("Restricted Staging DuckDB\n(stg_* and norm_*)")]
        KEY["Local 256-bit HMAC Key\n(secrets/pseudonym.key, Git-ignored)"]
        PRIV["3. Privacy Engine\n(clintrace/privacy.py)"]
        CLEAN[("Clean Analytical DuckDB\n(clintrace_clean.duckdb)")]
        RES["4. Research Query Engine\n(SQL + Independent Python)"]
        PROV["5. Provenance Ledger\n(provenance_ledger.json v1.3.0)"]

        CSV --> ING --> STG
        STG --> NORM --> STG
        STG --> PRIV
        KEY -. "HMAC-SHA256" .-> PRIV
        PRIV --> CLEAN
        CLEAN --> RES
        CSV -. "SHA-256" .-> PROV
        CLEAN -. "SHA-256" .-> PROV
        RES --> PROV
    end

    subgraph ARTIFACTS["Private Artifact Repository (GitHub)"]
        PVT["Only 2 Verified Files:\nclintrace_clean.duckdb\nprovenance_ledger.json"]
    end

    subgraph DEPLOYED["Deployed Public Architecture"]
        FETCH["Artifact Fetcher\n(scripts/fetch_artifacts.py\nSHA-256 + read-only PAT)"]
        API["FastAPI Backend (Render)\nRead-only DuckDB | Min Cohort >= 10\nRate Limits | Query Timeouts"]
        DEMO["Isolated Synthetic Demo\n(clintrace/sample_demo.py\nspawn process + ephemeral key)"]
        UI["Streamlit Dashboard\n(dashboard/app.py\nAPI-only, 6 pages)"]

        FETCH --> API
        API --> DEMO
        API <-->|"HTTPS JSON (Aggregate Only)"| UI
    end

    CLEAN -. "Manual upload\n(never public repo)" .-> PVT
    PROV -. "Manual upload\n(never public repo)" .-> PVT
    PVT -->|"HTTPS + Bearer PAT"| FETCH
```

> **Note:** Raw CSVs, `clintrace_staging.duckdb`, `secrets/pseudonym.key`, and generated artifacts are never committed to the public repository.

---

## Technology Stack

| Layer | Technology | Version (pinned) | Responsibility |
| --- | --- | --- | --- |
| **Language** | Python | `3.13.5` (`.python-version`) | Core pipeline, CLI, backend, and frontend |
| **Analytical Store** | DuckDB | `2.0.1` | Staging, normalization, minimized analytical store, and read-only SQL queries |
| **API Backend** | FastAPI + Uvicorn | `0.169.0` / `0.58.0` | Aggregate-only HTTP API, OpenAPI docs, ASGI serving |
| **Validation & HTTP** | Pydantic + HTTPX | `2.14.4` / `0.29.0` | Request/response schemas, dashboard API client, private GitHub artifact fetcher |
| **Frontend UI** | Streamlit | `1.69.0` | Six-page research command center and caching |
| **Visualization** | Plotly | `7.3.0` | Interactive ingestion, quality, aggregate, and lab IQR charts |
| **Testing** | Pytest | `9.2.0` | Unit, integration, adversarial, security, provenance, and `AppTest` UI suites |

*(No Pandas, Docker, Redis, or external databases are used in this repository.)*

---

## Privacy and Security

> **Important:** **Pseudonymized data is NOT anonymized data.** Stable `HMAC-SHA256` tokens remain linkable across all four tables and across reruns with the same secret key. Aggregate-only access and minimum cohort suppression remain mandatory.

Implemented controls verified in source code and automated tests:

- **Stable keyed pseudonymization:** `HMAC-SHA256` using a cryptographically random 256-bit local key (`secrets/pseudonym.key`, mode `0600`, Git-ignored) or `CLINTRACE_PSEUDO_KEY` — derived from `patients.Id` (never SSN). The key is never stored in DuckDB, logs, or API responses. No reversible ID-mapping table is retained.
- **Deliberate data minimization:** Removes `15` direct-identifier columns (`50` total columns excluded across tables), including names, SSN, driver's license, passport, address, geo-coordinates, encounter/payer IDs, demographics, financial fields, free-text values, and original birth/death dates (after deriving `age_at_first_metformin`).
- **Aggregate-only public API:** Zero patient-level endpoints, zero pseudonym exposure (`PT_*`), zero arbitrary SQL, and zero arbitrary CSV uploads.
- **Immutable minimum cohort suppression (`>= 10`):**
  - `create_app()` refuses any configured threshold below `10`.
  - Breakdown endpoints filter strictly via `HAVING COUNT(DISTINCT patient_pseudo_id) >= ?`, omitting suppressed groups' codes, descriptions, names, units, flags, and suppressed-group totals.
  - Targeted queries matching `< 10` return generic `HTTP 403 COHORT_SUPPRESSED`.
  - `GET /research/metformin-hba1c` suppresses every final count `< 10` (including `0`) and omits intermediate/duplicate counts.
  - Lab summaries expose robust `p25`, `median`, `p75`, and `mean` only — raw `min` and `max` are omitted.
- **Read-only DuckDB & input hardening:** Opens analytical DB strictly `read_only=True`, rejects symlinks and staging schemas at startup, uses parameterized SQL predicates, validates finite numeric bounds (`422` on `NaN`/`Inf`/`gt >= lt`), and strips internal paths/tracebacks from errors.
- **Public API abuse protection (`clintrace/api_security.py`):**
  - Thread-safe, memory-bounded, HMAC-hashed sliding-window rate limiter with non-evicting active buckets and a shared conservative overflow bucket:
    - `aggregate`: `30` req / `60s` (`unknown`: `15`, `overflow`: `5`)
    - `research`: `15` req / `60s` (`unknown`: `5`, `overflow`: `2`)
    - `provenance`: `30` req / `60s` (`unknown`: `10`, `overflow`: `5`)
    - `demo`: `2` req / `60s` (`unknown`: `1`, `overflow`: `1`)
  - `X-Forwarded-For` is ignored unless both `CLINTRACE_TRUST_PROXY_HEADERS=1` and the direct socket peer matches `CLINTRACE_TRUSTED_PROXY_CIDRS` (single header, rightmost entry only).
  - Race-free DuckDB query timeouts (`5.0s` default, max `30.0s`) using `con.interrupt()` coordinated under a lock; killable `spawn` child-process deadlines for `/research/metformin-hba1c` and `/demo/run-sample-pipeline`.
  - Bounded streaming request-body rejection on `POST /demo/run-sample-pipeline` (never buffers oversized/chunked payloads).
- **Allowlisted provenance & artifact integrity:**
  - `scripts/fetch_artifacts.py` uses HTTPS-only GitHub API (`Authorization: Bearer`, read-only Contents PAT), host-allowlisted redirects with cross-host auth stripping, `O_NOFOLLOW | O_EXCL` staging files, streaming SHA-256 verification (`hmac.compare_digest`), `chmod 0444`, sanitized exceptions, and rollback-safe sequential promotion.
  - Both `GET /provenance` and the dashboard enforce exact nested key/type allowlists (rejecting unhashable JSON enums, oversized integers, unexpected keys, `is_anonymized: true`, and suppressed-count leaks).

**No regulatory or clinical certification is claimed.** CohortProof is not HIPAA-certified, GDPR-certified, or clinically validated, and single-query threshold suppression alone does **not** prevent every possible overlapping-query or differencing attack.

---

## Research Demonstration

**Official question:**
> *"How many patients aged 18 or over when they started metformin, with type 2 diabetes, had at least one HbA1c above 5.7% after their first metformin date?"*

| Criterion | Verified Implementation Rule (`clintrace/research.py`) |
| --- | --- |
| **Type 2 Diabetes** | SNOMED `44054006` on any date |
| **Metformin Exposure** | RxNorm `860975` — earliest valid `start_date` per patient |
| **Adult Eligibility** | `age_at_first_metformin >= 18` (exact completed calendar-birthday years) |
| **HbA1c Measurement** | LOINC `4548-4`, unit `%`, finite numeric value strictly `> 5.7` |
| **Temporal Ordering** | HbA1c `observation_date` **strictly after** (`>`) first metformin `start_date` |

**Verified reference result (supplied synthetic dataset):**

- **Qualifying distinct patients:** **`66`**
- **Primary DuckDB SQL (`5`-CTE query):** `66`
- **Independent pure-Python verifier:** `66`
- **Agreement / validation status:** `verification_agreed: True` (`PASSED`)

> *This result is an observational cohort count derived from synthetic clinical data. It does NOT establish clinical efficacy, causation, or any effect of metformin on HbA1c.*

---

## Dataset and Pipeline Results

All figures below come from the **supplied synthetic clinical dataset** (~340 MB extracted) and verified stage outputs:

| Table | Rows Read | Rows Accepted | Rows Rejected | Rejection Reason |
| --- | ---: | ---: | ---: | --- |
| `patients.csv` | `3,539` | `3,539` | `0` | — |
| `conditions.csv` | `35,874` | `35,874` | `0` | — |
| `medications.csv` | `371,210` | `371,210` | `0` | — |
| `observations.csv` | `1,480,409` | `1,479,160` | `1,249` | `EXACT_DUPLICATE_ROW: 1,249` |
| **Total** | **`1,891,032`** | **`1,889,783`** | **`1,249`** | **100% conserved** |

Notable normalization & data-quality actions (preserved/flagged, never silently discarded):

| Action / Anomaly | Affected Rows | Handling |
| --- | ---: | --- |
| Exact duplicate observations removed | `1,249` | Removed during ingestion and logged with reason code |
| Medications mapped by exact RxNorm code | `98,083` | Mapped to verified generic name |
| Medications cleaned by deterministic rules | `271,696` | Normalized case/whitespace/brand syntax |
| Ambiguous brand-only medications | `1,431` | Preserved with `generic_name = NULL` |
| eGFR (`33914-3`) distinct definitions | `31,804` | Kept strictly separated (`include_in_combined_unit_agg = FALSE`) |
| Globulin (`10834-0`) ambiguous unit labels | `12,783` | Preserved unconverted and flagged (`AMBIGUOUS_UNIT_LABEL`) |
| Literal `"null"` units coerced | `1,539` | Converted to SQL `NULL` |
| Semantic duplicate variants preserved | `93` meds / `22` obs | Retained with diagnostic flags |
| Invalid medication `STOP < START` | `70` | Valid `START` kept; invalid `STOP` set to `NULL` |
| Synonymous lab units normalized | `39` | Equivalent units harmonized without altering numeric values |

*No real patient records are included in or processed by this project.*

---

## Dashboard Features

Live app: **[cohortproof.streamlit.app](https://cohortproof.streamlit.app/)** — connects exclusively to the FastAPI backend with client-side allowlist validation, responsive layout, custom local SVG branding, and restrained CSS transitions (`prefers-reduced-motion` supported).

| Page | Implemented Capabilities |
| --- | --- |
| **Overview** | Backend status & `API SNAPSHOT` freshness line, 4-node Verification Chain, core KPIs from `GET /provenance`, 4-stage lineage strip, **Run Synthetic Pipeline Demo** panel (`POST /demo/run-sample-pipeline`), reference research proof card, and trust/traceability summary |
| **Data Pipeline** | Explicitly labeled static architecture diagram (*not live telemetry*) plus verified stage-by-stage cards from `GET /provenance` |
| **Data Quality** | Ingestion volume stacked bar chart, log-scaled normalization/quality actions chart, rejection & anomaly reason table, and per-table normalization reconciliation |
| **Privacy Center** | Pseudonymization-vs-anonymization notice, algorithm/threshold/excluded-column KPIs, validation check statuses, excluded categories from `GET /privacy/policy`, and differencing-risk note |
| **Research Explorer** | Official question spotlight with criteria & observational disclaimer, plus filterable **Diagnoses**, **Medications**, and **Laboratory Summaries** tabs (with finite `Value >` checks, unit-safety warnings, aggregate bar charts, and IQR/median plots) |
| **Provenance Ledger** | Public run metadata, individual copyable full SHA-256 digests (`config`, `source_dataset`, `clean_database`), 3 reconciliation tables (ingestion, normalization, privacy), research verification table, and downloadable allowlisted JSON |

---

## CLI Usage

Module entrypoint: `python -m clintrace.cli` (defined in `clintrace/cli.py`).

### End-to-End Pipeline (Single Command)

Run all five stages sequentially (`ingest` → `normalize` → `privatize` → `research` → `provenance`) on any folder containing the four clinical CSV files:

```bash
python -m clintrace.cli run \
  --input-dir "./coherent-clinical-data-csv" \
  --outputs-dir "./cli-test-output"
```

Optional flag: `--key-path /path/to/pseudonym.key` (defaults to `secrets/pseudonym.key`; respects `CLINTRACE_PSEUDO_KEY` without printing secrets).

**Safety guarantees of `run`:**
- Verifies `--input-dir` exists and contains all four required CSVs (`patients.csv`, `conditions.csv`, `medications.csv`, `observations.csv`).
- Refuses to write if `--outputs-dir` equals or is inside `--input-dir`, or if `--outputs-dir` already exists (empty, non-empty, or symlink).
- Refuses `--key-path` placed inside `--input-dir` or `--outputs-dir`.
- Fails fast on any stage exception or non-`SUCCESS` status (`SchemaValidationError` → exit `2`; other failures → exit `1`; provenance `PARTIAL` → exit `2`; `SUCCESS` → exit `0`).
- Preserves partial artifacts in newly created `--outputs-dir` for inspection on mid-run failure and prints the exact directory to `stderr` (never touches pre-existing user directories).

Outputs created in `--outputs-dir`: `clintrace_staging.duckdb`, `ingestion_report.json`, `normalization_report.json`, `clintrace_clean.duckdb`, `privacy_report.json`, `research_report.json`, and `provenance_ledger.json`.

### Individual Subcommands

| Subcommand | Required / Key Arguments | Purpose |
| --- | --- | --- |
| `ingest` | `--input-dir` (req), `--db-path`, `--report-path` | Load & validate 4 CSVs into restricted DuckDB staging |
| `normalize` | `--db-path`, `--report-path` | Normalize `stg_*` VARCHAR tables into `norm_*` |
| `privatize` | `--staging-db-path`, `--clean-db-path`, `--key-path`, `--report-path` | Pseudonymize & minimize into clean analytical DuckDB |
| `research` | `--db-path`, `--report-path` | Run SQL + independent Python research verification |
| `provenance` | `--outputs-dir`, `--input-dir` (opt), `--clean-db-path` (opt), `--ledger-path` | Generate schema `v1.3.0` provenance ledger (`0`=`SUCCESS`, `2`=`PARTIAL`, `1`=`FAILED`) |
| `serve` | `--db-path`, `--host` (`127.0.0.1`), `--port` (`8000`) | Start the aggregate-only FastAPI server |
| `run` | `--input-dir` (req), `--outputs-dir`, `--key-path` | Orchestrate all 5 pipeline stages end to end |

---

## API Documentation

Base URL (live): `https://cohortproof.onrender.com` — Interactive docs: [`/docs`](https://cohortproof.onrender.com/docs).

All endpoints return **aggregate or allowlisted metadata only** — never patient rows or pseudonyms.

| Method & Path | Query Parameters / Body | Response Summary |
| --- | --- | --- |
| `GET /health` | None | `200` `{status, pipeline_version, database_mode, is_anonymized, min_cohort_size}` or `503` on DB timeout/unavailable |
| `GET /privacy/policy` | None | Policy flags (`pseudonymization_is_anonymization: false`, `min_cohort_size: 10`, `raw_min_max_suppressed: true`, `rate_limiting_enabled: true`), `omitted_sensitive_fields`, and `cumulative_query_risk_summary` |
| `GET /provenance` | None | Strictly allowlisted public provenance projection (`schema_version`, `overall_status`, `fingerprints`, `non_secret_config`, `ingestion_summary`, `normalization_summary`, `privacy_summary`, `research_verification`, `integrity_note`); omits raw filenames, per-file hashes, and `run_id` |
| `GET /research/metformin-hba1c` | None | `200` `{research_question, clinical_codes, qualifying_patient_count, verification_agreed, verification_method, observational_disclaimer, pipeline_version, min_cohort_size}` or `403 COHORT_SUPPRESSED` when `< 10` (incl. `0`) |
| `GET /aggregate/diagnoses` | `code` (exact, ≤64), `search` (≤100), `limit` (`1–200`, default `50`) | `{query_type, min_cohort_size, returned_groups, results[]}` (`HAVING >= 10`; targeted `< 10` → `403`) |
| `GET /aggregate/medications` | `code` (≤64), `generic_name` (≤120), `search` (≤100), `limit` (`1–200`, default `50`) | Same aggregate envelope with `medication_code`, `generic_name`, `mapping_method`, counts |
| `GET /aggregate/labs` | `code` (≤64), `unit` (≤64), `gt` (finite float), `lt` (finite float, `gt < lt`), `limit` (`1–200`, default `50`) | Same envelope plus `raw_min_max_exposed: false`, `p25`/`median`/`p75`/`mean`, `unit_quality_flag`, and `unit_safety_warning` |
| `POST /demo/run-sample-pipeline` | **Empty body, zero query params, no uploads** | Runs fixed 18-patient (`12` qualifying) synthetic dataset in isolated `spawn` child process with ephemeral key; returns `run_mode: "SYNTHETIC_SAMPLE"`, `is_reference_dataset: false`, summaries, and allowlisted `provenance_summary` (`409` busy, `422` body/params, `429` rate limit, `504` timeout) |

---

## Installation and Local Setup

### Prerequisites
- Python `3.13.5` (see `.python-version`)
- A local folder containing the four synthetic CSV files (`patients.csv`, `conditions.csv`, `medications.csv`, `observations.csv`) if running the full pipeline locally (raw CSVs are not committed to Git).

### Setup

```bash
git clone https://github.com/chakradeepreddy/cohortproof.git
cd cohortproof

python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

### Run Pipeline, API, and Dashboard Locally

```bash
# 1. Run the complete 5-stage pipeline into a new output directory
python -m clintrace.cli run \
  --input-dir "./coherent-clinical-data-csv" \
  --outputs-dir "./cli-test-output"

# 2. Terminal 1 — Start the FastAPI backend (http://127.0.0.1:8000)
.venv/bin/python -m clintrace.cli serve \
  --db-path outputs/clintrace_clean.duckdb \
  --host 127.0.0.1 \
  --port 8000

# 3. Terminal 2 — Start the Streamlit dashboard (http://127.0.0.1:8501)
CLINTRACE_API_URL=http://127.0.0.1:8000 \
  .venv/bin/streamlit run dashboard/app.py \
  --server.address 127.0.0.1 \
  --server.port 8501
```

---

## Deployment Overview

CohortProof is deployed across free-tier services using a **separate private GitHub artifact repository** so the public code repo never contains DuckDB files, raw CSVs, or keys:

- **Private artifact repo:** Stores only `clintrace_clean.duckdb` and `provenance_ledger.json`, pinned by an immutable 40-char commit SHA and verified at boot with SHA-256 (`hmac.compare_digest`) using a fine-grained PAT (`Contents: Read-only`).
- **Backend (Render Free):**
  - Build: `pip install -r requirements-api.txt`
  - Start: `python scripts/fetch_artifacts.py && uvicorn clintrace.api:get_default_app --factory --host 0.0.0.0 --port $PORT`
  - Required env vars: `CLINTRACE_ARTIFACT_REPO`, `CLINTRACE_ARTIFACT_REF`, `CLINTRACE_ARTIFACT_TOKEN`, `CLINTRACE_CLEAN_DB_SHA256`, `CLINTRACE_PROVENANCE_SHA256`, `CLINTRACE_ARTIFACTS_DIR`, `CLINTRACE_CLEAN_DB_PATH`, `CLINTRACE_PROVENANCE_PATH`.
  - Optional env vars: `CLINTRACE_ARTIFACT_TIMEOUT_SECONDS` (`60`), `CLINTRACE_QUERY_TIMEOUT_SECONDS` (`5.0`), `CLINTRACE_TRUST_PROXY_HEADERS` (`0`), `CLINTRACE_TRUSTED_PROXY_CIDRS`.
- **Frontend (Streamlit Community Cloud):**
  - Main file: `dashboard/app.py` (dependencies from `requirements.txt`).
  - Configured via `CLINTRACE_API_URL` (env var or Streamlit secrets; defaults to `http://127.0.0.1:8000` locally).

> **Atomicity note:** `scripts/fetch_artifacts.py` stages and checksum-verifies both files before promotion using rollback-safe sequential `os.replace()` calls (preserving backups on incomplete rollback). POSIX cannot atomically swap two distinct filenames in a single syscall; re-running the fetcher restores consistency after an abrupt kill or power loss.

---

## Testing

Run the complete automated test suite:

```bash
./.venv/bin/pytest -q
```

**Latest verified run:** `288 passed, 1 warning` *(pre-existing `StarletteDeprecationWarning` from `fastapi/testclient.py`)*.

| Test File | Tests | Scope |
| --- | ---: | --- |
| `tests/test_adversarial.py` | `79` | Malformed CSVs, header & mid-file UTF-8, invalid dates/units/`NaN`/`Inf`, orphan FKs, compound forbidden-column detection, clean-DB PII scans, SQLi/`422`, recovery |
| `tests/test_provenance.py` | `47` | Strict nested allowlists, `SUCCESS`/`PARTIAL`/`FAILED`, config/hash recomputation, 3-stage reconciliation, UTC-only timestamps, tamper detection |
| `tests/test_dashboard.py` | `46` | API URL priority, proxy/timeout policy, cold-start/`429`/`403`/`422`/`500` handling, strict `/provenance` & sample payload validation (unhashable enums, `10**10000`), chart validation, SVG asset & CSS reduced-motion checks, 6-page `AppTest` |
| `tests/test_fetch_artifacts.py` | `41` | Env validation, redirect/auth stripping, streaming SHA-256, rollback-safe promotion, backup preservation, sanitized exceptions |
| `tests/test_date_shift.py` | `24` | Synthetic date-shift invariance harness, single-rename atomicity, leap-day counterexample, FK/shape checks |
| `tests/test_api_security.py` | `16` | Rate limiter (non-evicting, spoofed XFF, concurrency), atomic DuckDB timeouts, process-isolated research deadline, bounded demo body rejection, public serializers |
| `tests/test_cli_run.py` | `6` | End-to-end `run` orchestrator on alternate temp folders, fail-fast Stage 1/2/3/5 errors, non-overwrite & partial-output preservation |
| `tests/test_privacy.py` | `6` | HMAC determinism, key isolation, birthday/leap age boundaries, leak checks, idempotency |
| `tests/test_ingestion.py` | `5` | Schema/FK/duplicate/conservation checks and real-dataset ingestion |
| `tests/test_api.py` | `4` | Immutable threshold `>= 10`, zero suppressed-group metadata, research suppression boundaries, clean-DB immutability |
| `tests/test_normalization.py` | `4` | Literal calendar-date boundaries (`18:29:59Z`/`18:30:00Z`), drug mapping, unit-safety rules |
| `tests/test_research.py` | `3` | All 22 cohort edge cases, staging rejection, real clean-DB verification (`66`) |
| `tests/test_sample_demo.py` | `7` | Isolated 5-stage synthetic runner, `secret_key` isolation, SIGTERM→SIGKILL reap, lock retention |

---

## Limitations and Future Improvements

### Current Limitations
- **Synthetic data only:** All datasets and metrics are synthetic; no real patient data or clinical validation is involved.
- **Pseudonymization ≠ anonymization:** Keyed `HMAC-SHA256` tokens remain linkable if the secret key is compromised.
- **Differencing risk:** Single-query cohort suppression (`>= 10`) does not prevent every overlapping-query or numeric-threshold differencing attack.
- **Observational research only:** The `66`-patient count does not establish causality or treatment efficacy.
- **Calendar-birthday date-shift boundary:** [`clintrace/date_shift.py`](clintrace/date_shift.py) preserves clinical calendar-birthday age eligibility (`>= 18`), which cannot guarantee universal invariance under arbitrary non-4-year-cycle leap-day shifts (documented and tested explicitly).
- **Free-tier hosting constraints:** Render Free sleeps when idle and uses an ephemeral filesystem; deployments re-fetch verified artifacts at startup.
- **Partial-output behavior on `clintrace run`:** If a mid-pipeline stage fails after creating a new `--outputs-dir`, earlier stage files remain inside that directory for debugging.
- **Public provenance scope:** `GET /provenance` intentionally omits raw source filenames, per-file SHA-256 digests, and internal `unavailable_metrics` notes.

### Potential Future Improvements
- Complementary (secondary) suppression, per-user query budgeting/auditing, and calibrated differential privacy for cumulative-query protection.
- Dedicated CLI subcommand wrapping `clintrace/date_shift.py` for interactive invariance demonstrations.
- Automated CI workflow running `pytest` and `git diff --check` on pull requests.
- Separating `pytest` into a dedicated `requirements-dev.txt` to slim the Streamlit Cloud install.
- Splitting large modules (`clintrace/provenance.py`, `dashboard/app.py`) into smaller sub-modules.

---

## Project Status and Documentation

CohortProof is **implemented, tested (`288` passing tests), and deployed** for Dumroo Hackathon 2026 demonstration.

Detailed engineering documentation:
- [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) — System design and storage separation
- [`docs/DATA_DICTIONARY.md`](docs/DATA_DICTIONARY.md) — Table and column definitions
- [`docs/DATA_QUALITY_RULES.md`](docs/DATA_QUALITY_RULES.md) — Normalization, unit-safety, and duplicate rules
- [`docs/PRIVACY_DESIGN.md`](docs/PRIVACY_DESIGN.md) — Threat model, pseudonymization, and suppression policies
- [`docs/TEST_REPORT.md`](docs/TEST_REPORT.md) — Test history and audit verification log
- [`docs/PROJECT_PLAN.md`](docs/PROJECT_PLAN.md) — Phased implementation milestones
- [`docs/IMPLEMENTATION_LOG.md`](docs/IMPLEMENTATION_LOG.md) — Detailed chronological engineering log
- [`docs/AI_USAGE_LOG.md`](docs/AI_USAGE_LOG.md) — Transparent AI-assisted development log
- [`docs/FINAL_SUBMISSION.md`](docs/FINAL_SUBMISSION.md) — Concise hackathon submission summary

Built by [chakradeepreddy](https://github.com/chakradeepreddy) with Python, DuckDB, FastAPI, Streamlit, and Plotly.
