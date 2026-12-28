# CohortProof — Data Dictionary (Verified from Phase 0 Inspection)

Source directory inspected: `coherent-clinical-data-csv/` (synthetic Synthea-format cohort, ~325 MiB / 341 MB decimal total).
All findings below come directly from full-file Phase 0 profiling of all 1,891,032 rows.

## Summary & Relationships

| File | Size | Rows | Primary / Foreign Keys | Date Format |
| --- | --- | --- | --- | --- |
| `patients.csv` | 0.99 MiB (1,036,632 B) | 3,539 | `Id` (PK, 3,539 distinct, 0 dup) | `YYYY-MM-DD` |
| `conditions.csv` | 4.31 MiB (4,516,389 B) | 35,874 | `PATIENT` -> `patients.Id` (0 orphans) | `YYYY-MM-DD` |
| `medications.csv` | 86.90 MiB (91,120,742 B) | 371,210 | `PATIENT` -> `patients.Id` (0 orphans) | `YYYY-MM-DDTHH:MM:SSZ` |
| `observations.csv` | 232.94 MiB (244,260,089 B) | 1,480,409 | `PATIENT` -> `patients.Id` (0 orphans) | `YYYY-MM-DDTHH:MM:SSZ` |

---

## 1. `patients.csv` (25 columns)

| Column | Observed Format / Type | Blank Count | Distinct | Privacy Classification |
| --- | --- | --- | --- | --- |
| `Id` | UUID string | 0 | 3,539 | **Direct ID** -> pseudonymize to `patient_pseudo_id` |
| `BIRTHDATE` | `YYYY-MM-DD` (1911-09-06 to 2003-07-15) | 0 | 1,947 | Quasi-identifier (needed for exact age calculation) |
| `DEATHDATE` | `YYYY-MM-DD` (1916-01-08 to 2021-07-13) | 2,000 | 1,475 | Quasi-identifier |
| `SSN` | Formatted string | 0 | 3,532 (7 collisions) | **Direct ID** -> drop/redact |
| `DRIVERS` | Alphanumeric ID | 55 | 3,425 (collisions) | **Direct ID** -> drop/redact |
| `PASSPORT` | Alphanumeric ID | 104 | 3,435 non-blank (+blank) | **Direct ID** -> drop/redact |
| `PREFIX` | Salutation string | 60 | 4 | Direct PII -> drop |
| `FIRST` | Name string | 0 | 2,212 | **Direct PII** -> drop |
| `LAST` | Name string | 0 | 629 | **Direct PII** -> drop |
| `SUFFIX` | Name suffix | 3,477 | 4 | Direct PII -> drop |
| `MAIDEN` | Maiden name | 2,424 | 492 | **Direct PII** -> drop |
| `MARITAL` | `M` (2,604), `S` (643), blank (292) | 292 | 3 | Quasi-identifier |
| `RACE` | `white` (2,978), `black` (316), `asian` (233), `native` (9), `other` (3) | 0 | 5 | Quasi-identifier (**`< 10` counts exist!**) |
| `ETHNICITY` | `nonhispanic` (3,202), `hispanic` (337) | 0 | 2 | Quasi-identifier |
| `GENDER` | `M` (1,978), `F` (1,561) | 0 | 2 | Quasi-identifier |
| `BIRTHPLACE` | City/state/country string | 0 | 424 | Quasi-identifier / indirect ID -> drop |
| `ADDRESS` | Street address | 0 | 3,539 | **Direct PII** -> drop |
| `CITY` | Municipality name | 0 | 322 | Quasi-identifier -> drop |
| `STATE` | `Massachusetts` (all rows) | 0 | 1 | Safe coarse geography |
| `COUNTY` | County name | 0 | 14 | Quasi-identifier |
| `ZIP` | Postal code | 1,660 | 271 | Quasi-identifier -> drop |
| `LAT` | Latitude float | 0 | 3,539 | **Direct geo-identifier** -> drop |
| `LON` | Longitude float | 0 | 3,539 | **Direct geo-identifier** -> drop |
| `HEALTHCARE_EXPENSES` | Numeric | 0 | 3,539 | Sensitive financial / quasi-identifier |
| `HEALTHCARE_COVERAGE` | Numeric | 0 | 3,386 | Sensitive financial / quasi-identifier |

*Anomalies:* 0 duplicate `Id`, 0 exact duplicate rows, 0 `DEATHDATE < BIRTHDATE`, 0 invalid dates.

---

## 2. `conditions.csv` (6 columns)

