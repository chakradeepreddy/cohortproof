# ClinTrace — Test Report

> Status: Phase 0 complete. Automated test suite will be created and executed starting in Phase 1. No application test results are claimed yet.

## Planned Test Categories

| Category | Status | Scope |
| --- | --- | --- |
| Phase 0 Profiling Scripts | Executed (read-only) | Full scan of 4 raw CSVs (1,891,032 rows); exit code 0 in ~20s. |
| Ingestion Unit & Integration Tests | **PASS (5/5 in 5.32s)** | Missing dir, missing file, missing column, malformed rows (missing & extra cols), dup/blank patient IDs, orphan FKs, exact dup removal, semantic dup & `STOP < START` preservation, literal `"null"` preservation, PII-free rejection logs, full 1.89M-row real dataset run. |
| Normalization Tests | **PASS (4/4; total 9/9 in 8.89s re-run)** | Date-only, UTC TS, `18:29:59Z`/`18:30:00Z` boundary (no IST shift), impossible/blank/leap dates, generic drug mapping & brand-only flagging, `STOP < START` preservation, Globulin/eGFR/ALP/ALT/AST/T4/HbA1c unit rules, literal `"null"` coercion, `NaN`/non-numeric/bad-unit rejection, staging immutability, PII-free logs, full 1.89M-row real dataset run. |
| Privacy & Leak Tests | **PASS (6/6; total 15/15 in 9.39s)** | Stable HMAC determinism, different-key mismatch, uniqueness, `0600` key file & env override, birthday & leap-year age boundaries, missing metformin age=`NULL`, SSN-collision independence, staging byte-for-byte immutability, zero schema/value/secret leakage, free-text drop check, rerun idempotency, gitignore check, real 1.89M-row dataset run. |
| Research Query Edge-Case Tests | **PASS (3/3; total 18/18 in 11.24s)** | All 22 required edge cases (T2D before/after/absent, age 17/18/>18, multi-metformin earliest date, multi-HbA1c dedup, `5.7` strict vs `5.69`/`5.71`, same-day/day-after/day-before, missing dates, wrong code/unit, `NaN`/`Inf`/text, exact dup obs), staging-DB rejection, clean-DB byte-for-byte immutability, small-count suppression & zero `PT_` leakage in report, real clean-DB result **`66`** (`primary_sql == independent_python == 66`). |
| Query API & Suppression Tests | **PASS (4/4; total 22/22)** | Startup rejection of missing/staging DB and `min_cohort_size < 10` (`1`, `5`, `9`) vs acceptance (`10`, `15`); zero suppressed-group metadata or `suppressed_groups` counts across diagnoses/medications/labs; medication & lab exact `9` (`403`/omitted) vs `10` (`200`/disclosed); real rare drug `canagliflozin` (`1373463` -> `403`/omitted); `/research/metformin-hba1c` suppresses `0` (`403`) and `9` (`403`), allows `10` (`200`) and real `66` (`200`) with exact 8 public keys (no `intermediate_diagnostics`, `primary_sql_count`, or `independent_verification_count`); Globulin/eGFR unit separation & generic warnings; raw `min`/`max` omitted; SQL injection safety; parameter validation (`422`); zero `PT_` and sample direct IDs/SSNs/addresses/names across all responses; clean-DB byte-for-byte immutability. |
| Mandatory Bad-Input Adversarial Tests | Not started (Phase 6) | (1) Wrong lab unit, (2) Impossible date, (3) Unknown patient, (4) Small-cohort suppression. |
| Date-Shift Invariance Bonus Test | Not started (Phase 7) | Per-patient shift across all 4 CSVs; assert research answer identical. |
| Fresh Environment & Alternate Folder Test | Not started (Phase 9) | Clean venv, one-command pipeline on alternate dataset folder. |

## Adversarial Bad-Input Test Log (Template for Phase 6)

| Test ID | Scenario | Input Introduced | Expected Behaviour | Actual Behaviour | Pass/Fail | Handling Mechanism |
| --- | --- | --- | --- | --- | --- | --- |
| ADV-01 | Incorrect lab unit | TBD (Phase 6) | TBD | TBD | Pending | TBD |
| ADV-02 | Impossible date | TBD (Phase 6) | TBD | TBD | Pending | TBD |
| ADV-03 | Unknown patient reference | TBD (Phase 6) | TBD | TBD | Pending | TBD |
| ADV-04 | Small-cohort privacy suppression | TBD (Phase 6) | TBD | TBD | Pending | TBD |

## Phase 2 Focused Verification Audit (2026-12-28)

Read-only audit executed against `outputs/clintrace_staging.duckdb` without modifying implementation code:

- **Medication mapping:** All 14 `EXACT_RXNORM_GENERIC_MAP` entries match actual source descriptions (incl. `834357`: `'3 ML Amiodarone hydrocholoride 50 MG/ML Prefilled Syringe'` -> `'amiodarone'`). All `1,431` ambiguous brand-only rows preserved (`generic_name = NULL`). Metformin `860975`: `28,065` rows, `215` distinct patients, `0` other rows mentioning `metform`.
- **Date normalization:** `0` literal `YYYY-MM-DD` mismatches across all 7 date columns (incl. `86,443` med `START`, `83,750` med `STOP`, `344,612` obs `DATE` timestamps `>= 18:30:00Z`). Only `70` optional `medications.STOP` values invalidated (`STOP < START`). Raw `stg_*` dates untouched.
- **Lab normalization:** Globulin `10834-0` (`12,773` `g/L` + `10` `g/dL` = `12,783`) has `0` value changes, flagged `AMBIGUOUS_UNIT_LABEL`, `include_in_combined_unit_agg = FALSE`. eGFR `33914-3` (`14,640` `mL/min` + `17,164` `mL/min/{1.73_m2}` = `31,804`) kept distinct, `include_in_combined_unit_agg = FALSE`. Synonymous units: `39` rows normalized (`1742-6` ALT `10`, `1920-8` AST `10`, `6768-6` ALP `10`, `3024-7` Free T4 `9`), `0` value changes. HbA1c `4548-4`: `31,233` rows, `100%` `%`, `0` string/double differences, max `1` decimal place (`> 5.7`: `14,212`, `= 5.7`: `168`, `< 5.7`: `16,853`).
- **Row conservation:** `patients` `3,539 == 3,539 + 0`, `conditions` `35,874 == 35,874 + 0`, `medications` `371,210 == 371,210 + 0` (`70` field-null tx, `93` flagged semantic variants), `observations` `1,479,160 == 1,479,160 + 0` (`39` unit-synonym tx, `22` flagged semantic variants).
- **Pre-privacy confirmation:** `norm_patients` still contains `patient_id`, `birth_date`, `death_date`, `ssn`, `drivers`, `passport`, `first_name`, `last_name`, `address`. Neither `ingestion_report.json` nor `normalization_report.json` claims anonymization or researcher-safe status.
- **Full pytest re-run:** `.venv/bin/pytest -v` -> **9 passed in 8.89s** (0 failed).

