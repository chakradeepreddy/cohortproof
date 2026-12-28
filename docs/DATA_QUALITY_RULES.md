# CohortProof — Data Quality & Normalization Rules

> Status: Proposed from Phase 0 inspection. Exact affected-row counts will be populated automatically by the pipeline in Phases 1–2 and updated here after execution.

## 1. Ingestion Validation & Rejection Rules (Phase 1)

| Rule ID | Condition | Action | Rejection Reason |
| --- | --- | --- | --- |
| ING-01 | Missing required CSV file or missing required header columns | Fail pipeline loudly | `SCHEMA_VALIDATION_ERROR` |
| ING-02 | Malformed CSV row column count | Reject row, log reason | `MALFORMED_ROW` |
| ING-03 | Blank or duplicate `patients.Id` | Reject duplicate/blank row, log reason | `MISSING_PATIENT_ID` / `DUPLICATE_PATIENT_ID` |
| ING-04 | `PATIENT` missing or not present in valid `patients.Id` | Reject row, log reason | `UNKNOWN_PATIENT_REFERENCE` |
| ING-05 | Exact duplicate row across all columns | Keep first occurrence, reject duplicates | `EXACT_DUPLICATE_ROW` (observed in raw data: 1,249 in `observations.csv`) |

## 2. Date Standardization & Invalid-Date Policy (Phase 2)

- **Format:** Standardize all date columns (`BIRTHDATE`, `DEATHDATE`, `START`, `STOP`, `DATE`) to literal calendar date `YYYY-MM-DD` (SQL `DATE`), extracting the first 10 characters (`SUBSTR(raw, 1, 10)`) **without** timezone conversion.
  - *Why:* 344,937 observations, 7,472 HbA1c rows, and 55/215 metformin earliest `START` timestamps are `>= 18:30:00Z`. Converting to IST (`+05:30`) shifts calendar dates forward by 1 day.
- **Validation:** Parse strictly against real Gregorian calendar dates (rejecting `2021-02-30`, `2020-13-01`, etc., as `INVALID_DATE`).
- **Required dates blank:** Reject rows missing `BIRTHDATE`, `conditions.START`, `medications.START`, or `observations.DATE` as `MISSING_REQUIRED_DATE`.
- **Optional dates blank:** Retain `DEATHDATE`, `conditions.STOP`, and `medications.STOP` as SQL `NULL` (living patient / ongoing condition / ongoing medication).
- **Date order consistency (updated after Phase 0 review):**
  - `DEATHDATE < BIRTHDATE` -> Reject row as `DEATH_BEFORE_BIRTH`.
  - `conditions.STOP < conditions.START` -> Flag/reject as `STOP_BEFORE_START` (0 observed in real dataset).
  - **`medications.STOP < medications.START` (70 rows observed, 0 metformin):** **Do NOT discard the medication record.** Preserve the valid `START` date, set the invalid `STOP` date to SQL `NULL` in the normalized table (Phase 2), set an anomaly flag (`stop_date_invalidated = TRUE`), and record the original anomaly & transformation in the quality/rejection ledger so duration-based calculations cannot be corrupted. In Phase 1 staging, these 70 rows are preserved untouched and logged in `ingestion_anomalies`.

## 3. Medication Normalization Policy (Phase 2)

- Strip strength, dosage form, route, volume prefix, and bracketed brand names (`[Humulin]`, `[Tegretol]`, `[Enovid]`, `[Epogen]`, `[Humalog]`) to derive lowercase normalized `generic_name` (while preserving original `CODE` and `DESCRIPTION`).
- Normalize casing variants within the same RxNorm code (3 codes observed: `1049221`, `1000126`, `583214`).
- For metformin (`CODE = '860975'`), map to `generic_name = 'metformin'` (also match generic token `metformin` so alternate datasets with different metformin RxNorm codes work cleanly without hardcoding a single code alone).
- **Exact duplicates:** Remove exact duplicates across all columns (`EXACT_DUPLICATE_ROW`), keeping the first occurrence (`1,249` rows in `observations.csv`).
- **Semantic duplicates — investigated & preserved (updated after Phase 0 review):**
  - **`observations.csv` (22 extra rows sharing `(PATIENT, DATE, CODE, VALUE, UNITS)`):** Investigation showed **16** differ only in `ENCOUNTER` (both non-blank UUIDs) and **6** differ in `('DESCRIPTION', 'ENCOUNTER')` (e.g., 5 rows of `789-8` `Erythrocytes [#/volume]` vs `RBC Auto (Bld) [#/Vol]`). None involve HbA1c `4548-4`. **Policy:** Preserve all 22 rows and flag them — distinct encounters/panels are not established clinical duplicates.
  - **`medications.csv` (93 rows sharing `(PATIENT, CODE, START, STOP)`):** Investigation showed they differ in `('BASE_COST', 'TOTALCOST')` (35), `('BASE_COST', 'PAYER_COVERAGE', 'TOTALCOST')` (31), `('BASE_COST', 'ENCOUNTER', 'PAYER_COVERAGE', 'TOTALCOST')` (10), `('ENCOUNTER',)` (7), `('ENCOUNTER', 'PAYER')` (6), `('BASE_COST', 'ENCOUNTER', 'TOTALCOST')` (3), and `('BASE_COST', 'ENCOUNTER', 'PAYER', 'TOTALCOST')` (1). None involve metformin `860975`. **Policy:** Preserve all 93 rows and flag them (`is_semantic_dup_variant`) rather than silently dropping billing/dispense variants.

