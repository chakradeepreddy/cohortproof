# CohortProof — Privacy Design

> Status: Initial design from Phase 0 audit. Controls will be implemented in Phase 3 & Phase 5 and verified in Phase 6.

## 1. Identifier Inventory (Phase 0 Audit)

### Direct Identifiers (must be dropped or pseudonymized)
- `patients.csv`: `Id`, `SSN`, `DRIVERS`, `PASSPORT`, `PREFIX`, `FIRST`, `LAST`, `SUFFIX`, `MAIDEN`, `ADDRESS`, `CITY`, `ZIP`, `LAT`, `LON`, `BIRTHPLACE`
- `conditions.csv`: `PATIENT`, `ENCOUNTER`
- `medications.csv`: `PATIENT`, `ENCOUNTER`, `PAYER`
- `observations.csv`: `PATIENT`, `ENCOUNTER`

### Quasi-Identifiers & Restricted Fields (updated after Phase 0 review)
- **`BIRTHDATE` (restricted internal use only):** Required exclusively in the restricted transformation stage to compute exact patient age on the first metformin date (and safe age bands if needed). **Must be removed from researcher-facing analytical tables and outputs.** Never expose `BIRTHDATE` through the API, dashboard, or reports. Included in the temporary date-shift bonus transformation (Phase 7) so age relationships remain unchanged.
- `DEATHDATE` (restricted; also `69453-9` Cause of Death observation)
- `COUNTY`, `STATE`, `RACE` (`other`=3, `native`=9 are `< 10`!), `ETHNICITY`, `GENDER`, `MARITAL`
- `HEALTHCARE_EXPENSES`, `HEALTHCARE_COVERAGE`, medication cost columns

### Key Finding on Pseudonymization Source
- `SSN` has **7 synthetic collisions** (3,532 distinct across 3,539 rows) and `DRIVERS` has **59 collisions**.
- Therefore, pseudonymization MUST derive from `patients.Id` (verified 3,539 unique primary keys), never `SSN` or `DRIVERS`.

## 2. Implemented Pseudonymization & Data Minimization (Phase 3)

- **Algorithm:** `HMAC-SHA256(secret_key, patients.Id)` formatted as `PT_<32 lowercase hex chars>` (128-bit collision-safe token).
- **Important privacy semantics:** **Pseudonymization is NOT equivalent to anonymization.** Stable pseudonyms remain linkable across all four clinical tables and across reruns with the same secret key. Aggregate-only API access and `MIN_COHORT_SIZE = 10` suppression remain mandatory.
- **Key Management:**
  - Cryptographically random 256-bit key generated on first run at `secrets/pseudonym.key` with POSIX permissions `0600` (`-rw-------`).
  - Ignored by Git (`git check-ignore` verified for `secrets/pseudonym.key`, `outputs/clintrace_clean.duckdb`, `outputs/privacy_report.json`).
  - Supports `CLINTRACE_PSEUDO_KEY` environment-variable override for isolated automated tests (never logged or printed).
  - **Key rotation note:** Rotating `secrets/pseudonym.key` changes every `patient_pseudo_id` and breaks longitudinal linkage with prior clean databases; rotation requires a controlled full reprocessing of downstream artifacts.
- **No Reversible Mapping Table:** `_ephemeral_id_map` exists strictly as a DuckDB `TEMP` table during build and is explicitly dropped before committing `outputs/clintrace_clean.duckdb`.
- **Restricted Derived Age:** `age_at_first_metformin` is computed during restricted read-only processing from `birth_date` and earliest valid metformin (`860975`) `start_date` using exact leap-year-aware calendar logic, then `birth_date` and `death_date` are dropped. Age itself can still be a quasi-identifier, so it must never be returned at patient level through the external API.
- **Deliberate Free-Text & Quasi-Identifier Minimization:** Beyond direct identifiers, `clean_patients` drops `marital`, `race`, `ethnicity`, `gender`, `state`, `county`, `healthcare_expenses`, and `healthcare_coverage`; `clean_medications` drops `base_cost`, `payer_coverage`, `dispenses`, `total_cost`, raw `description`, `normalized_description`, `reason_code`, and `reason_description`; `clean_observations` drops `value_raw`, `unit_original`, and **`value_text`** (after discovering **2,144 unique ECG procedure text strings** in `29303009` and **1,539 `69453-9` cause-of-death labels**).
- **Verified Leakage Scans (`outputs/privacy_report.json`):** `schema_leakage_passed = true`, `value_leakage_passed = true` (0 hits across patient IDs, encounter IDs, payer IDs, SSNs, driver licences, passports, addresses, full names, birth dates, death dates), `secret_leakage_passed = true`, `referential_integrity_passed = true`, `reproducibility_check_passed = true`.

