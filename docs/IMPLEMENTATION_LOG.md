# CohortProof — Implementation Log

> **Brand Rename Note (2026-12-28):** Product renamed from **ClinTrace** to **CohortProof** (*"Every cohort. Every transformation. Every claim — traceable."*). Historical entries below preserve the original working name *ClinTrace* accurately to reflect the development timeline. Internal technical identifiers (`clintrace/`, `python -m clintrace.cli`, `clintrace_staging.duckdb`, `clintrace_clean.duckdb`, `CLINTRACE_PSEUDO_KEY`, `CLINTRACE_API_URL`) remain unchanged for compatibility.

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
- Phase 1 complete. Approved; proceeded to Phase 2.

---

## Phase 2 — Normalization Engine (2026-12-28)

### Actions Taken
- Inspected all **164** unique `(CODE, DESCRIPTION)` medication pairs and all **176** unique `(CODE, DESCRIPTION, UNITS, TYPE)` observation combinations directly from `stg_medications` and `stg_observations`.
- Verified DuckDB `TRY_STRPTIME(..., '%Y-%m-%d')::DATE` edge cases (discovered it accepts non-padded `'2020-5-1'` unless guarded by a strict ISO-8601 regex).
- Verified `HbA1c` (`4548-4`) `DOUBLE` vs `DECIMAL(10,4)` comparison gives identical counts (`> 5.7`: 14,212; `== 5.7`: 168; `< 5.7`: 16,853; total after Phase 1 exact dedup = 31,233).
- Created `clintrace/normalization.py` reading `stg_*` without modifying them and materializing `norm_patients`, `norm_conditions`, `norm_medications`, `norm_observations`, `normalization_rejections`, `normalization_transformations`, `normalization_audit`, and `normalization_summary`.
- Added `normalize` subcommand to `clintrace/cli.py`.
- Created `tests/test_normalization.py` testing all 6 date cases (date-only, UTC timestamp, `18:29:59Z`, `18:30:00Z`, impossible calendar date, blank date + leap year), medication normalization & `STOP < START` preservation, lab unit rules (Globulin, eGFR, ALP/ALT/AST, Free T4, HbA1c), literal `"null"` handling, staging immutability, PII-free logs, and real 1.89M-row dataset normalization.
- Executed `normalize` CLI on `outputs/clintrace_staging.duckdb` and audited every distinct `(mapping_method, code, generic_name)` output across all 161 RxNorm codes.

### Files Created
- `clintrace/normalization.py`
- `tests/test_normalization.py`

### Files Modified
- `clintrace/cli.py`
- `docs/PROJECT_PLAN.md`
- `docs/IMPLEMENTATION_LOG.md`
- `docs/DATA_QUALITY_RULES.md`
- `docs/TEST_REPORT.md`
- `docs/AI_USAGE_LOG.md`

### Key Decisions & Findings
- Strict ISO-8601 regex + `TRY_STRPTIME(SUBSTR(col, 1, 10), '%Y-%m-%d')::DATE` ensures literal calendar dates with zero timezone conversion (critical for IST `UTC+05:30` boundary timestamps `>= 18:30:00Z`).
- `medications`: 98,083 rows mapped via `EXACT_CODE_MAP` (incl. all 28,065 metformin `860975` rows, 5 bracketed brands, 3 case-variant codes, and 1 typo code `834357`), 271,696 rows via `RULE_CLEANED`, and 1,431 rows (16 brand-only packs/devices) honestly flagged `AMBIGUOUS_BRAND_ONLY` with `generic_name = NULL`.
- All 70 `STOP < START` medication rows kept valid `start_date`, set `stop_date = NULL` and `duration_days = NULL` (`stop_date_invalidated = TRUE`), and logged in `normalization_transformations` (`0` negative durations remain).
- `observations`: 12,783 Globulin (`10834-0`) rows flagged `AMBIGUOUS_UNIT_LABEL` (`include_in_combined_unit_agg = FALSE`, no 10× conversion); 31,804 eGFR (`33914-3`) rows flagged `DISTINCT_CLINICAL_DEFINITION` (`include_in_combined_unit_agg = FALSE`); 39 synonymous unit rows normalized (`30` `[iU]/L` -> `U/L` + `9` `ng/dl` -> `ng/dL`, factor `1.0`); 1,539 literal `"null"` units coerced to SQL `NULL`; 31,233 HbA1c (`4548-4`) rows validated as numeric `%` with no rounding.
- Semantic duplicate flags preserved: 93 medication variants, 22 observation variants.

### Problems Encountered & Fixes Applied
- `TRY_STRPTIME('2020-5-1', '%Y-%m-%d')` accepted non-zero-padded input during pre-implementation testing -> added strict `ISO_DATE_OR_TS_REGEX` guard before parsing.

### Tests Executed
- `.venv/bin/pytest -v`: **9 passed in 9.12s** (0 failed).
- `.venv/bin/python -m clintrace.cli normalize --db-path outputs/clintrace_staging.duckdb --report-path outputs/normalization_report.json`: **SUCCESS in 2.64s** (`in=1,889,783`, `out=1,889,783`, `rejected=0`, `all_conservation_checks_passed=true`).

### Status
- Phase 2 complete. Focused verification audit completed (no defects found, no implementation files modified). Waiting for approval before Git checkpoint and Phase 3 (Privacy Engine).

### Phase 2 Focused Verification Audit (2026-12-28)
- Verified all 14 `EXACT_RXNORM_GENERIC_MAP` entries against `stg_medications.DESCRIPTION` (including `834357` `'3 ML Amiodarone hydrocholoride 50 MG/ML Prefilled Syringe'` -> `'amiodarone'`), noted minor non-clinical-risk `RULE_CLEANED` nuances (`heparin sodium porcine`, `nitrofurantoin macrocrystals`, `vitamin b 12`), confirmed all `1,431` brand-only rows preserved (`generic_name = NULL`), and verified metformin `860975` = `28,065` rows / `215` distinct patients.
- Verified `0` literal `YYYY-MM-DD` mismatches across all 7 date columns (including `>= 18:30:00Z` UTC timestamps: `86,443` med `START`, `83,750` med `STOP`, `344,612` obs `DATE`), with `70` `medications.STOP` values invalidated and raw `stg_*` untouched.
- Verified Globulin `10834-0` (`12,783` rows, `0` value changes), eGFR `33914-3` (`31,804` rows, both definitions preserved, `0` value changes), `39` synonymous-unit normalizations (`1742-6`: 10, `1920-8`: 10, `6768-6`: 10, `3024-7`: 9; `0` value changes), and HbA1c `4548-4` (`31,233` rows, `100%` `%`, `0` float/string differences).
- Verified minor observation detail for transparency: `norm_observations.unit_original` also coerces the `1,539` literal `"null"` strings to SQL `NULL` (via `_nullable_text_sql`), while `stg_observations.UNITS` preserves all `1,539` literal `"null"` strings intact.
- Verified row conservation across all 4 tables (`stg == norm + 0 rejected`), explained why `0` normalization rejections occurred (Phase 1 already removed the `1,249` exact duplicates; remaining real-dataset anomalies were handled non-destructively via field nulling or flags).
- Confirmed `norm_*` tables are restricted pre-privacy data containing PII and `birth_date`, and neither JSON report claims anonymization or researcher safety.
- Re-ran `.venv/bin/pytest -v`: **9 passed in 8.89s**.
- No code modified; no commit/push; Phase 3 not started.

