# ClinTrace — Implementation Log

This log records actual actions, decisions, issues, fixes, and test results chronologically. No fabricated entries.

---

## Phase 0 — Reconnaissance (2026-12-28)

### Actions Taken
- Inspected workspace root, `README.md`, `.gitignore`, git status, git log, disk space, CPU, and RAM.
- Verified Python environment (`/Library/Frameworks/Python.framework/Versions/3.13/bin/python3`, Python `3.13.5`; only `pip 25.1.1` installed globally; no `uv` binary present).
- Profiled all four CSV files in `coherent-clinical-data-csv/` using a read-only Python `csv` profiling script stored outside the repository in conversation scratch space (`profile_csvs.py`, `deep_dive.py`).
- Verified diabetes-related SNOMED codes, metformin-related RxNorm codes, HbA1c LOINC code `4548-4`, multi-unit lab codes, literal `"null"` and blank units, exact vs semantic duplicates, date formats, UTC near-midnight timestamp risk, and aggregate cohort edge-case counts (without recording or printing patient IDs or PII).
- Created initial documentation files under `docs/`.

### Files Created
- `docs/PROJECT_PLAN.md`
- `docs/IMPLEMENTATION_LOG.md`
- `docs/ARCHITECTURE.md`
- `docs/DATA_DICTIONARY.md`
- `docs/DATA_QUALITY_RULES.md`
- `docs/PRIVACY_DESIGN.md`
- `docs/TEST_REPORT.md`
- `docs/AI_USAGE_LOG.md`
- `docs/FINAL_SUBMISSION.md`

### Files Modified
- None (Phase 0 only; no source code created yet).

### Key Findings & Decisions
- Hardware: 8 GB RAM, 8 CPU cores, 31 GiB free disk. Dataset total: ~325 MiB (341 MB decimal). DuckDB is well suited and avoids loading the full 233 MiB `observations.csv` into Python memory repeatedly.
- Exact row counts match specification: `patients.csv` (3,539), `conditions.csv` (35,874), `medications.csv` (371,210), `observations.csv` (1,480,409).
- `observations.csv` does **not** have a `CATEGORY` column (only 8 columns: `DATE,PATIENT,ENCOUNTER,CODE,DESCRIPTION,VALUE,UNITS,TYPE`).
- Discovered **1,249 exact duplicate rows** in `observations.csv` (plus 22 extra rows sharing `(PATIENT, DATE, CODE, VALUE, UNITS)` differing in `ENCOUNTER`/6 in `DESCRIPTION`).
- Discovered **70 `STOP < START` rows** in `medications.csv` (max difference 6 days; none involve metformin).
- Discovered **93 semantic duplicate medication keys** `(PATIENT, CODE, START, STOP)` differing in billing/cost/encounter/payer columns.
- Discovered **5 multi-unit LOINC codes** in `observations.csv`: `33914-3` (eGFR), `10834-0` (Globulin — critical Synthea unit-labeling anomaly: `g/L` rows have values 2.0–3.5 matching `g/dL`), `6768-6` (ALP), `1742-6` (ALT), `1920-8` (AST).
- Discovered **1,539 literal `"null"` strings** in `observations.UNITS` (all for `69453-9` Cause of Death) and **51,831 blank `UNITS`** (19 qualitative/categorical codes).
- Discovered **21 LOINC codes with multiple descriptions**, notably `5767-9` mapped to both `Appearance of Urine` (4,733) and `Odor of Urine` (4,733).
- Discovered **timezone shift risk**: local timezone is IST (`UTC+05:30`); 344,937 observations, 7,472 HbA1c observations, and 55/215 metformin earliest `START` timestamps are `>= 18:30:00Z`. Calendar dates must be extracted strictly as literal `YYYY-MM-DD` slices (`SUBSTR(col, 1, 10)`), never converted through local timezone.
- Discovered **synthetic identifier collisions**: `SSN` has 3,532 distinct values across 3,539 patients; `DRIVERS` has 3,425 distinct across 3,484 non-blank. Pseudonymization must use `Id`, never `SSN`.
- Discovered **small-cohort demographics**: `race = 'other'` (3) and `race = 'native'` (9) are both `< 10`. Also rare drugs exist (e.g., `canagliflozin 100 MG Oral Tablet` has count 1).
- Discovered **critical research-query edge cases in the actual data**: 4 patients have HbA1c > 5.7% only on the same calendar day as first metformin; 31 patients have HbA1c == 5.7% after first metformin; all 215 metformin patients have multiple metformin rows; 78 patients have T2D diagnosis on the same day as first metformin (137 before).
- Confirmed only one metformin RxNorm code exists: `860975` (`24 HR Metformin hydrochloride 500 MG Extended Release Oral Tablet`, 28,065 rows).

### Problems Encountered
- Initial profiling script assumed a possible `CATEGORY` column in `observations.csv` and had an off-by-one concern on blank counting for `PASSPORT` (`""` included in distinct set, so 3,435 unique non-blank + blank = 3,436). Confirmed actual header has 8 columns without `CATEGORY`.

### Tests Executed
- No application unit tests yet (Phase 0 reconnaissance only). Read-only profiling scripts executed cleanly (exit code 0, ~20s full scan of 1.89M total rows).