## 3. Output Safeguards

- API and dashboard expose **aggregate statistics only** — zero individual rows, zero `patient_pseudo_id` listings, zero raw `patients.csv` records.
- Rejection logs record table name, row index, and reason code — **never** patient names, addresses, SSNs, or original UUIDs.
- Structured automated leak-check tests scan DuckDB tables, JSON provenance reports, API JSON responses, error messages, and logs for original names, SSNs, addresses, and UUIDs from the source dataset.

## 4. Minimum Cohort Suppression

- Constant: `MIN_COHORT_SIZE = 10` (consistent across every API endpoint and dashboard table).
- **Implemented API enforcement (Phase 5, post-audit):**
  - `create_app()` strictly enforces `min_cohort_size >= MIN_COHORT_SIZE` (10); values `< 10` raise `ValueError`.
  - Targeted/filtered queries matching `0 < distinct_patients < min_cohort_size` return a generic **HTTP `403` (`COHORT_SUPPRESSED`)** with zero counts, zero group metadata, and no `suppressed` hint flags.
  - Breakdown/list endpoints (`/aggregate/diagnoses`, `/aggregate/medications`, `/aggregate/labs`) filter strictly in SQL via `HAVING COUNT(DISTINCT patient_pseudo_id) >= ?`, completely omitting small groups and removing `suppressed_groups` counts and `suppressed` labels so neither the identity nor count of rare groups leaks.
  - `/research/metformin-hba1c` suppresses **every** final count `< min_cohort_size` (including `0`) with HTTP `403` `COHORT_SUPPRESSED`, and returns only the final count plus verification metadata (omitting `intermediate_diagnostics`, `primary_sql_count`, and `independent_verification_count`). Full internal diagnostics remain preserved only inside the restricted Phase 4 `outputs/research_report.json`.
  - Lab endpoints omit raw `min`/`max` and report robust percentiles (`p25`, `median`, `p75`) plus `mean` only for eligible cohorts (`>= min_cohort_size`).
  - Unfiltered breakdown endpoints return only disclosed `>= min_cohort_size` groups (targeted queries matching `0` rows on `/aggregate/*` return empty lists without implying a hidden individual).
  - **Honest limitation:** Single-query `< 10` suppression reduces direct small-cell disclosure but does **not** provide full protection against arbitrary overlapping queries, threshold sweeps, or all differencing attacks. Those require stateful query auditing/budgeting, complementary suppression, coarse binning, or formal differential privacy.

## 5. Cumulative-Query & Differencing Disclosure Risks

Even when every single query refuses counts `< 10`, overlapping aggregate queries can still leak an individual:

1. **Differencing attack:**
   - Query A: `count(T2D AND age >= 18)` = 215
   - Query B: `count(T2D AND age >= 18 AND NOT race = 'other')` = 212
   - Attacker subtracts: `215 - 212 = 3` (and with one more attribute can isolate `1` individual!).
2. **Reconstruction / attribute inference:** Repeated threshold sweeps on HbA1c (`> 5.7`, `> 5.8`, `> 5.9`) or age bounds (`>= 65`, `>= 66`) let an attacker pinpoint a single patient's exact lab value or age.
3. **Min/Max leakage:** Returning exact `min`/`max` of a lab value on a cohort of 10 exposes the two extreme patients' exact readings.

### Appropriate Mitigations (Documented)
- **Complementary (secondary) suppression:** When one cell in a breakdown table is suppressed (`< 10`), suppress the next smallest cell so the hidden value cannot be solved by subtracting from the total.
- **Query auditing & budget tracking:** Log normalized query predicates per researcher identity and block near-identical differencing queries.
- **Coarse binning / rounding:** Bucket ages (e.g., 5- or 10-year bands), round counts to multiples of 5, and report percentiles (p25/median/p75) instead of raw min/max.
- **Differential Privacy (formal bound):** Add calibrated Laplace/Gaussian noise under a per-user privacy budget (`epsilon`) — intentionally out of scope until all mandatory requirements are completed and verified.

## 6. Data Provenance & Quality Ledger Boundaries (Phase 8, Schema v1.3.0)