---

## Phase 3 — Privacy Engine (2026-12-28)

### Actions Taken
- Inspected all column schemas of `norm_patients` (28 cols), `norm_conditions` (9 cols), `norm_medications` (20 cols), `norm_observations` (15 cols), and checked `git check-ignore` on `secrets/pseudonym.key`, `outputs/clintrace_clean.duckdb`, and `outputs/privacy_report.json`.
- Inspected `norm_observations.value_text` and discovered **2,144 unique strings** in `29303009` (`Electrocardiographic procedure`) and **1,539** `69453-9` Cause of Death labels; deliberately dropped `value_text` and `value_raw` from `clean_observations` as a data-minimization measure.
- Created `clintrace/privacy.py` implementing:
  - 256-bit cryptographically random local secret key (`secrets/pseudonym.key`, POSIX mode `0600`) with `CLINTRACE_PSEUDO_KEY` env-var override for isolated tests.
  - Stable `HMAC-SHA256` pseudonymization (`PT_<32 hex chars>`, 128-bit output) derived from `patients.Id` (never `SSN`).
  - Restricted read-only access to `outputs/clintrace_staging.duckdb` (`read_only=True`).
  - Exact derived `age_at_first_metformin` calculation (code `860975`, leap-year/birthday-exact) with original `birth_date` and `death_date` removed.
  - Minimized separate DuckDB (`outputs/clintrace_clean.duckdb`) built atomically via `.tmp` swap, storing `clean_patients` (2 cols), `clean_conditions` (6 cols), `clean_medications` (9 cols), `clean_observations` (10 cols), and `privacy_metadata` (no mapping table, no secret key).
  - Automated schema-leakage, value-leakage, secret-leakage, referential-integrity, reconciliation, and reproducibility checks.
  - Explicit `RENAMED_SOURCE_COLUMNS` tracking so `privacy_report.json` cleanly distinguishes renamed columns from dropped columns.
- Added `privatize` subcommand to `clintrace/cli.py`.
- Created `tests/test_privacy.py` (6 test functions covering all 18 required test scenarios).
- Executed `clintrace privatize` on the real dataset (`1.19s`, `outputs/clintrace_clean.duckdb` = `17M`, `outputs/privacy_report.json` = PII-free).

### Files Created
- `clintrace/privacy.py`
- `tests/test_privacy.py`

### Files Modified
- `clintrace/cli.py`
- `docs/PROJECT_PLAN.md`
- `docs/IMPLEMENTATION_LOG.md`
- `docs/ARCHITECTURE.md`
- `docs/DATA_DICTIONARY.md`
- `docs/PRIVACY_DESIGN.md`
- `docs/DATA_QUALITY_RULES.md`
- `docs/TEST_REPORT.md`
- `docs/AI_USAGE_LOG.md`

### Problems Encountered & Fixes Applied
- `privacy_report.json` initially listed renamed columns (`code`, `description`, `value_numeric`, `unit_normalized`) inside `columns_removed`. Added explicit `RENAMED_SOURCE_COLUMNS` exclusion in `clintrace/privacy.py` and re-ran tests + `privatize`.

### Tests Executed
- `.venv/bin/pytest -v`: **15 passed in 9.39s** (0 failed).
- `.venv/bin/python -m clintrace.cli privatize`: **SUCCESS in 1.19s** (`3,539` patients pseudonymized, `0` duplicate pseudonyms, `215` with metformin age, `3,324` without, `ref_integrity=True`, `schema_leak_free=True`, `value_leak_free=True`, `secret_leak_free=True`, `reproducible=True`).

### Status
- Phase 3 complete. Approved; proceeded to Phase 4.

---

## Phase 4 — Clinical Research Query Engine (2026-12-28)

### Actions Taken
- Inspected the actual table schemas of `outputs/clintrace_clean.duckdb` (`clean_patients`, `clean_conditions`, `clean_medications`, `clean_observations`, `privacy_metadata`).
- Created `clintrace/research.py` reading **only** `outputs/clintrace_clean.duckdb` in strict `read_only=True` mode (never accessing `clintrace_staging.duckdb` or source CSVs).
- Implemented the transparent 5-CTE parameterized DuckDB SQL query (`t2d_patients`, `first_metformin`, `eligible_adults`, `qualifying_hba1c`, `final_qualifying_patients`) using exact codes SNOMED `44054006`, RxNorm `860975`, LOINC `4548-4`, unit `%`, strict `numeric_value > 5.7`, `age_at_first_metformin >= 18`, strict `obs_date > first_metformin_date`, and `DISTINCT patient_pseudo_id`.
- Implemented an independent pure-Python verifier (`_verify_independently_in_python`) over separate single-table SELECT extracts (no shared SQL CTEs) to cross-check the SQL result.
- Added `to_safe_dict()` suppression in `research_report.json` so any intermediate diagnostic positive count `< 10` is suppressed instead of published raw.
- Added `research` subcommand to `clintrace/cli.py`.
- Created `tests/test_research.py` covering all 22 required edge cases, staging-DB rejection, clean-DB byte-for-byte immutability, suppression of small diagnostic sub-counts, zero `PT_` pseudo-ID leakage in reports, and real clean-DB execution.
- Executed `clintrace research` and ran a read-only operator-sensitivity check (`>` vs `>=` and `DISTINCT` vs row count).

### Files Created
- `clintrace/research.py`
- `tests/test_research.py`

### Files Modified
- `clintrace/cli.py`
- `docs/PROJECT_PLAN.md`
- `docs/IMPLEMENTATION_LOG.md`
- `docs/ARCHITECTURE.md`
- `docs/DATA_DICTIONARY.md`
- `docs/TEST_REPORT.md`
- `docs/AI_USAGE_LOG.md`

