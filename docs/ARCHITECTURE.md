# ClinTrace — Architecture (Initial Design — Phase 0)

> Status: Draft based on Phase 0 reconnaissance. Will be finalized as Phases 1–8 are implemented.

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

## Planned Aggregate API Endpoints (Phase 5)

- `GET /health` — Service and database status.
- `GET /research/metformin-hba1c` — Exact research answer and safe aggregate cohort funnel counts (with `< 10` suppression).
- `GET /aggregate/diagnoses` — Aggregate patient counts by diagnosis SNOMED code/name (optional filter), suppressed if `< 10`.
- `GET /aggregate/medications` — Aggregate patient counts by generic drug name / RxNorm code, suppressed if `< 10`.
- `GET /aggregate/labs` — Aggregate patient counts and summary stats (`min`, `max`, `mean`, `median`, `count`) by LOINC code/unit and optional numeric threshold, suppressed if `< 10`.
- `GET /provenance` — Latest Data Provenance & Quality Ledger JSON.

*(Detailed SQL schemas and finalized endpoint contracts will be updated in Phases 1–5.)*

