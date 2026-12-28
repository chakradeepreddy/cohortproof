# CohortProof — Project Plan

> *Brand note:* Previously developed under the working name *ClinTrace*; renamed to **CohortProof** ("Every cohort. Every transformation. Every claim — traceable."). Internal package (`clintrace/`), CLI (`python -m clintrace.cli`), DB paths, and env vars remain unchanged for compatibility.

**Event:** Dumroo Hackathon 2026 — Problem 3: Mini Clinical Data Platform
**Time Budget:** ~16 hours (solo)
**Objective:** Correct, reliable, privacy-preserving, reproducible, and easily explainable clinical data platform.

## Overall Architecture

```
Raw Clinical CSV Folder (configurable CLI arg)
  │
  ▼
[Phase 1] Ingestion & Validation (CSV -> DuckDB staging + rejection log)
  │
  ▼
[Phase 2] Normalization (dates, generic drugs, lab units, duplicates, nulls)
  │
  ▼
[Phase 3] Privacy Engine (HMAC-SHA256 stable pseudonymization, PII removal)
  │
  ▼
Clean Analytical DuckDB Store (no direct identifiers)
  ├──► [Phase 4] Research Query Engine (exact Metformin / T2D / HbA1c SQL)
  ├──► [Phase 5] FastAPI Aggregate Query API (min cohort threshold = 10)
  ├──► [Phase 7] Data Provenance & Quality Ledger (JSON report) + Date-Shift Bonus
  └──► [Phase 8] Streamlit Dashboard (research-oriented, aggregate-only)
```

## Phased Progress Checklist

| Phase | Name | Status | Acceptance Criteria |
| --- | --- | --- | --- |
| Phase 0 | Reconnaissance | Done (approved with 4 design corrections) | Workspace, Python env, schemas, data quality & privacy risks documented; no app code written prematurely. |
| Phase 1 | Project Structure & Ingestion | Completed (awaiting review) | Modular package; configurable input folder; schema/FK/duplicate validation; full rejection log; DuckDB load; ingestion stats. |
| Phase 2 | Normalization | Completed (awaiting review) | Date, generic drug, lab unit, missing-value, duplicate, and invalid-record rules implemented with affected-row counts. |
| Phase 3 | Privacy Engine | Completed (awaiting review) | Local secret key HMAC pseudonymization; all direct IDs/names/addresses/ENCOUNTER/PAYER/BIRTHDATE/free-text removed; derived `age_at_first_metformin`; leak checks pass. |
| Phase 4 | Research Query Engine | Completed (awaiting review) | Exact 5-CTE Metformin/T2D/HbA1c SQL query on clean DuckDB (`66` patients); independent pure-Python verification agrees; 22 edge-case tests pass. |
| Phase 5 | Query API | Completed (awaiting review) | FastAPI aggregate endpoints (`/health`, `/privacy/policy`, `/research/metformin-hba1c`, `/aggregate/diagnoses`, `/aggregate/medications`, `/aggregate/labs`) with `< 10` suppression & unit safety. |
| Phase 6 | Adversarial Testing | Completed (awaiting review) | 79 adversarial tests (incl. compound forbidden-column detection, header & mid-file UTF-8, full clean-DB schema/value PII scans, API attacks, failure/recovery); 101/101 total tests pass. |
| Phase 7 | Differentiation (Date-Shift Bonus) | Completed with documented caveat (awaiting review) | Truly atomic single-rename date-shift harness (`clintrace/date_shift.py`) with strict row-shape & FK validation + 24 synthetic tests; honestly documents that calendar-birthday age is kept unchanged and cannot guarantee universal invariance under arbitrary non-4-year-cycle leap-day shifts; 125/125 total tests pass. |
| Phase 8 | Data Provenance & Quality Ledger | Completed (hardened allowlist v1.3.0) | Schema v1.3.0 JSON ledger (`clintrace/provenance.py`, `clintrace provenance`): strict nested allowlists, exact config value + SHA-256 recomputation, independent ingestion/normalization/privacy table reconciliation (`privacy.table_reconciliation` preserves exact 4 minimal records `{norm_table, norm_rows, clean_rows, matched}`), privacy/research `SUCCESS` invariants, 19-ID `rules_audit` allowlist/dedup, logical artifact label (`clean_database`), strict UTC-only timestamp validation, `SUCCESS`/`PARTIAL`/`FAILED` (CLI `0`/`2`/`1`). Real ledger audit: `SUCCESS`, `1,891,032` source rows, `1,249` rejected, research result `66`. Historical Phase 8 run: `47/47` provenance (`172/172` total at Phase 8). Current full suite: `280/280`. |
| Phase 9 | User-Facing Experience (Dashboard) | Completed (CohortProof branding & polish) | CohortProof dashboard (`dashboard/app.py`, `data_loader.py`, `charts.py`, `theme.py`, `.streamlit/config.toml`) with 6 sections, Verification Chain motif, Proof Certificate card, loopback-only proxy bypass (`trust_env=False` for loopback; remote preserved), individual SHA-256 copy controls (`st.iframe`, clipboard + fallback), and Data Quality chart polish. Historical Phase 9 run: `22/22` dashboard (`194/194` total at Phase 9). |
| Phase 10.2a | Synthetic Sample Pipeline Runner | Completed (uncommitted) | Isolated deterministic 18-patient (`12` qualifying) synthetic 4-CSV runner (`clintrace/sample_demo.py`) executing all 5 real stages in a `spawn` child process with ephemeral in-memory `secret_key`, hard SIGTERM→SIGKILL+reap, fail-closed lock retention (`7/7` tests). |
| Phase 10.2b | Private Artifact Downloader & Pins | Completed (uncommitted) | `.python-version` (`3.13.5`), `requirements-api.txt`, split `requirements.txt`, `scripts/fetch_artifacts.py` (HTTPS-only GitHub API, read-only PAT, streaming SHA-256, `O_NOFOLLOW | O_EXCL`, `0o444`, rollback-safe sequential promotion, sanitized exceptions; `41/41` tests). |
| Phase 10.2c | API Security, Provenance & Demo Endpoints | Completed (uncommitted) | `clintrace/api_security.py` + `clintrace/api.py`: env path overrides, non-evicting HMAC-hashed rate limiter, opt-in trusted proxy CIDRs, race-free DuckDB timeouts, process-isolated research deadline, allowlisted `GET /provenance`, empty-body `POST /demo/run-sample-pipeline` (`16/16` tests). |
| Phase 10.2d | API-Only Dashboard Integration & Hardening | Completed (uncommitted) | Dashboard reads exclusively from FastAPI (`CLINTRACE_API_URL` env → `st.secrets` → localhost); strict nested allowlists for `/provenance` & `/demo/run-sample-pipeline` (with unhashable enum and `OverflowError` guards), finite `lab_gt` validation, defensive chart validation, neutral `API SNAPSHOT` label (`44/44` dashboard tests). |
| Phase 10.2e | Final Regression, Hygiene & Docs Audit | Completed locally (uncommitted; not deployed) | `.gitignore` hardened (`.env.*`, `!.env.example`, `.streamlit/secrets.toml`), README deployment guide + docs updated; `280/280` full suite verified locally. Commit, push, private artifact repo setup, and cloud deployment remain pending user authorization. |