### Key Result & Verification Evidence
- **Official research answer:** **`66` distinct qualifying patients**
- **Independent pure-Python verification:** **`66`** (`verification_agreed = true`, `validation_status = "PASSED"`)
- **Intermediate funnel:** `382` distinct T2D (`44054006`) -> `215` distinct metformin (`860975`) with valid `start_date` -> `215` T2D + metformin -> `215` aged `>= 18` -> **`66`** with `>= 1` HbA1c `> 5.7%` strictly after first metformin date (`658` qualifying observation rows deduplicated to `66` distinct patients; `31` adult T2D/metformin patients had HbA1c `== 5.7%` after first metformin; same-day-only count `< 10` suppressed in `outputs/research_report.json`).
- **Operator sensitivity check (internal read-only audit):**
  - Strict correct rule (`obs_date > fm_date`, `HbA1c > 5.7`, `DISTINCT`): **`66`**
  - Wrong `obs_date >= fm_date`: `70`
  - Wrong `HbA1c >= 5.7`: `68`
  - Both `>=` bugs: `72`
  - Missing `DISTINCT` (row count): `658`

### Tests Executed
- `.venv/bin/pytest -v`: **18 passed in 11.24s** (0 failed).
- `.venv/bin/python -m clintrace.cli research --db-path outputs/clintrace_clean.duckdb --report-path outputs/research_report.json`: **PASSED** (`66`, `agreed=True`).

### Status
- Phase 4 complete. Approved & committed; proceeded to Phase 5.

---

## Phase 5 — Privacy-Preserving Aggregate Query API (2026-12-28)

### Actions Taken
- Installed `fastapi 0.169.0`, `uvicorn 0.58.0`, and `httpx 0.29.0` inside `.venv` and updated `requirements.txt` and `pyproject.toml`.
- Created `clintrace/api.py` with application factory `create_app(db_path, min_cohort_size)`:
  - Validates clean DuckDB existence and required schema at startup (refuses `clintrace_staging.duckdb`).
  - Opens `outputs/clintrace_clean.duckdb` strictly `read_only=True` per request (thread-safe).
  - Implements `/health`, `/privacy/policy`, `/research/metformin-hba1c`, `/aggregate/diagnoses`, `/aggregate/medications`, and `/aggregate/labs`.
  - Consistently enforces `MIN_COHORT_SIZE = 10` (targeted `< 10` queries return HTTP `403` `COHORT_SUPPRESSED`; breakdown groups `< 10` suppressed in-place).
  - Keeps incompatible units/definitions separated (`10834-0` Globulin, `33914-3` eGFR) with `unit_safety_warning` metadata.
  - Reports robust lab summaries (`p25`, `median`, `p75`, `mean`) and intentionally omits raw `min`/`max` to avoid exposing extreme individual readings.
  - Uses parameterized SQL exclusively and safe exception handlers (`422`/`500`) that never expose stack traces, raw SQL, or filesystem paths.
- Added `serve` subcommand to `clintrace/cli.py`.
- Created `tests/test_api.py` covering startup rejection, synthetic `9` vs `10` boundary suppression, rare-drug HTTP `403` suppression (`canagliflozin` `1373463`), Globulin/eGFR unit separation, SQL-injection attempts, parameter validation, dynamic research endpoint, zero `PT_` leakage, and clean-DB byte-for-byte immutability.

### Files Created
- `clintrace/api.py`
- `tests/test_api.py`

### Files Modified
- `requirements.txt`
- `pyproject.toml`
- `clintrace/cli.py`
- `docs/PROJECT_PLAN.md`
- `docs/IMPLEMENTATION_LOG.md`
- `docs/ARCHITECTURE.md`
- `docs/PRIVACY_DESIGN.md`
- `docs/TEST_REPORT.md`
- `docs/AI_USAGE_LOG.md`

### Tests Executed
- `.venv/bin/pytest -v`: **21 passed, 1 warning in 11.56s** (0 failed; warning is `StarletteDeprecationWarning` noting `httpx2`).

### Status
- Phase 5 privacy audit corrections complete. No commits or pushes made. Waiting for user review before Phase 6 (Adversarial Testing).

### Phase 5 Privacy Audit Corrections (2026-12-28)
- **Removed suppressed-group metadata leakage:** Updated `/aggregate/diagnoses`, `/aggregate/medications`, and `/aggregate/labs` in `clintrace/api.py` to filter with `HAVING COUNT(DISTINCT patient_pseudo_id) >= ?` in SQL so groups below threshold are completely omitted (zero codes, descriptions, generic names, units, quality flags, `suppressed` flags, or `suppressed_groups` counts leaked). Generic HTTP `403` `COHORT_SUPPRESSED` retained for targeted queries below threshold (without echoing group details or counts).
- **Enforced immutable minimum threshold:** Changed `create_app()` to reject any `min_cohort_size < MIN_COHORT_SIZE` (10) while permitting `>= 10`.
- **Sanitized `/research/metformin-hba1c` inside `clintrace/api.py`:** Added `_sanitize_research_report()` to completely omit intermediate diagnostic counts `< min_cohort_size` (no `{"suppressed": true}` hint) and omit parent funnel counts when subtracting a nested child count yields a residual in `[1, min_cohort_size - 1]`. Did not modify `clintrace/research.py`.
- **Cleaned generic unit-safety warnings:** Removed specific unit string examples (`g/dL`, `g/L`, `eGFR 33914-3`) from static `UNIT_SAFETY_WARNINGS`.
- **Expanded adversarial tests in `tests/test_api.py`:** Verified suppressed group metadata absence across diagnoses, medications, and labs; lab boundaries of exactly `9` (`403` / omitted) and `10` (`200` / disclosed); threshold `< 10` rejection (`1`, `5`, `9`) and acceptance (`10`, `15`); omitted small research intermediates & differencing residuals; zero `PT_` and sample direct identifiers (patient IDs, SSNs, addresses, full names) across all API response bodies; clean-DB immutability.
- **Tests executed:** `.venv/bin/pytest -v` -> **22 passed, 1 warning in 13.55s**.

### Phase 5 Final Research Endpoint Privacy Correction (2026-12-28)
- Updated `clintrace/api.py` `/research/metformin-hba1c` to suppress EVERY final count `< min_cohort_size`, **including `0`**, with HTTP `403` `COHORT_SUPPRESSED`.
- Simplified `_sanitize_research_report()` to return only the 8 public fields: `research_question`, `clinical_codes`, `qualifying_patient_count`, `verification_agreed`, `verification_method`, `observational_disclaimer`, `pipeline_version`, and `min_cohort_size`. Removed `intermediate_diagnostics`, `primary_sql_count`, and `independent_verification_count` from the public API response (while keeping full internal diagnostics intact in Phase 4 `outputs/research_report.json`; Phase 1–4 code untouched).
- Updated `tests/test_api.py` to test final research count `0` (`403`), `9` (`403`), `10` (`200`, exact 8 keys), and real dataset `66` (`200`, exact 8 keys, `verification_agreed=True`, zero `PT_` or direct IDs).
- Documented honestly that single-query `< 10` suppression does **not** protect completely against arbitrary overlapping queries or all differencing attacks.

---

## Phase 6 — Adversarial Bad-Input Testing (2026-12-28)