## 4. Laboratory Unit Normalization Policy (Phase 2)

**Guiding rule:** *Never blindly convert a laboratory value without verifying its actual unit and empirical value distribution.*

| LOINC Code | Raw Units | Observed Issue | Approved Rule (Phase 2) |
| --- | --- | --- | --- |
| `4548-4` (HbA1c) | `%` (31,234) | Clean in raw data | Target canonical unit = `%`. Non-`%` or non-numeric injected values -> reject (`UNEXPECTED_LAB_UNIT` / `NON_NUMERIC_LAB_VALUE`). Never silently convert unrecognized units. |
| `6768-6`, `1742-6`, `1920-8` (ALP, ALT, AST) | `U/L` (14,574 each) vs `[iU]/L` (10 each) | Synonymous UCUM notation (`1 [iU]/L = 1 U/L`) | Normalize unit label `[iU]/L` -> `U/L` (factor `1.0`) **only after verifying equivalence**; record 30 affected rows in normalization audit. |
| `10834-0` (Globulin) | `g/L` (12,773: 2.0–3.5) vs `g/dL` (10: 2.4–4.0) | **Likely Synthea unit-labeling anomaly:** values match physiological `g/dL`, not `g/L` | **Do NOT blindly convert `g/L` to `g/dL` (or vice versa).** Preserve original values & units in restricted staging, flag ambiguous records (`unit_quality_flag = 'AMBIGUOUS_UNIT_LABEL'`), and **exclude incompatible measurements from combined-unit aggregations**. |
| `33914-3` (eGFR) | `mL/min/{1.73_m2}` (17,164) vs `mL/min` (14,640) | Clinically distinct definitions / differing medians (25.3 vs 71.0) | **Preserve clinically distinct measurement definitions** unless conversion is demonstrably valid; never merge across definitions in aggregations. |
| Literal `"null"` (`UNITS`) | `"null"` (1,539 rows, all `69453-9`) | String literal instead of SQL `NULL` | Convert literal `"null"` and empty string `""` to SQL `NULL` (documented in Phase 2). |

## 5. Missing-Value & Numeric Policy

- Trim whitespace across string columns.
- Convert empty strings `""` and literal `"null"` (case-insensitive) in optional columns (`STOP`, `DEATHDATE`, `UNITS`, `ENCOUNTER`, `REASONCODE`, `REASONDESCRIPTION`, etc.) to SQL `NULL`.
- Validate `TYPE = 'numeric'` observations parse strictly as finite floats (`NON_NUMERIC_LAB_VALUE` rejection otherwise).
- Record missing-value counts per column before and after normalization in the provenance ledger.

## 6. Affected Row Counts

### Phase 1 — Ingestion (Actual Run: `coherent-clinical-data-csv/`)

| Table | Rows Read | Rows Accepted | Rows Rejected | Rejection Breakdown | Non-Destructive Anomalies Flagged |
| --- | ---: | ---: | ---: | --- | --- |
| `patients.csv` | 3,539 | 3,539 | 0 | None | 0 |
| `conditions.csv` | 35,874 | 35,874 | 0 | None | 0 |
| `medications.csv` | 371,210 | 371,210 | 0 | None | `MED_STOP_BEFORE_START`: 70; `MED_SEMANTIC_DUPLICATE_VARIANT`: 93 |
| `observations.csv` | 1,480,409 | 1,479,160 | 1,249 | `EXACT_DUPLICATE_ROW`: 1,249 | `OBS_SEMANTIC_DUPLICATE_VARIANT`: 22 (`UNITS` literal `"null"`: 1,539 preserved) |
| **Total** | **1,891,032** | **1,889,783** | **1,249** | **100% accounted (`conservation_check_passed = true`)** | **185 flagged rows preserved** |