## Milestones

1. **Core Correctness Gate (Phases 1–4):** Clean DuckDB pipeline producing verified research answer with edge-case tests.
2. **Safety & API Gate (Phases 5–6):** Aggregate API with `< 10` suppression and passing adversarial tests.
3. **Differentiation Gate (Phase 7):** Provenance ledger JSON + date-shift invariance proof.
4. **Demo Readiness Gate (Phases 8–9):** Dashboard, one-command CLI, fresh-environment check, final submission doc.

## Approved Design Decisions (Incorporated from Phase 0 Review)

1. **Invalid Medication `STOP < START` (70 rows):** Preserve valid `START` date, set invalid `STOP` to `NULL` in normalized table (Phase 2), flag anomaly and log transformation so duration calculations are never corrupted.
2. **Birthdate Privacy:** Use `BIRTHDATE` only in a restricted transformation stage to compute age on first metformin date; drop original `BIRTHDATE` from researcher-facing tables and outputs; include `BIRTHDATE` in temporary date-shift bonus (Phase 7).
3. **Laboratory Unit Normalization:** Do NOT blindly convert Globulin `10834-0` `g/L` to `g/dL` (Synthea labeling anomaly); preserve in restricted staging, flag ambiguous records, and exclude incompatible measurements from combined-unit aggregations. Preserve clinically distinct eGFR (`33914-3`) definitions. Normalize synonymous ALP/ALT/AST (`[iU]/L` -> `U/L`) only after verifying equivalence.
4. **Duplicate Handling:** Remove and log the 1,249 exact observation duplicates. Preserve the 22 non-exact semantic observation duplicates (distinct `ENCOUNTER`/`DESCRIPTION`) and 93 semantic medication duplicates (distinct cost/payer/encounter) with diagnostic flags.
5. **Virtual Environment & Dependencies:** `.venv` on Python `3.13.5` with `duckdb` and `pytest` for Phase 1 (API/UI dependencies added in Phases 5 and 8).