### Actions Taken
- Inspected existing pipeline modules (`ingestion.py`, `normalization.py`, `privacy.py`, `research.py`, `api.py`) and existing tests prior to writing adversarial scenarios.
- Created `tests/test_adversarial.py` containing **43 deterministic synthetic adversarial test cases** spanning all 6 categories (A–F):
  - **A. Malformed CSV inputs** (9 tests): empty CSV, header-only CSV, duplicate/blank headers, extra unexpected column (dropped by privacy layer), quoted commas/newlines/escaped quotes & 5,000-char field, blank row + unclosed quote, wrong delimiter, invalid UTF-8 header encoding, unexpected types / missing required fields.
  - **B. Invalid clinical data** (11 tests incl. 8 parameterized dates): impossible/malformed calendar dates (`2021-02-29`, `2021-02-30`, `2020-13-01`, `2020-00-10`, `2020-04-31`, `01/02/2020`, `2020-5-1`, `yesterday`), `STOP < START` medication preservation, wrong HbA1c units (`mmol/mol`, `mg/dL`, blank), non-numeric/`NaN`/`inf`/`-Infinity`, mixed Globulin/eGFR units excluded from combined agg, literal `"null"` unit, extreme/negative numeric values, unknown clinical codes & brand-only packs.
  - **C. Duplicates & referential integrity** (1 comprehensive multi-table test): exact & conflicting duplicate patient IDs, blank patient ID, orphan condition/medication/observation rows, diff-payer medication variant preserved & flagged, diff-encounter observation variant preserved & flagged, exact observation duplicate removed & accounted (`read == accepted + rejected`).
  - **D. Privacy & identifier attacks** (1 end-to-end test): synthetic names, SSNs, driver licences, passports, email, phone, street address, patient/encounter/payer UUIDs, free-text clinical note, and secret key verified absent across all API responses and all 4 JSON reports; zero `PT_` strings in API responses; zero `PT_<32hex>` pseudonyms or mapping tables in clean DB.
  - **E. API adversarial inputs** (17 tests): SQL injection payloads, quotes, whitespace/empty filters, unexpected params, 500-char params, negative/excessive limits, non-numeric/`NaN`/`inf` bounds, contradictory `gt >= lt`, DB deleted after startup (safe HTTP `500` with zero path/traceback leak), unexpected DB schema rejected at startup.
  - **F. Pipeline failure & recovery** (4 tests): short/invalid-hex/short-file secret keys rejected, missing-file failure leaves no partial DB + clean rerun recovery + directory-as-DB-path rejected, privacy engine preserves existing clean DB when staging is missing, research engine rejects missing/staging DB.
- Also verified deep mid-file invalid UTF-8 byte sequence (`501` read = `1` accepted + `500` rejected, `1` `MALFORMED_ROW`, `conservation_check_passed = True`).

### Bugs Discovered & Fixes Applied
1. **Raw `UnicodeDecodeError` on invalid UTF-8 CSV header (`clintrace/ingestion.py`):** `_read_and_validate_header()` let Python's raw `UnicodeDecodeError` escape instead of raising `SchemaValidationError`. Fixed with a minimal 2-line `except UnicodeDecodeError` wrapper raising `SchemaValidationError(f"Invalid UTF-8 encoding in CSV file: {schema.filename}")`.
2. **Test assertion false positive in `test_d01` (`tests/test_adversarial.py`):** Searching bare `"PT_"` across `privacy_report.json` matched the documented format literal `"PT_<32hex>"`. Tightened assertions to check `"PT_" not in api_blobs` and `re.search(r"PT_[0-9a-f]{32}", combined) is None`.

### Files Created
- `tests/test_adversarial.py`

### Files Modified
- `clintrace/ingestion.py` (minimal 2-line `UnicodeDecodeError` -> `SchemaValidationError` fix)
- `docs/PROJECT_PLAN.md`
- `docs/IMPLEMENTATION_LOG.md`
- `docs/TEST_REPORT.md`
- `docs/AI_USAGE_LOG.md`

### Tests Executed
- `.venv/bin/pytest -v`: **65 passed, 1 warning in 17.86s** (0 failed, 0 skipped).
- `git diff --check`: exit code `0` (clean).

### Status
- Phase 6 hardening complete. No commits or pushes made. Waiting for user review before Phase 7 (Provenance Ledger & Date-Shift Bonus).

### Phase 6 Hardening Follow-Up (2026-12-28)
1. **Consistent UTF-8 handling (`clintrace/ingestion.py`):** Discovered Python's 8 KB text buffer in `_read_and_validate_header()` caused invalid UTF-8 bytes in early data rows (e.g., row 3) to abort whole-file validation while bytes past 8 KB were rejected per-row by DuckDB. Changed `_read_and_validate_header()` to read ONLY the header line(s) in binary mode (balancing quotes for multi-line headers) and decode just the header as `utf-8-sig`. Now invalid UTF-8 in a header consistently raises `SchemaValidationError`, while invalid UTF-8 in ANY data row is consistently rejected row-by-row into `ingestion_rejections` (`MALFORMED_ROW`).
2. **Deterministic mid-file UTF-8 test (`tests/test_adversarial.py`):** Added `test_a08b_invalid_utf8_mid_file_accounted_with_rejection_record` (valid header + 2 valid rows + 1 invalid UTF-8 row + 1 valid trailing row -> `rows_read=4`, `rows_accepted=3`, `rows_rejected=1`, `malformed_rows=1`, verified explicit `MALFORMED_ROW` record with fingerprint & safe details). Preserved header-level `test_a08`.
3. **Strengthened clean-DB privacy scan (`test_d01`):** Added explicit `DESCRIBE` checks across all 4 clean tables (`clean_patients`, `clean_conditions`, `clean_medications`, `clean_observations`) asserting zero forbidden columns (`FORBIDDEN_COLUMN_NAMES` + `contact_info`, `email`, `phone`, `driver_license`, etc.), plus scanning every distinct value in every `VARCHAR` column across all 4 tables for every synthetic sensitive token and secret key hex/prefix, alongside existing API/report/mapping-table assertions.
4. **Tests executed:** `.venv/bin/pytest -v` -> **66 passed, 1 warning in 17.80s**; `git diff --check` exit code `0`.

### Phase 6 Final Compound Forbidden-Column Correction (2026-12-28)
- Added `_normalize_column_name()` (handles `snake_case`, `camelCase`, hyphens, spaces) and token-based `_is_forbidden_column_name()` inside `tests/test_adversarial.py` with explicit allowlist `{"patient_pseudo_id", "generic_name"}`.
- Wired `_is_forbidden_column_name()` into `test_d01` across all 4 clean tables.
- Added 35 parameterized unit tests (`test_d02`): **15** forbidden compound names (`patient_ssn`, `full_name`, `original_encounter_id`, `patient_email`, `driver_license_number`, `patient_birth_date`, `payer_identifier`, `PatientBirthDate`, `Contact-Phone`, etc.) and **20** legitimate clean columns (`patient_pseudo_id`, `age_at_first_metformin`, `generic_name`, etc.).
- No production code modified. Full suite: **101 passed, 1 warning in 18.14s**; `git diff --check` exit code `0`.

