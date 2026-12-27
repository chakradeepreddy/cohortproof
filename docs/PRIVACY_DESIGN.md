# ClinTrace — Privacy Design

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

## 2. Pseudonymization Mechanism (Phase 3)

- **Algorithm:** `HMAC-SHA256(secret_key, original_id)` truncated/encoded to a readable stable prefix (e.g., `PT_` + 16 hex chars, giving 64-bit collision-safe token for cohorts of millions — or full 32 hex chars for 128-bit space).
- **Key Management:**
  - Generate a random 256-bit key locally on first run (`secrets/pseudonym.key`, `0600` permissions).
  - Never commit to Git (already ignored by `.gitignore` `secrets/` and `*.key`).
  - Support env var override (`CLINTRACE_PSEUDO_KEY`) for reproducible automated testing.
  - Because HMAC is deterministic for a fixed key, rerunning the pipeline produces identical `patient_pseudo_id` values across all four tables while keeping reversal infeasible without the key.
- **No Mapping Table Stored Publicly:** Do not store original `Id` -> `patient_pseudo_id` inside the clean analytical DuckDB store or any exported artifact.

## 3. Output Safeguards

- API and dashboard expose **aggregate statistics only** — zero individual rows, zero `patient_pseudo_id` listings, zero raw `patients.csv` records.
- Rejection logs record table name, row index, and reason code — **never** patient names, addresses, SSNs, or original UUIDs.
- Structured automated leak-check tests scan DuckDB tables, JSON provenance reports, API JSON responses, error messages, and logs for original names, SSNs, addresses, and UUIDs from the source dataset.

## 4. Minimum Cohort Suppression

- Constant: `MIN_COHORT_SIZE = 10` (consistent across every API endpoint and dashboard table).
- Any cell / group / query whose distinct patient count satisfies `0 < count < 10` is **suppressed** (returns safe HTTP/JSON payload stating `suppressed: true`, `reason: "Cohort size below minimum threshold of 10"`, omitting exact count and summary stats derived from that cohort such as min/max/mean!).
- Note: `count == 0` is safe to report only when explicitly careful; verify whether `0` should be returned as suppressed or safe-zero (let's confirm policy — returning `suppressed: true` for `< 10` including small positive counts and considering `0` carefully).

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

## 6. Known Limitations
- Quasi-identifier combinations across external datasets can still pose re-identification risk if row-level access were ever granted (prevented here by aggregate-only API).
- If `secrets/pseudonym.key` is lost, rerunning the pipeline generates new pseudonymous IDs that cannot be linked to prior runs.