### Status
- Phase 0 complete. Approved with 4 design corrections; proceeded to Phase 1.

---

## Phase 1 — Project Structure & Ingestion (2026-12-28)

### Design Corrections Incorporated Before Phase 1
1. **Invalid Medication `STOP < START` (70 rows):** Updated `docs/DATA_QUALITY_RULES.md` — do not discard the row; preserve `START`, set invalid `STOP` to `NULL` in Phase 2, flag anomaly and log transformation so duration calculations are protected.
2. **Birthdate Privacy:** Updated `docs/PRIVACY_DESIGN.md` — restrict `BIRTHDATE` strictly to internal transformation staging for age calculation, drop from researcher-facing tables/API/dashboard/reports, and include in temporary date-shift bonus (Phase 7).
3. **Laboratory Unit Normalization:** Updated `docs/DATA_QUALITY_RULES.md` — do not blindly convert Globulin `10834-0` `g/L` to `g/dL` (flag ambiguity and exclude from combined-unit aggregations); preserve distinct eGFR (`33914-3`) definitions; normalize `[iU]/L` -> `U/L` for ALP/ALT/AST only after verifying equivalence.
4. **Duplicate Handling:** Investigated the 22 non-exact semantic observation duplicates (16 differ only in `ENCOUNTER`, 6 in `('DESCRIPTION', 'ENCOUNTER')`; 0 HbA1c) and 93 semantic medication duplicates (all differ in `BASE_COST`/`TOTALCOST`/`PAYER_COVERAGE`/`ENCOUNTER`/`PAYER`; 0 metformin). Updated `docs/DATA_QUALITY_RULES.md` to remove and log only the 1,249 exact observation duplicates and preserve/flag the semantic variants.

### Actions Taken
- Created `.venv` (Python `3.13.5`) and installed `duckdb 2.0.1` and `pytest 9.2.0`.
- Created modular package layout (`pyproject.toml`, `requirements.txt`, `clintrace/__init__.py`, `clintrace/config.py`, `clintrace/ingestion.py`, `clintrace/cli.py`).
- Implemented reusable DuckDB ingestion engine accepting `--input-dir`, validating headers, loading all CSV values verbatim as `VARCHAR` (preserving `""` and literal `"null"` via unreachable `nullstr` sentinel), checking patient FK integrity, removing and logging exact duplicates, detecting malformed CSV lines via `store_rejects=true` + `strict_mode=true`, dropping DuckDB's internal rejects table so raw `csv_line` never persists, recording non-destructive anomalies (`MED_STOP_BEFORE_START`, `MED_SEMANTIC_DUPLICATE_VARIANT`, `OBS_SEMANTIC_DUPLICATE_VARIANT`, `COND_STOP_BEFORE_START`, `DEATH_BEFORE_BIRTH`), enforcing `rows_read == rows_accepted + rows_rejected`, and writing `outputs/ingestion_report.json`.
- Created `tests/test_ingestion.py` (5 tests covering missing dir, missing file, missing column, rejections/malformed/duplicates/orphans/PII-free logs, and real 1.89M-row dataset ingestion).
- Executed full ingestion via CLI against `coherent-clinical-data-csv/`.

### Files Created
- `pyproject.toml`
- `requirements.txt`
- `clintrace/__init__.py`
- `clintrace/config.py`
- `clintrace/ingestion.py`
- `clintrace/cli.py`
- `tests/test_ingestion.py`

### Files Modified
- `docs/DATA_QUALITY_RULES.md`
- `docs/PRIVACY_DESIGN.md`
- `docs/PROJECT_PLAN.md`
- `docs/IMPLEMENTATION_LOG.md`
- `docs/TEST_REPORT.md`
- `docs/AI_USAGE_LOG.md`

### Problems Encountered & Fixes Applied
1. **`ModuleNotFoundError: No module named 'clintrace'` under `pytest`:** Added `pythonpath = ["."]` to `[tool.pytest.ini_options]` in `pyproject.toml`.
2. **DuckDB `store_rejects=true` emitted 1 row per missing column:** A single 2-column malformed row in an 8-column CSV produced 6 rows in DuckDB's rejects table, inflating `rows_read` from 5 to 10. Fixed by deduplicating rejects by `line` (`COUNT(DISTINCT line)` and `GROUP BY line`).
3. **DuckDB `strict_mode=false` silently truncated extra columns:** A 10-column row in a 3-column CSV was silently truncated to 3 columns without error. Fixed by setting `strict_mode=true` so both missing-column and extra-column malformed rows are rejected and logged.

### Tests Executed
- `.venv/bin/pytest -v`: **5 passed in 5.32s** (0 failed).
- `.venv/bin/python -m clintrace.cli ingest --input-dir coherent-clinical-data-csv --db-path outputs/clintrace_staging.duckdb --report-path outputs/ingestion_report.json`: **SUCCESS in 4.94s** (`read=1,891,032`, `accepted=1,889,783`, `rejected=1,249`, `all_conservation_checks_passed=true`, DB size `80M`).

### Status
- Phase 1 complete. Waiting for user review before starting Phase 2 (Normalization).