---

## Phase 7 — Date-Shift Invariance Bonus (2026-12-28)

### Actions Taken
- Created `clintrace/date_shift.py` implementing a deterministic calendar date-shift harness across all four clinical CSVs (`patients.csv`: `BIRTHDATE`, `DEATHDATE`; `conditions.csv`: `START`, `STOP`; `medications.csv`: `START`, `STOP`; `observations.csv`: `DATE`).
- Preserves literal `YYYY-MM-DD` calendar-day semantics using Python `datetime.date` + `timedelta(days=offset)` with exact timestamp suffix preservation (no timezone conversion), blank dates preserved verbatim, non-date columns preserved verbatim, and strict refusal to overwrite `input_dir`.
- Supports uniform offsets, explicit per-patient maps, and deterministic SHA-256 per-patient offsets seeded by `(seed, patient_id)`.
- Rejects non-integer/boolean offsets, impossible input dates, and Gregorian calendar overflows/underflows (`DateShiftError`).
- Returns a PII-free `DateShiftReport` (zero patient IDs, zero pseudonyms).
- Created `tests/test_date_shift.py` (**17 deterministic tests**) using **synthetic `tmp_path` fixtures only** (never reading/copying/modifying real CSVs, never hardcoding `66`):
  - Year/month/leap-day boundaries, UTC `18:30:00Z`/`18:29:59Z` suffix preservation, zero-day shift, blank date preservation.
  - Invalid offset (`bool`, `float`), impossible date (`2021-02-30`), Gregorian underflow/overflow, same-dir overwrite rejection.
  - End-to-end pipeline comparison (`ingest -> normalize -> privatize -> research`) under uniform shifts (`0`, `+37`, `-37`, `+400`, `-400` days) asserting equality of qualifying patient count, SQL/Python verification agreement, and all intermediate diagnostics.
  - Deterministic per-patient distinct offsets (`min=-500`, `max=500`, seeded SHA-256) proving byte-identical reproducibility across runs, verbatim preservation of non-date columns, exact same-day medication/observation chronology preservation (`s006`), and full research invariance.
  - Documented leap-day 18th-birthday edge case (`2000-02-29` / `2018-02-28`): exact 4-year cycle (`+1461` days) preserves age `17`, whereas `+1` day shifts `Feb 29 -> Mar 1` and changes completed-year age `17 -> 18` (explicit mathematical caveat documented honestly).

### Files Created
- `clintrace/date_shift.py`
- `tests/test_date_shift.py`

### Files Modified
- `docs/PROJECT_PLAN.md`
- `docs/IMPLEMENTATION_LOG.md`
- `docs/TEST_REPORT.md`
- `docs/AI_USAGE_LOG.md`

### Tests Executed
- `.venv/bin/pytest -v`: **118 passed, 1 warning in 21.40s** (0 failed, 0 skipped).
- `git diff --check`: exit code `0`.

### Status
- Phase 7 audit corrections complete. No commits or pushes made. Waiting for user review before Phase 8.

### Phase 7 Audit Corrections (2026-12-28)
1. **Task 1 — Age-eligibility mathematical investigation (no production change to `privacy.py` or `research.py`):**
   - Verified `clintrace/research.py` filters on pre-derived `clean_patients.age_at_first_metformin >= 18`, computed in `clintrace/privacy.py:compute_age_years()` using exact calendar-birthday years.
   - Proved no single fixed elapsed-day threshold matches exact calendar-birthday age 18 across all Gregorian birthdates:
     - `2001-01-01 -> 2019-01-01` (4 leap days = `6,574` days): calendar=`True`, `>=6574`=`True`, `>=6575`=`False`
     - `2002-05-10 -> 2020-05-09` (5 leap days = `6,574` days, 1 day before 18th birthday): calendar=`False`, `>=6574`=`True`, `>=6575`=`False`
     - `2000-02-29 -> 2018-02-28` (`6,574` days): calendar=`False`; shifted `+1 day` (`2000-03-01 -> 2018-03-01`, still `6,574` days): calendar=`True`
     - `2002-02-28 -> 2020-02-28` (`6,574` days): calendar=`True`; shifted `+1 day` (`2002-03-01 -> 2020-02-29`, still `6,574` days): calendar=`False`
     - `1892-03-01 -> 1910-03-01` (century skip 1900, 3 leap days = `6,573` days): calendar=`True`, `>=6574`=`False`, `>=6575`=`False`
   - **Decision:** Keep exact calendar-birthday age unchanged so the clinical/legal research definition is preserved. Do **not** claim universal invariance under arbitrary calendar-day offsets; temporal ordering (`obs_date > first_metformin_date`) is universally invariant, and 4-year leap-cycle shifts (`±1461` days, non-century) preserve exact leap-day birthday alignment.
2. **Task 2 — Strengthened `clintrace/date_shift.py` safety:**
   - Rejects unknown patient IDs in explicit `patient_offsets` (without leaking IDs).
   - Rejects missing patient-offset mappings (without leaking IDs).
   - Refuses to overwrite existing non-empty `output_dir` (and rejects non-directory `output_dir`).
   - Writes into a temporary sibling directory (`.clintrace_shift_tmp_*`) and promotes only after all 4 CSVs succeed, cleaning up completely on any failure so no partial output dataset is ever left behind.
3. **Tests added (`tests/test_date_shift.py`):** Preserved `test_documented_leap_day_age_boundary_edge_case` untouched; added `test_calendar_age_vs_elapsed_day_threshold_comparison` and `test_patient_offsets_safety_and_no_partial_outputs`.
4. **Tests executed:** `.venv/bin/pytest -v` -> **120 passed, 1 warning in 20.07s**; `git diff --check` exit code `0`.

### Phase 7 Final Safety Corrections (2026-12-28)
- **Genuinely atomic output promotion (`clintrace/date_shift.py`):** Rejected `output_dir` whenever it already exists (empty, non-empty, or file), wrote all 4 CSVs into `.clintrace_shift_tmp_*`, and promoted via a single `tmp_dir.rename(output_dir)` call (cleaning up completely on any error).
- **Strict row-shape & FK validation (`clintrace/date_shift.py`):** Reused `TABLE_SCHEMAS` to reject duplicate headers, missing required columns, malformed rows (too few or too many columns), empty/whitespace-only patient identifiers, and unknown child-table patient references across ALL three offset modes (`uniform`, `explicit`, `deterministic`), keeping error messages free of patient IDs and raw row contents.
- **Expanded tests (`tests/test_date_shift.py`, now 24 tests):** Added `test_existing_empty_and_non_empty_output_dirs_rejected`, `test_malformed_rows_and_empty_patient_id_rejected_without_residue`, and parameterized `test_unknown_child_patient_reference_rejected_in_all_modes` (`uniform`, `explicit`, `deterministic`). Preserved `test_documented_leap_day_age_boundary_edge_case` and calendar-age comparison untouched.
- **Tests executed:** `.venv/bin/pytest -v` -> **125 passed, 1 warning in 19.89s**; `git diff --check` exit code `0`.