- **Artifact:** `outputs/provenance_ledger.json` (schema version `1.3.0`, generated via `clintrace provenance`).
- **Primary privacy control (allowlist, not blacklist):** Every top-level section and nested object in the ledger enforces an exact allowed-key schema (`_require_exact_keys`), and copied identifiers/strings are restricted to finite allowlists (`ALLOWED_INGESTION_REJECTION_CODES`, `ALLOWED_INGESTION_ANOMALY_CODES`, `ALLOWED_NORMALIZATION_REJECTION_CODES`, `ALLOWED_NORMALIZATION_TRANSFORMATION_CODES`, `ALLOWED_NORMALIZATION_RULE_IDS` [exact 19 IDs from `normalization.py`, no duplicates], `ALLOWED_LEDGER_PRIVACY_RECONCILIATION_KEYS = {"norm_table", "norm_rows", "clean_rows", "matched"}`, `ALLOWED_OUTPUT_ARTIFACT_LABELS = {"clean_database"}`, `EXPECTED_PSEUDONYM_ALGORITHM = "HMAC-SHA256"`, package `__version__`, and canonical `EXPECTED_OBSERVATIONAL_DISCLAIMER`). No finite forbidden-key blacklist is claimed to detect all possible PII; strict structural allowlisting is the primary control.
- **Independent validation & artifact privacy:** `validate_ledger()` validates exact values and recomputes `config_fingerprint_sha256` and `source_dataset_fingerprint_sha256` from per-file digests; independently verifies all ingestion/normalization row arithmetic, cross-stage reconciliation, and all 4 preserved minimal `privacy.table_reconciliation` records (no column names or identifiers); enforces privacy/research `SUCCESS` invariants and cohort-size consistency across sections; requires strict UTC (`utcoffset == 0`) timestamps; and records the clean DuckDB under the fixed logical label `"clean_database"` rather than any user-controlled filename.
- **Permitted contents:** Aggregate row counts, minimal table-reconciliation counts (`norm_table`, `norm_rows`, `clean_rows`, `matched`), allowlisted rejection/anomaly/transformation codes, SHA-256 fingerprints of source CSVs / allowlisted scalar non-secret configuration / `clean_database`, privacy validation booleans, and research verification status.
- **Explicitly excluded:** Patient IDs, pseudonyms (even format literals containing `PT_`), names, DOBs, MRNs, addresses, SSNs, encounter/payer IDs, column lists inside `table_reconciliation`, arbitrary filenames, raw CSV rows, free text, arbitrary copied strings/disclaimers/versions, secret keys, env vars, arbitrary nested config objects, `intermediate_diagnostics`, `primary_sql_count`, and `independent_verification_count`. Research counts `< MIN_COHORT_SIZE` (including `0`) are suppressed (`qualifying_patient_count: null`, `suppressed: true`, `final_result_available: false`).
- **Complete vs `PARTIAL` vs `FAILED` status:** Complete `SUCCESS` (CLI exit `0`) requires all four core stages to pass AND valid 64-hex SHA-256 fingerprints for both the source dataset and `clean_database`. If all core stages pass but either fingerprint input is intentionally omitted, the ledger reports `PARTIAL` (`safe_error_category: "MISSING_REQUIRED_FINGERPRINT"`, CLI exit `2`) — never `SUCCESS`. Any missing, invalid, or unreadable supplied artifact or stage report yields `FAILED` (CLI exit `1`).
- **Classification honesty:** The ledger always records `classification: "pseudonymized"` and `is_anonymized: false`, and `validate_ledger()` rejects `is_anonymized: true`.
- **What fingerprints prove / do not prove:** SHA-256 fingerprints verify byte-level identity and integrity of inputs, non-secret configuration, and output artifacts. They do **not** prove clinical or medical correctness of the underlying data or findings.
- **Verified real-data ledger audit & tests (schema v1.3.0):** `outputs/provenance_ledger.json` reports `SUCCESS` (`8,211` bytes, `1,891,032` source rows, `1,249` rejected, `4` matched `privacy.table_reconciliation` records, logical artifact key `clean_database`, research result `66`, `is_anonymized: false`, zero PII/pseudonyms/secrets/raw DB filenames/column lists/intermediate diagnostics). Verified with `47/47` provenance tests and `172/172` total tests passing (`31.49s`, 1 existing `StarletteDeprecationWarning`).

## 7. Known Limitations
- Quasi-identifier combinations across external datasets can still pose re-identification risk if row-level access were ever granted (prevented here by aggregate-only API).
- If `secrets/pseudonym.key` is lost, rerunning the pipeline generates new pseudonymous IDs that cannot be linked to prior runs.