| Column | Observed Format / Type | Blank Count | Distinct | Notes |
| --- | --- | --- | --- | --- |
| `START` | `YYYY-MM-DD` (1912-01-22 to 2021-07-21) | 0 | 17,396 | Date only (no time component) |
| `STOP` | `YYYY-MM-DD` (1912-03-30 to 2021-07-21) | 22,007 | 7,771 | Blank = ongoing/unresolved condition |
| `PATIENT` | UUID FK -> `patients.Id` | 0 | 3,535 | 0 orphan rows (4 patients have no conditions) |
| `ENCOUNTER` | UUID | 0 | 31,091 | **Identifier** -> drop or pseudonymize |
| `CODE` | SNOMED CT code string | 0 | 152 | 1:1 with `DESCRIPTION` |
| `DESCRIPTION` | Condition name | 0 | 152 | Type 2 diabetes target: `44054006` = `Diabetes` (382 rows, 382 patients) |

### Diabetes-Related SNOMED Codes Found
- `15777000` — `Prediabetes` (1,516 rows) — **excluded** from target T2D definition.
- `44054006` — `Diabetes` (382 rows, 382 distinct patients) — **target T2D code**.
- Complication/other codes (`127013003`, `368581000119106`, `422034002`, `1551000119108`, `90781000119102`, `97331000119101`, `1501000119109`, `60951000119105`, `427089005`, `157141000119108`).

*Anomalies:* 0 exact duplicates, 0 semantic duplicates `(PATIENT, CODE, START)`, 0 `STOP < START`, 0 invalid dates.

---

## 3. `medications.csv` (13 columns)

| Column | Observed Format / Type | Blank Count | Distinct | Notes |
| --- | --- | --- | --- | --- |
| `START` | `ISO8601_Z` (1912-01-23 to 2021-07-22) | 0 | >50,000 | 371,208 non-midnight timestamps |
| `STOP` | `ISO8601_Z` (1912-02-06 to 2021-07-22) | 11,819 | >50,000 | Blank = active/ongoing medication |
| `PATIENT` | UUID FK -> `patients.Id` | 0 | 3,447 | 0 orphan rows (92 patients have no meds) |
| `PAYER` | UUID | 0 | 10 | **Identifier** -> drop or pseudonymize |
| `ENCOUNTER` | UUID | 0 | >50,000 | **Identifier** -> drop or pseudonymize |
| `CODE` | RxNorm code string | 0 | 161 | 3 codes have case-variant descriptions |
| `DESCRIPTION` | Drug strength/form/name string | 0 | 164 | 5 entries include bracketed brand names (`[Humulin]`, `[Tegretol]`, `[Enovid]`, `[Epogen]`, `[Humalog]`) |
| `BASE_COST` | Numeric | 0 | >50,000 | Financial |
| `PAYER_COVERAGE` | Numeric | 0 | 48,007 | Financial |
| `DISPENSES` | Integer | 0 | 987 | Dispense count |
| `TOTALCOST` | Numeric | 0 | >50,000 | Financial |
| `REASONCODE` | SNOMED code string | 83,270 | 41 | Optional indication |
| `REASONDESCRIPTION` | Condition description | 83,270 | 41 | Optional indication |

### Metformin Representation
- **Single RxNorm code:** `860975`
- **Description:** `24 HR Metformin hydrochloride 500 MG Extended Release Oral Tablet`
- **Volume:** 28,065 rows across 215 distinct patients (all 215 patients have multiple rows; 0 blank `START`; 0 `STOP < START`).
- **Other diabetes drugs present:** `897122` (liraglutide, 54 rows), `1373463` (canagliflozin, 1 row — `< 10`!), `106892` (Humulin, 42,284 rows), `865098` (Humalog, 73 rows).

*Anomalies:* 0 exact duplicates, **93 semantic duplicate keys** `(PATIENT, CODE, START, STOP)` differing in `BASE_COST`/`TOTALCOST`/`PAYER_COVERAGE`/`ENCOUNTER`/`PAYER`, **70 rows where `STOP < START`** (max 6 days difference; none are metformin).

---

## 4. `observations.csv` (8 columns — note: NO `CATEGORY` column)

| Column | Observed Format / Type | Blank Count | Distinct | Notes |
| --- | --- | --- | --- | --- |
| `DATE` | `ISO8601_Z` (1911-12-24 to 2021-07-24) | 0 | >50,000 | All 1,480,409 rows have non-midnight times; 344,937 are `>= 18:30:00Z` |
| `PATIENT` | UUID FK -> `patients.Id` | 0 | 3,539 | 0 orphan rows |
| `ENCOUNTER` | UUID | 69,531 | >50,000 | **Identifier** -> drop or pseudonymize |
| `CODE` | LOINC / SNOMED code string | 0 | 155 | 21 codes have multiple `DESCRIPTION` strings |
| `DESCRIPTION` | Observation label | 0 | 167 | `5767-9` maps to BOTH `Appearance of Urine` and `Odor of Urine` |
| `VALUE` | Numeric or text string | 0 | 9,097 | 0 `TYPE='numeric'` rows fail float parsing |
| `UNITS` | Unit string | 51,831 | 40 | Also **1,539 literal `"null"` strings** (all `69453-9` Cause of Death) |
| `TYPE` | `numeric` (1,372,101) / `text` (108,308) | 0 | 2 | Clean enum |