---

## Phase 8 — Data Provenance & Quality Ledger (2026-12-28)

### Actions Taken
- Inspected actual schemas of `ingestion_report.json`, `normalization_report.json`, `privacy_report.json`, `research_report.json`, and `clintrace/cli.py`.
- Created `clintrace/provenance.py` (`LEDGER_SCHEMA_VERSION = "1.0.0"`) consolidating all 4 stage reports into one privacy-safe, schema-validated JSON ledger with 6 logical sections (`run_metadata`, `source_ingestion`, `normalization`, `privacy`, `research_verification`, `pipeline_integrity`):
  - Streaming SHA-256 file hashing (1 MiB chunks) for all 4 source CSVs and optional `clintrace_clean.duckdb` output fingerprint.
  - Deterministic source dataset fingerprint computed in canonical `TABLE_SCHEMAS` order.
  - Deterministic config fingerprint computed exclusively from non-secret config values (refuses keys matching `secret`/`key`/`password`/`token`/`env`).
  - Strict cross-stage reconciliation checks (`rows_read == rows_accepted + rows_rejected`, `normalization.rows_in == ingestion.rows_accepted`, etc.).
  - Explicit `unavailable_metrics` and `free_text_values_removed_row_count: null` instead of fabricating values.
  - Privacy classification fixed to `"pseudonymized"` (`is_anonymized: false`); omits `intermediate_diagnostics`, `primary_sql_count`, `independent_verification_count`, secret keys, `PT_` literals, and raw patient data.
  - Handles missing, malformed, and failed stage reports cleanly with safe error categories (`MISSING_STAGE_REPORT`, `MALFORMED_STAGE_REPORT`, `STAGE_FAILED`, `RECONCILIATION_MISMATCH`).
- Added `provenance` subcommand to `clintrace/cli.py` (minimal additive change; zero Phase 1–7 logic modified).
- Created `tests/test_provenance.py` (6 comprehensive synthetic test functions covering all 14 required test scenarios using `tmp_path` fixtures only).
- Generated `outputs/provenance_ledger.json` (`7,622` bytes) and audited it for sensitive data (zero secret key, zero `PT_`, zero `intermediate_diagnostics`, zero duplicate research counts, `is_anonymized: false`).

### Files Created
- `clintrace/provenance.py`
- `tests/test_provenance.py`

### Files Modified
- `clintrace/cli.py`
- `docs/PROJECT_PLAN.md`
- `docs/IMPLEMENTATION_LOG.md`
- `docs/TEST_REPORT.md`
- `docs/PRIVACY_DESIGN.md`
- `docs/AI_USAGE_LOG.md`

### Tests Executed
- `.venv/bin/pytest -v`: **131 passed, 1 warning in 21.11s** (0 failed, 0 skipped).
- `.venv/bin/python -m clintrace.cli provenance --input-dir coherent-clinical-data-csv --outputs-dir outputs --clean-db-path outputs/clintrace_clean.duckdb --ledger-path outputs/provenance_ledger.json`: **SUCCESS (schema v1.0.0)**.
- `git diff --check`: exit code `0`.

### Status
- Phase 8 schema v1.3.0 complete (`privacy.table_reconciliation` preserved and independently validated). Prior Phase 8 iterations (`v1.0.0`, `v1.1.0`, `v1.2.0`) are historical and superseded by `v1.3.0` (`47/47` provenance, `172/172` total). No commits or pushes made. Waiting for independent review before Phase 9.

### Phase 8 Privacy Table Reconciliation Fix (2026-12-28, Schema v1.3.0 — Current)
1. **Preserved minimal `privacy.table_reconciliation`:** Added `table_reconciliation` to `ALLOWED_PRIVACY_FULL_KEYS` with exact 4-key record allowlist `ALLOWED_LEDGER_PRIVACY_RECONCILIATION_KEYS = {"norm_table", "norm_rows", "clean_rows", "matched"}` (zero column names, identifiers, patient data, or raw content). Ordered canonically across `norm_patients`, `norm_conditions`, `norm_medications`, `norm_observations`.
2. **Independent validation in `_validate_privacy_section()`:** Enforces exactly 4 records, exact expected unique `norm_*` table names, strict non-negative int row counts, boolean `matched`, `matched=True` implies `norm_rows == clean_rows`, `norm_rows == normalization.rows_out` when normalization succeeded, and `norm_patients.clean_rows == patients_pseudonymized` (and `== ingestion.patients.rows_accepted` when ingestion succeeded).
3. **Cross-stage failure edge case fixed:** Scoped cross-stage `norm_rows == norm_out_by_table[nt]` and `patients_pseudonymized == ing_acc_by_table["patients"]` checks inside `_validate_privacy_section()` to `norm_status == "SUCCESS"` / `ing_status == "SUCCESS"` so a ledger reporting `failed_stage = "normalization"` validates cleanly while every `SUCCESS` ledger enforces exact reconciliation across all 3 stages.
4. **Tests added (`tests/test_provenance.py`, now `47` tests):** `test_privacy_table_reconciliation_preserved_and_tampering_rejected` tests removing a record, duplicating a table, unknown table, tampered `norm_rows` (vs `clean_rows` and vs `normalization.rows_out`), tampered `clean_rows`, `matched=False`, tampered patient count, extra `columns_removed` key, non-bool `matched`, and bool `norm_rows`.
5. **Ledger regenerated & audited:** `outputs/provenance_ledger.json` (`8,211` bytes, schema **`1.3.0`**, `overall_status: SUCCESS`, `1,891,032` source rows, `1,249` rejected, `4` matched reconciliation records, logical artifact key `clean_database`, research result `66`, zero PII/pseudonyms/secrets/raw DB filenames/column lists/intermediate diagnostics).
6. **Verification:** `.venv/bin/pytest -v` -> **`172 passed, 1 warning in 31.49s`** (`47/47` provenance); `git diff --check` exit code `0`.

---

## Phase 9 — User-Facing Experience (Clinical Research Command Center, 2026-12-28)