### Phase 2 — Normalization (Actual Run: `outputs/clintrace_staging.duckdb`)

| Rule ID | Table | Action | Affected Rows |
| --- | --- | --- | ---: |
| `PAT_DATE_STANDARDIZE` | `patients` | Standardize `BIRTHDATE` / `DEATHDATE` to literal `YYYY-MM-DD` `DATE` | 3,539 |
| `PAT_INVALID_DEATHDATE_NULLED` | `patients` | Null invalid optional `DEATHDATE` (preserve patient row) | 0 |
| `PAT_LITERAL_NULL_COERCED` | `patients` | Convert literal `'null'` in `DEATHDATE` to SQL `NULL` | 0 |
| `COND_DATE_STANDARDIZE` | `conditions` | Standardize `START` / `STOP` to literal `YYYY-MM-DD` `DATE` | 35,874 |
| `COND_INVALID_STOP_NULLED` | `conditions` | Null invalid or `STOP < START` condition `STOP` date | 0 |
| `MED_DATE_STANDARDIZE` | `medications` | Standardize `START` / `STOP` to literal `YYYY-MM-DD` `DATE` | 371,210 |
| `MED_STOP_BEFORE_START_NULLED` | `medications` | Preserve valid `START`, set `STOP < START` to `NULL` (`duration_days = NULL`) | **70** |
| `MED_GENERIC_EXACT_CODE_MAP` | `medications` | Verified RxNorm code -> generic map (incl. metformin `860975`: 28,065 rows) | 98,083 |
| `MED_GENERIC_RULE_CLEANED` | `medications` | Conservative strength/form/whitespace stripping | 271,696 |
| `MED_AMBIGUOUS_BRAND_ONLY` | `medications` | Brand-only packs/devices flagged (`generic_name = NULL`, 16 codes) | 1,431 |
| `MED_SEMANTIC_DUP_PRESERVED` | `medications` | Preserved billing/payer/encounter variants (`is_semantic_dup_variant = TRUE`) | **93** |
| `OBS_DATE_STANDARDIZE` | `observations` | Standardize `DATE` to literal `YYYY-MM-DD` `DATE` (no UTC->IST shift) | 1,479,160 |
| `OBS_LITERAL_NULL_UNIT_COERCED` | `observations` | Convert literal `'null'` string in `UNITS` to SQL `NULL` | **1,539** |
| `OBS_SYNONYM_UNIT_NORMALIZED` | `observations` | `[iU]/L` -> `U/L` (ALP/ALT/AST: 30) & `ng/dl` -> `ng/dL` (Free T4: 9), factor `1.0` | **39** |
| `OBS_GLOBULIN_AMBIGUOUS_FLAGGED` | `observations` | Globulin `10834-0` preserved untouched, excluded from combined-unit agg | **12,783** |
| `OBS_EGFR_DISTINCT_DEF_FLAGGED` | `observations` | eGFR `33914-3` definitions kept distinct, excluded from combined-unit agg | **31,804** |
| `OBS_HBA1C_VALIDATED` | `observations` | HbA1c `4548-4` validated numeric `%`, no rounding | **31,233** |
| `OBS_SEMANTIC_DUP_PRESERVED` | `observations` | Preserved distinct-encounter/description variants (`is_semantic_dup_variant = TRUE`) | **22** |

*Note:* Row conservation passed on all four tables (`1,889,783 in == 1,889,783 out + 0 rejected`). `stg_*` raw tables remain completely unmodified.

### Phase 3 — Privacy Engine Reconciliation (`outputs/clintrace_clean.duckdb`)

| Normalized Table | Clean Table | Rows In | Rows Out | Reconciled | Columns Retained / Original |
| --- | --- | ---: | ---: | --- | ---: |
| `norm_patients` | `clean_patients` | 3,539 | 3,539 | `True` | 2 / 28 |
| `norm_conditions` | `clean_conditions` | 35,874 | 35,874 | `True` | 6 / 9 |
| `norm_medications` | `clean_medications` | 371,210 | 371,210 | `True` | 9 / 20 |
| `norm_observations` | `clean_observations` | 1,479,160 | 1,479,160 | `True` | 10 / 15 |

All row-level clinical data-quality flags (`stop_date_invalidated`, `duration_days`, `mapping_method`, `unit_quality_flag`, `include_in_combined_unit_agg`, `is_semantic_dup_variant`) are preserved intact in `clean_*`. Only identifying, financial, unnecessary demographic, raw-value, and free-text (`value_text`) columns were minimized.