### HbA1c Representation
- **LOINC Code:** `4548-4`
- **Description:** `Hemoglobin A1c/Hemoglobin.total in Blood`
- **Unit:** `%` (100% of all 31,234 rows)
- **Type:** `numeric` (100% of all 31,234 rows; 0 non-numeric, 0 blank dates)
- **Distinct patients:** 1,786
- **Value range:** `2.3%` to `9.6%`
- **Near-midnight UTC timestamps (`>= 18:30:00Z`):** 7,472 rows (would shift forward 1 calendar day if converted to IST `+05:30`!)

### Multi-Unit LOINC Codes Detected

| LOINC Code | Description | Unit A (count, min–median–max) | Unit B (count, min–median–max) | Risk |
| --- | --- | --- | --- | --- |
| `10834-0` | Globulin | `g/L` (12,773: 2.0–2.7–3.5) | `g/dL` (10: 2.4–3.4–4.0) | **Critical:** `g/L` values are in physiological `g/dL` magnitude (2.0–3.5)! Blind conversion by 10x would corrupt data. |
| `33914-3` | eGFR | `mL/min/{1.73_m2}` (17,164: 1.0–25.3–161.0) | `mL/min` (14,640: 4.0–71.0–160.5) | Different labels / overlapping distributions (BSA-normalized vs unlabeled). |
| `6768-6` | Alkaline phosphatase | `U/L` (14,574: 20.0–80.0–140.0) | `[iU]/L` (10: 32.4–72.2–104.6) | Synonymous unit notation (`1 [iU]/L = 1 U/L`). |
| `1742-6` | ALT | `U/L` (14,574: 0.0–37.9–60.0) | `[iU]/L` (10: 104.6–145.7–199.4) | Synonymous notation; `[iU]/L` rows are labeled `ALT (Elevated)`. |
| `1920-8` | AST | `U/L` (14,574: 0.0–22.7–40.0) | `[iU]/L` (10: 100.3–134.8–194.7) | Synonymous notation; `[iU]/L` rows are labeled `AST (Elevated)`. |

*Anomalies:* **1,249 exact duplicate rows**, **1,271 semantic duplicate keys** `(PATIENT, DATE, CODE, VALUE, UNITS)` (22 differ in `ENCOUNTER`, 6 in `DESCRIPTION`).

---

## 5. Clean Pseudonymized Analytical Schema (`outputs/clintrace_clean.duckdb` — Phase 3)

Minimized from `norm_*` using HMAC-SHA256 pseudonymization (`PT_<32 hex>`) with zero direct identifiers, zero `ENCOUNTER`/`PAYER` IDs, zero `birth_date`/`death_date`, zero financial/demographic quasi-identifiers, and zero free-text notes (`value_text` dropped after discovering 2,144 unique ECG notes and 1,539 cause-of-death labels).

| Table | Rows | Columns Retained |
| --- | ---: | --- |
| `clean_patients` | 3,539 | `patient_pseudo_id`, `age_at_first_metformin` (`NULL` for 3,324 non-metformin patients; derived for 215) |
| `clean_conditions` | 35,874 | `patient_pseudo_id`, `start_date`, `stop_date`, `stop_date_invalidated`, `diagnosis_code`, `diagnosis_description` |
| `clean_medications` | 371,210 | `patient_pseudo_id`, `start_date`, `stop_date`, `stop_date_invalidated`, `duration_days`, `medication_code`, `generic_name`, `mapping_method`, `is_semantic_dup_variant` |
| `clean_observations` | 1,479,160 | `patient_pseudo_id`, `obs_date`, `observation_code`, `description`, `obs_type`, `numeric_value`, `normalized_unit`, `unit_quality_flag`, `include_in_combined_unit_agg`, `is_semantic_dup_variant` |
| `privacy_metadata` | 1 | `pipeline_version`, `pseudonym_algorithm`, `pseudonym_format`, `is_anonymized` (`FALSE`), `requires_aggregate_suppression` (`TRUE`), `min_cohort_size` (`10`), `created_at_utc` |

---

## 6. Official Research Query Cohort Definitions (Phase 4)

- **Type 2 Diabetes:** `clean_conditions.diagnosis_code = '44054006'` on **any** date.
- **First Metformin Date:** `MIN(clean_medications.start_date)` where `medication_code = '860975'` and `start_date IS NOT NULL` (ignores `stop_date`).
- **Adult Eligibility:** `clean_patients.age_at_first_metformin >= 18` (pre-derived inside Phase 3 restricted processing; no birthdates exist in clean DB).
- **Qualifying HbA1c:** `clean_observations` where `observation_code = '4548-4'`, `obs_type = 'numeric'`, `normalized_unit = '%'`, `isfinite(numeric_value)`, `numeric_value > 5.7` (strict), and `obs_date > first_metformin_date` (strict calendar day).
- **Aggregation:** `COUNT(DISTINCT patient_pseudo_id)` = **`66`** (verified independently in pure Python; observational only, not causal).