### Actions Taken
- Installed `streamlit 1.69.0` and `plotly 7.3.0` inside `.venv`; updated `requirements.txt` and `pyproject.toml`.
- Built modular Streamlit + Plotly interface with zero Phase 1–8 module modifications:
  - `.streamlit/config.toml` — Light base theme matching soft warm neutral canvas (`#F5F4F0`) and restrained clinical teal (`#0D7C7B`).
  - `dashboard/data_loader.py` — Pure-Python `load_provenance_ledger()` (strict `validate_ledger()` gate), `ClinTraceApiClient` (all 6 existing FastAPI endpoints, graceful `UNAVAILABLE`/`SUPPRESSED`/`INVALID_PARAMS`/`ERROR` states), `load_dashboard_snapshot()`, `format_int()`, and `safe_get()`. Zero hardcoded real-data metrics or mock fallback data.
  - `dashboard/theme.py` — Cohesive **Clinical Research Command Center** design system (`IBM Plex Sans` + `IBM Plex Mono` tabular numerals, deep Midnight Navy sidebar & hero `#0B1220`, warm neutral canvas `#F5F4F0`, crisp white hairline-bordered cards, restrained teal/amber/red semantics, HTML-escaping helper `esc()` on every dynamic value).
  - `dashboard/charts.py` — 4 purposeful Plotly figures: accepted vs rejected volume by table, normalization actions & quality flags (log scale), disclosed aggregate cohort bar chart, and robust lab distribution IQR (`P25`/`Median`/`P75` + `Mean`, raw `min`/`max` omitted).
  - `dashboard/app.py` — 6 sections: **Overview**, **Data Pipeline**, **Data Quality**, **Privacy Center**, **Research Explorer** (official research spotlight + live Diagnoses/Medications/Labs tabs with HTTP `403` suppression & unit-safety warnings), and **Provenance Ledger** (schema v1.3.0 metadata, SHA-256 digests with `clean_database` logical label, Ingestion/Normalization/Privacy 4-table reconciliation, Research Verification, validated JSON download).
- Created `tests/test_dashboard.py` (8 tests: missing ledger, invalid JSON/non-object/tampered ledger, API connect refusal + HTTP `403`/`422`/`500`, missing optional fields & failed-stage snapshot, empty-dataset charts, XSS HTML escaping & zero hardcoded real-data literals, Streamlit `AppTest` rendering all 6 pages with synthetic ledger & zero PII/secret leak, and `AppTest` missing-ledger rendering).
- Verified live in-process integration (`FastAPI TestClient` transport wired directly into `ClinTraceApiClient` + real `outputs/provenance_ledger.json`): `ledger=OK SUCCESS`, `health=OK`, `privacy_policy=OK (min_cs=10)`, `research=OK (66, agreed=True)`, `diag 44054006=382`, `med 1373463=SUPPRESSED 403`, `lab 10834-0` separated `('g/L', 1065, warning=True)` & `('g/dL', 10, warning=True)`, `lab 33914-3` separated `('mL/min', 1299, warning=True)` & `('mL/min/{1.73_m2}', 372, warning=True)`.
- Attempted live browser screenshot inspection via `browser` subagent against `http://127.0.0.1:8501`; blocked because Chrome remote debugging (`DevToolsActivePort`) is not enabled on this host. Documented honestly as a pending manual visual check.

### Minor Issues Caught & Fixed
1. `AppTest.from_file("dashboard/app.py")` resolved relative to `tests/` -> changed to `Path(__file__).resolve().parent.parent / "dashboard" / "app.py"`.
2. Added project-root `sys.path` guard at top of `dashboard/app.py` so `streamlit run dashboard/app.py` imports `clintrace.*` cleanly from any working directory.
3. Cleaned minor redundant conditional expressions and table badge loop in `dashboard/app.py`.

### Files Created
- `.streamlit/config.toml`
- `dashboard/__init__.py`
- `dashboard/data_loader.py`
- `dashboard/theme.py`
- `dashboard/charts.py`
- `dashboard/app.py`
- `tests/test_dashboard.py`

### Files Modified
- `requirements.txt`
- `pyproject.toml`
- `README.md`
- `docs/PROJECT_PLAN.md`
- `docs/IMPLEMENTATION_LOG.md`
- `docs/TEST_REPORT.md`
- `docs/AI_USAGE_LOG.md`

### Tests Executed
- `.venv/bin/pytest -v`: **`180 passed, 1 warning in 33.82s`** (`8/8` dashboard tests; zero Phase 1–8 regressions).
- Re-ran `.venv/bin/pytest tests/test_dashboard.py -v` after minor cleanup in `dashboard/app.py`.

### Status
- Phase 9 final polish complete (no files staged, no commits, no pushes). Waiting for independent review.

### Phase 9 Final Polish (2026-12-28)
1. **Individual SHA-256 copy controls (`dashboard/theme.py`, `dashboard/app.py`):** Added `fingerprint_copy_component_html()` rendered via `st.iframe` (replacing deprecated `st.components.v1.html`, zero warnings) with full 64-hex hashes and per-row Copy buttons for Configuration, Source Dataset, and Output Artifact (`clean_database`) SHA-256 digests, `navigator.clipboard.writeText` + `<textarea>` fallback, `Copied`/`Failed` feedback, `data-copy` attribute escaping, and preserved Download Validated Ledger JSON button.
2. **Data Quality chart polish (`dashboard/charts.py`, `dashboard/app.py`):** Added hover-only `PLOTLY_CHART_CONFIG` (logo hidden, clutter tools removed), `automargin=True`, generous right margins (`r=88` on quality actions, `r=72` on aggregate bars), explicit log₁₀ upper bound headroom so outside labels never clip, and clear subtitle explaining log₁₀ scaling.
3. **Connection Settings privacy (`dashboard/data_loader.py`, `dashboard/app.py`):** Added `friendly_ledger_label()` showing `"Project provenance ledger"` instead of the full local path/username in the normal UI, plus an empty optional override input preserving custom path behavior and `CLINTRACE_API_URL`.
4. **Tests expanded (`tests/test_dashboard.py`, now `22` tests):** Added tests for `fingerprint_copy_component_html()`, `friendly_ledger_label()`, chart margins/log-range/`PLOTLY_CHART_CONFIG`, and default UI sidebar hiding `/Users/` and full ledger path.
5. **Verification:** `.venv/bin/pytest -v` -> **`194 passed, 1 warning in 31.98s`** (`22/22` dashboard tests re-run clean after `st.iframe` swap); all 6 pages verified clean with zero `/Users/`, username, `PT_`, or raw DB filename leaks; `git diff --check` exit code `0`.

### Phase 9 API Connectivity Fix & Visual Refinement (2026-12-28)
1. **Verified HTTP 400 root cause:** Confirmed `HTTP_PROXY`/`HTTPS_PROXY`/`http_proxy`/`https_proxy` were set to `http://127.0.0.1:49286` with no `NO_PROXY`. With default `httpx.Client(trust_env=True)`, requests to `http://127.0.0.1:8000/health` returned `HTTP 400: Direct IP access is not allowed`. With `trust_env=False` inside the sandbox, raw TCP loopback returned `ConnectError: [Errno 1] Operation not permitted` (standard sandbox boundary).
2. **Scoped loopback proxy bypass (`dashboard/data_loader.py`):** Added `is_loopback_url()` (`localhost`, `127.0.0.0/8`, `::1` via `ipaddress.is_loopback`) and `ClinTraceApiClient.trust_env = not is_loopback_url(base_url)` so local FastAPI calls bypass external proxies while remote API hosts keep legitimate corporate proxy settings. Genuine HTTP `400` responses remain visible as `ApiResult(status="ERROR", http_status=400)`.
3. **Visual refinement (`dashboard/theme.py`, `dashboard/app.py`, `dashboard/charts.py`):** Preserved Midnight Navy sidebar, warm neutral canvas, teal accent, and `IBM Plex Sans`/`Mono`. Added the **Verification Chain** traceability rail (`Source Intake` ─ `Normalization` ─ `Privacy Gate` ─ `Verified Claim`), redesigned the research spotlight as a two-zone **Proof Certificate Card** (distinguishing `LIVE API`, `FROM LEDGER · NOT LIVE`, and `COHORT SUPPRESSED`), added subtle KPI index labels (`01`–`04`), refined responsive breakpoints, and replaced deprecated `use_container_width=True` with `width="stretch"`.
4. **Tests expanded (`tests/test_dashboard.py`, now `18` tests):** Added 8 parameterized `is_loopback_url` / `trust_env` tests, `SpyClient` verification that `trust_env` is `[False, True]` for loopback vs remote and genuine HTTP `400` is preserved, and `verification_chain_html()` XSS-escaping test.
5. **Verified all 6 pages on real data:** In-process `TestClient` transport verified `Overview`, `Data Pipeline`, `Data Quality`, `Privacy Center`, `Research Explorer` (incl. `1373463` suppression & `10834-0` Globulin unit separation), and `Provenance Ledger` — zero exceptions, zero `PT_` leaks, zero raw DB filename leaks, zero `use_container_width` deprecation warnings.
6. **Full regression suite:** `.venv/bin/pytest -v` -> **`190 passed, 1 warning in 34.74s`** (`18/18` dashboard tests).

### Historical Phase 8 Iteration (v1.2.0, Superseded by v1.3.0 Above)
1. **Strict `non_secret_config` validation & digest recomputation:** `_validate_run_metadata()` validates every config field against its exact expected value/type/range (`pipeline_version`, `min_cohort_size >= 10`, `research_query_id`, SNOMED/RxNorm/LOINC codes, `hba1c_unit`, float `hba1c_strict_threshold`, strict int `min_adult_age`, `pseudonym_algorithm`, `age_calculation_policy`) and recomputes `compute_config_fingerprint(cfg)` to verify equality with `config_fingerprint_sha256`.
2. **Complete independent ledger reconciliation inside `validate_ledger()`:** Independently verifies per-file `rows_read == rows_accepted + rows_rejected`, `sum(rejection_counts_by_reason) == rows_rejected`, aggregate totals, conservation flags, and per-file SHA-256 recomputation against `source_dataset_fingerprint_sha256` on `SUCCESS`; verifies normalization `rows_in == rows_out + rows_rejected`, rejection-count sums, aggregate totals, and exact cross-stage `norm.rows_in == ing.rows_accepted`.
3. **Privacy & research `SUCCESS` invariants + policy agreement:** Requires `duplicate_pseudonyms_found == 0`, all 5 privacy boolean flags `True`, `classification == "pseudonymized"`, `is_anonymized is False`, `patients_pseudonymized == ingested patients accepted`, all 4 `table_reconciliation` entries matched with unique valid `norm_*` table names, research `sql_validation_status == "PASSED"`, `independent_python_verification_status == "PASSED"`, `methods_agreed is True`, and exact agreement of `privacy.min_cohort_size_policy` and `research_verification.min_cohort_size` with `non_secret_config.min_cohort_size`.
4. **Strict normalization `rules_audit` allowlist & dedup:** Defined `ALLOWED_NORMALIZATION_RULE_IDS` from the exact 19 rule IDs in `clintrace/normalization.py` (including conditional `MED_INVALID_STOP_NULLED`); rejects unknown rule IDs, duplicate rule IDs, and non-strict/negative/bool `affected_rows`.
5. **Logical artifact label (no user-controlled filename):** Replaced `cdb.name` in `output_artifact_fingerprints_sha256` with fixed constant `CLEAN_DB_ARTIFACT_LABEL = "clean_database"` and bumped `LEDGER_SCHEMA_VERSION` from `"1.1.0"` to **`"1.2.0"`**.
6. **Strict UTC-only timestamp:** `_is_valid_utc_iso()` requires `dt.tzinfo is not None` and `dt.utcoffset() == timedelta(0)` (rejects naive timestamps and non-UTC offsets like `+05:30` / `-05:00`).
7. **Ledger regenerated & audited:** `outputs/provenance_ledger.json` (`7,614` bytes, schema **`1.2.0`**, `overall_status: SUCCESS`, `1,891,032` source rows, `1,249` rejected, logical artifact key `clean_database`, research result `66`, zero PII/pseudonyms/secrets/raw DB filenames/intermediate diagnostics).
8. **Verification:** `.venv/bin/pytest -v` -> **`171 passed, 1 existing StarletteDeprecationWarning in 31.88s`** (earlier agent run: `31.52s`; exact `--collect-only` count: **`46/46`** in `tests/test_provenance.py`, **`171/171`** total); `git diff --check` exit code `0`.

### Historical Phase 8 Iterations (Superseded by v1.2.0 Above)

#### Iteration 1 — Initial Phase 8 (`v1.0.0`, superseded)
- Built initial `clintrace/provenance.py`, `clintrace provenance`, and `tests/test_provenance.py` (6 tests; `131 passed, 1 warning in 21.11s`).

#### Iteration 2 — Phase 8 Audit Corrections (`v1.0.0`, superseded)
- Added required source/output checks when paths were supplied, removed `extra_non_secret_config`, added strict 4-table & cross-stage checks, and expanded `tests/test_provenance.py` to 12 tests (`137 passed, 1 warning in 23.09s`).

#### Iteration 3 — Final Allowlist Hardening (`v1.1.0`, superseded)
- Added `PARTIAL` status (CLI exit `2`), strict nested key allowlists (no reliance on forbidden-key blacklists), allowlisted anomaly/rejection/transformation codes, exact version/disclaimer checks, UUID/ISO-8601/`completed_stages`/`failed_stage` checks, and privacy-report type checks (`tests/test_provenance.py`: 24 tests; `149 passed, 1 warning in 25.00s`).

