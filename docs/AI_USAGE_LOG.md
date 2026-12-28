# CohortProof — AI Usage Log (Honest Record)

> **Brand Rename Note (2026-12-28):** Product renamed from **ClinTrace** to **CohortProof**. Historical entries below preserve the original name *ClinTrace* accurately. Internal technical identifiers (`clintrace/`, `python -m clintrace.cli`, DB filenames, and env vars) remain unchanged.

This document records actual AI assistance used during the hackathon, mistakes caught, corrections made, and manual verifications performed.

## Phase 0 — Reconnaissance (2026-12-28)

### What AI Was Used For
- Designing and executing read-only Python profiling scripts (`profile_csvs.py`, `deep_dive.py`) against the four clinical CSVs.
- Analyzing data schemas, multi-unit lab codes, duplicate patterns, timezone shift risk, identifier inventory, and small-cohort privacy risks.
- Drafting the initial `docs/` suite and progress checklist.

### Mistakes Caught / Assumptions Corrected
1. **Assumed possible `CATEGORY` column in `observations.csv`:** The initial profiling script checked `"CATEGORY" in idx` (a common Synthea variant). Inspection of the actual header confirmed `observations.csv` has 8 columns (`DATE,PATIENT,ENCOUNTER,CODE,DESCRIPTION,VALUE,UNITS,TYPE`) and **no** `CATEGORY` column.
2. **Blank string counted in `PASSPORT` distinct count:** The profiling script added empty string `""` to the distinct value set before checking uniqueness, making `PASSPORT` appear to have 3,436 distinct values across 3,435 non-blank rows. Caught during review (`3,539 - 104 = 3,435` unique non-blank + 1 blank).
3. **Avoided unsafe unit-conversion assumption on Globulin (`10834-0`):** Initially a generic assumption would convert `g/dL` to `g/L` by multiplying by 10. Deep-dive inspection of actual value ranges revealed `g/L` rows are 2.0–3.5 (median 2.7) — already in `g/dL` physiological magnitude — so a blind 10x conversion would corrupt the dataset.

### What Was Modified / Rejected
- Rejected writing any application code before completing Phase 0 data inspection and user review.
- Rejected computing/hardcoding the final research answer in Phase 0.

### Manually Verified (To Be Reviewed by Developer)
- Raw CSV headers and file sizes.
- Phase 0 profiling outputs and proposed normalization decisions in `docs/DATA_QUALITY_RULES.md`.

---

## Phase 1 — Project Structure & Ingestion (2026-12-28)

### What AI Was Used For
- Investigating differences in the 22 semantic observation duplicates and 93 semantic medication duplicates.
- Designing and implementing `clintrace/config.py`, `clintrace/ingestion.py`, `clintrace/cli.py`, and `tests/test_ingestion.py`.
- Updating docs with the four user-mandated design corrections.

### Mistakes Caught / Corrections Made
1. **Assumed `strict_mode=false` would reject extra-column CSV rows:** Direct testing with DuckDB 2.0.1 proved `strict_mode=false` *silently truncated* extra columns without emitting a reject entry. Fixed by switching to `strict_mode=true` and adding an explicit 10-column test case in `tests/test_ingestion.py`.
2. **Assumed DuckDB `store_rejects=true` logged 1 row per malformed CSV line:** First pytest run failed (`assert (10, 3, 7) == (5, 3, 2)`) because DuckDB logged 1 reject row per missing column (6 entries for 1 malformed line). Fixed by deduplicating rejects by `line` (`COUNT(DISTINCT line)` and `GROUP BY line`).
3. **Missing `pythonpath` in `pyproject.toml`:** Plain `pytest` failed collection with `ModuleNotFoundError: No module named 'clintrace'`. Fixed by adding `pythonpath = ["."]`.

### Manually Verified
- `pytest -v`: 5/5 passed.
- CLI run on `coherent-clinical-data-csv/`: `1,891,032` read = `1,889,783` accepted + `1,249` rejected, matching Phase 0 findings exactly.
- Inspected `outputs/ingestion_report.json` to confirm no raw PII, patient IDs, or usernames appear in report output.

---

## Phase 2 — Normalization Engine (2026-12-28)

### What AI Was Used For
- Inspecting all 164 unique medication `(CODE, DESCRIPTION)` pairs and all 176 observation `(CODE, DESCRIPTION, UNITS, TYPE)` pairs in `stg_*`.
- Designing and implementing `clintrace/normalization.py`, `normalize` CLI subcommand in `clintrace/cli.py`, and `tests/test_normalization.py`.
- Auditing all 161 normalized generic medication outputs for stray dosage tokens or split mappings.

### Mistakes Caught / Corrections Made
1. **`TRY_STRPTIME` accepted non-padded date `'2020-5-1'`:** Pre-implementation testing showed DuckDB parsed `'2020-5-1'` as `2020-05-01`. Added strict `ISO_DATE_OR_TS_REGEX` guard so only strict `YYYY-MM-DD` (with optional ISO timestamp) is accepted.
2. **Avoided guessing generic names for 16 brand-only packs/devices:** Left `Estrostep Fe`, `NuvaRing`, `Yaz`, `Mirena`, `Verzenio`, etc. unmapped (`AMBIGUOUS_BRAND_ONLY`, `generic_name = NULL`) rather than relying on memory without an authoritative RxNorm lookup table.

### Manually Verified
- `.venv/bin/pytest -v`: 9/9 passed (`9.12s`).
- CLI run on `outputs/clintrace_staging.duckdb`: `1,889,783` in = `1,889,783` out + `0` rejected in `2.64s`.
- Verified `0` negative medication durations, `28,065` metformin `860975` rows mapped cleanly, `0` Globulin/eGFR rows flagged for combined-unit aggregation, and `outputs/normalization_report.json` free of PII/IDs.

---

## Phase 3 — Privacy Engine (2026-12-28)

### What AI Was Used For
- Designing and implementing `clintrace/privacy.py`, adding the `privatize` CLI subcommand in `clintrace/cli.py`, and writing `tests/test_privacy.py` covering all 18 privacy test scenarios.
- Auditing `norm_observations.value_text` before choosing the minimized `clean_observations` schema.

### Mistakes Caught / Corrections Made
1. **Renamed columns reported inside `columns_removed`:** Initial `privacy_report.json` listed renamed source columns (`code`, `description`, `value_numeric`, `unit_normalized`) under `columns_removed` because it only checked `col not in retained`. Fixed by adding explicit `RENAMED_SOURCE_COLUMNS` tracking and re-running tests + `privatize`.
2. **Avoided carrying `value_text` into `clean_observations`:** Inspecting actual data caught `2,144` unique ECG procedure strings (`29303009`) and `1,539` cause-of-death labels (`69453-9`); dropped `value_text` and `value_raw` cleanly while preserving all `1,479,160` rows.

### Manually Verified
- `.venv/bin/pytest -v`: 15/15 passed (`9.39s`).
- `clintrace privatize` on `outputs/clintrace_staging.duckdb`: `1.19s`, `outputs/clintrace_clean.duckdb` = `17M` (down from `199M` staging / `325 MiB` raw CSV).
- `secrets/pseudonym.key` verified mode `-rw-------` (`0600`) and ignored by Git (`git check-ignore`).
- Inspected `outputs/privacy_report.json` to confirm zero PII, zero original IDs, zero key material, and `is_anonymized: false`.

---

## Phase 4 — Clinical Research Query Engine (2026-12-28)

### What AI Was Used For
- Designing and implementing `clintrace/research.py` (5-CTE parameterized DuckDB SQL + independent pure-Python verifier + `< 10` diagnostic suppression).
- Adding the `research` subcommand in `clintrace/cli.py`.
- Writing `tests/test_research.py` covering all 22 synthetic edge cases, staging-DB rejection, clean-DB immutability, and real clean-DB execution.

### Mistakes Caught / Corrections Made
- **Comment discrepancy avoided in test fixture:** Initial mental count comment in `test_research.py` said `6` qualifying synthetic patients before listing `7` (`PT_01`, `PT_02`, `PT_05`, `PT_06`, `PT_07`, `PT_13`, `PT_21`); corrected the comment immediately to `7` and asserted `== 7` and `10` total qualifying observations.
- **No SQL/Python disagreement:** Primary SQL (`66`) and independent pure-Python evaluator (`66`) agreed on the first run.

### Manually Verified
- `.venv/bin/pytest -v`: 18/18 passed (`11.24s`).
- `clintrace research` on `outputs/clintrace_clean.duckdb`: `66` qualifying patients, `agreed=True`, clean DB SHA-256 unchanged.
- Verified operator sensitivity (`>` vs `>=` gives `70`/`68`/`72`; dropping `DISTINCT` gives `658`).
- Inspected `outputs/research_report.json`: zero `PT_` pseudonymous IDs, zero PII, `< 10` same-day-only diagnostic suppressed, observational disclaimer included.

---

## Phase 5 — Privacy-Preserving Aggregate Query API (2026-12-28)

### What AI Was Used For
- Designing and implementing `clintrace/api.py` (FastAPI app factory with read-only per-request DuckDB access, universal `< 10` suppression, unit-safety grouping, and safe error handlers).
- Adding the `serve` subcommand to `clintrace/cli.py` and updating `requirements.txt` / `pyproject.toml`.
- Writing `tests/test_api.py` using FastAPI `TestClient`.

### Mistakes Caught / Corrections Made
- **Avoided exposing raw `min`/`max` on lab summaries:** Although the initial Phase 0 architecture draft mentioned `min`/`max`, Phase 5 intentionally omits raw `min`/`max` in favor of `p25`/`median`/`p75`/`mean` to prevent extreme-value disclosure on small cohorts (aligned with `PRIVACY_DESIGN.md`).
- **Minor dependency warning noted:** `fastapi 0.169.0` emits a `StarletteDeprecationWarning` recommending `httpx2` with `TestClient`; all 21 tests pass cleanly.

### Manually Verified
- `.venv/bin/pytest -v`: 21/21 passed (`11.56s`).
- Verified live JSON payloads for `/health`, `/aggregate/diagnoses?code=44054006`, `/aggregate/medications?code=1373463` (HTTP `403`), `/aggregate/labs?code=4548-4`, and `/aggregate/labs?code=10834-0` (separate `g/L` and `g/dL` with safety warning).

### Phase 5 Privacy Audit Corrections (2026-12-28)
1. **Caught suppressed-group metadata leakage:** Returning in-place `{"suppressed": true}` rows and `suppressed_groups` counts still exposed the existence, codes, names, units, and count of rare groups. Fixed with SQL `HAVING COUNT(DISTINCT patient_pseudo_id) >= ?` and removed all suppression-hint fields from breakdown payloads.
2. **Caught mutable `min_cohort_size >= 1`:** Fixed `create_app()` to enforce `min_cohort_size >= MIN_COHORT_SIZE` (10).
3. **Caught `{"suppressed": true}` hint on small research intermediates:** Added `_sanitize_research_report()` in `clintrace/api.py` (without modifying `clintrace/research.py`) to omit counts `< min_cohort_size` and parent funnel counts yielding small `[1..9]` residuals.
4. **Test-assertion precision caught during re-run:** First test run caught `"g/dL"` appearing both in static warning text and as a substring of `"mg/dL"` (`LabTen`). Made static warnings unit-agnostic and updated the test to assert exact JSON token `'"g/dL"'` and explicit `(code, normalized_unit)` absence.
- Verified `.venv/bin/pytest -v`: **22 passed, 1 warning in 13.55s**.

### Phase 5 Final Research Endpoint Privacy Correction (2026-12-28)
- Simplified `/research/metformin-hba1c` so it suppresses **all** final counts `< min_cohort_size` (including `0`) and exposes only the 8 approved public fields (no intermediate diagnostic counts, no `primary_sql_count`, no `independent_verification_count`), leaving Phase 4 code and internal report untouched.
- Added honest limitation note that single-query `< 10` suppression does not fully prevent overlapping-query / differencing attacks.

---

## Phase 6 — Adversarial Bad-Input Testing (2026-12-28)

### What AI Was Used For
- Designing and implementing `tests/test_adversarial.py` (43 test cases across malformed CSVs, invalid clinical data, duplicate/referential integrity, PII/secret leakage, API attacks, and failure/recovery).
- Diagnosing failures and applying the minimal 2-line UTF-8 error-handling fix in `clintrace/ingestion.py`.

### Mistakes Caught / Corrections Made
1. **Production defect caught — raw `UnicodeDecodeError` in CSV header validation:** `clintrace/ingestion.py` did not catch `UnicodeDecodeError` inside `_read_and_validate_header()`. Added minimal `except UnicodeDecodeError` raising `SchemaValidationError`.
2. **Test assertion false positive in `test_d01`:** Asserting bare `"PT_"` against `privacy_report.json` matched the documented format literal `"PT_<32hex>"`. Refined to check `"PT_" not in api_blobs` and `re.search(r"PT_[0-9a-f]{32}", combined) is None`.

### Manually Verified
- `.venv/bin/pytest -v`: **65 passed, 1 warning in 17.86s**.
- Deep mid-file invalid UTF-8 check: `501` read = `1` accepted + `500` rejected (`1` `MALFORMED_ROW`), `conservation_check_passed = True`.
- `git diff --check`: exit code `0`.

### Phase 6 Hardening Follow-Up (2026-12-28)
1. **Caught 8 KB text-buffer inconsistency in `_read_and_validate_header()`:** Invalid UTF-8 on row 3 failed whole-file ingestion while invalid UTF-8 past 8 KB failed per-row via DuckDB. Fixed by reading ONLY the header line(s) in binary mode and decoding just the header as `utf-8-sig`.
2. **Replaced ad-hoc mid-file UTF-8 check with deterministic test `test_a08b`:** Asserts exact `rows_read=4`, `rows_accepted=3`, `rows_rejected=1`, `malformed_rows=1`, explicit `MALFORMED_ROW` record, and valid rows preserved.
3. **Strengthened `test_d01`:** Added explicit forbidden-column assertions on all 4 clean tables and scanned every distinct value in every `VARCHAR` column of all 4 clean tables for every synthetic sensitive token and secret key.
- Verified `.venv/bin/pytest -v`: **66 passed, 1 warning in 17.80s**; `git diff --check` exit code `0`.

---

## Phase 7 — Date-Shift Invariance Bonus (2026-12-28)

### What AI Was Used For
- Designing and implementing `clintrace/date_shift.py` (reusing `ISO_DATE_OR_TS_REGEX` and `TABLE_SCHEMAS`) and `tests/test_date_shift.py` (17 synthetic end-to-end tests).

### Edge Cases / Limitations Identified Honestly
- **Leap-day 18th-birthday mathematical caveat:** While calendar-day shifting strictly preserves `<`, `==`, and `>` across all dates for any valid offset, shifting a patient born on `Feb 29` (`2000-02-29`, event `2018-02-28`, age `17`) by `+1` day produces `2000-03-01` / `2018-03-01` (age `18`). Shifting by a 4-year leap cycle (`+1461` days) preserves exact alignment (age `17`). Both cases are explicitly tested and documented rather than hidden.
- Real clinical CSVs were NOT read or copied in Phase 7 tests; validation used synthetic `tmp_path` fixtures only (per Phase 7 instructions).

### Manually Verified
- `.venv/bin/pytest -v`: **118 passed, 1 warning in 21.40s**.
- `git diff --check`: exit code `0`.
- Real CSV timestamps and byte sizes unchanged (`coherent-clinical-data-csv/`).

### Phase 7 Audit Corrections (2026-12-28)
- Investigated elapsed-day age thresholds (`6574`/`6575`) vs calendar-birthday `compute_age_years()`. Proved neither matches exact calendar-birthday age 18 for all Gregorian birthdates (e.g., 4-leap-day span = `6,574`, 5-leap-day span = `6,575`, century-skip 1900 = `6,573`). Kept calendar-birthday age unchanged and explicitly declined to claim universal invariance under arbitrary calendar-day shifts.
- Hardened `clintrace/date_shift.py` with unknown/missing `patient_offsets` validation, non-empty `output_dir` overwrite protection, and atomic temp-dir staging with cleanup on error.
- Verified `.venv/bin/pytest -v`: **120 passed, 1 warning in 20.07s**; `git diff --check` exit code `0`.

### Phase 7 Final Safety Corrections (2026-12-28)
- Replaced per-file move into an existing empty `output_dir` with rejecting any existing `output_dir` and promoting `.clintrace_shift_tmp_*` via a single `tmp_dir.rename(output_dir)`.
- Added strict row-shape (`len(row) == len(header)`), duplicate-header, `TABLE_SCHEMAS` required-column, non-empty patient ID, and child-table patient FK checks across all 3 offset modes.
- Verified `.venv/bin/pytest -v`: **125 passed, 1 warning in 19.89s**; `git diff --check` exit code `0`.

---

## Phase 8 — Data Provenance & Quality Ledger (2026-12-28)

### What AI Was Used For
- Inspecting actual stage JSON report schemas and implementing `clintrace/provenance.py`, the `provenance` CLI subcommand in `clintrace/cli.py`, and `tests/test_provenance.py`.

### Design Choices & Honest Boundaries
- Marked metrics not computed by existing stage reports explicitly as unavailable (`free_text_values_removed_row_count: null`, `unavailable_metrics` list) rather than fabricating numbers.
- Used `"prefixed 128-bit truncated HMAC hex token"` instead of emitting a `PT_` literal in the ledger so naive pseudonym-token scans remain cleanly zero-match.
- Explicitly documented that SHA-256 fingerprints verify byte identity/integrity only — never medical correctness.

### Manually Verified
- `.venv/bin/pytest -v`: **131 passed, 1 warning in 21.11s**.
- Built and audited `outputs/provenance_ledger.json` (`7,622` bytes): zero secret key, zero `PT_`, zero `intermediate_diagnostics`, zero duplicate research counts, `classification: "pseudonymized"`, `is_anonymized: false`, exact reconciliation across all 4 tables (`1,891,032 -> 1,889,783 -> 66`).
- `git diff --check`: exit code `0`.

### Phase 8 Audit History (Superseded by v1.2.0 Below)
- Initial implementation (`v1.0.0`): 6 provenance tests, `131 passed, 1 warning in 21.11s`.
- First audit corrections (`v1.0.0`): fixed optional missing-source/output `SUCCESS`, removed `extra_non_secret_config`, added strict table-set & cross-stage checks; 12 provenance tests, `137 passed, 1 warning in 23.09s`.
- Second audit hardening (`v1.1.0`): introduced `PARTIAL` status (CLI exit `2`), replaced blacklist reliance with strict nested key allowlists, restricted copied codes/strings, hardened privacy-report typing; 24 provenance tests, `149 passed, 1 warning in 25.00s`.

### Phase 8 Independent Audit Hardening (2026-12-28, Schema v1.2.0 — Superseded by v1.3.0 Below)
- **Six remaining gaps caught & fixed:**
  1. `non_secret_config` values were only type-checked as scalars -> now validated against exact expected constants/ranges with `config_fingerprint_sha256` recomputed inside `validate_ledger()`.
  2. Manually constructed ledgers could bypass arithmetic or cross-stage checks -> `validate_ledger()` now independently verifies per-file SHA-256 recomputation, ingestion/normalization arithmetic, aggregate totals, conservation flags, and cross-stage `norm.rows_in == ing.rows_accepted`.
  3. Privacy/research `SUCCESS` invariants and cohort-size agreement across `run_metadata`, `privacy`, and `research_verification` are now strictly enforced in `validate_ledger()` (plus `table_reconciliation` uniqueness on `norm_*` tables).
  4. Normalization `rules_audit` silently overwrote duplicate IDs and accepted unknown IDs -> now restricted to the exact 19 IDs verified in `clintrace/normalization.py` (including conditional `MED_INVALID_STOP_NULLED`), rejects duplicates, and requires strict non-negative int `affected_rows`.
  5. User-controlled clean DB filename was copied into `output_artifact_fingerprints_sha256` -> replaced with fixed safe logical label `"clean_database"` and bumped schema version to **`1.2.0`**.
  6. `generated_at_utc` accepted non-UTC timezone offsets -> now requires `dt.utcoffset() == timedelta(0)`.
- **Test-assertion catch during run:** First full run (`170 passed, 1 failed`) showed the new per-file dataset-hash recomputation caught a missing `source_dataset_fingerprint_sha256` before the later `requires both` check. Updated test to assert both cases explicitly (missing aggregate digest with per-file hashes present, AND missing both).
- Verified regenerated `outputs/provenance_ledger.json` (`7,614` bytes, schema `1.2.0`, `overall_status: SUCCESS`, `1,891,032` source rows, `1,249` rejected, artifact key `clean_database`, research result `66`, `AUDIT: CLEAN`).
- Verified `.venv/bin/pytest -v`: **`171 passed, 1 existing StarletteDeprecationWarning in 31.88s`** (earlier agent run: `31.52s`; verified `--collect-only`: `46/46` in `tests/test_provenance.py`, `171/171` total); `git diff --check` exit code `0`.

### Phase 8 Privacy Table Reconciliation Fix (2026-12-28, Schema v1.3.0 — Current)
- **Single remaining audit gap resolved:** `_summarize_privacy()` validated `table_reconciliation` internally but dropped it from the ledger, preventing `_validate_privacy_section()` from independently verifying all 4 tables. Added minimal `privacy.table_reconciliation` (`{norm_table, norm_rows, clean_rows, matched}` only; zero column names/IDs/raw content), updated `ALLOWED_PRIVACY_FULL_KEYS`, added full independent validation in `_validate_privacy_section()`, and bumped schema version to **`1.3.0`**.
- **Edge case caught by regression suite during run:** First v1.3.0 run (`171 passed, 1 failed`) showed `test_strict_table_set_and_cross_stage_reconciliation` failed because `_validate_privacy_section()` checked `norm_rows == normalization.rows_out` even when `normalization` was `FAILED`. Scoped the cross-stage checks inside `_validate_privacy_section()` to `norm_status == "SUCCESS"` / `ing_status == "SUCCESS"` so failed-stage ledgers validate cleanly while every `SUCCESS` ledger enforces exact 3-stage reconciliation.
- Verified regenerated `outputs/provenance_ledger.json` (`8,211` bytes, schema `1.3.0`, `overall_status: SUCCESS`, `1,891,032` source rows, `1,249` rejected, `4` matched reconciliation records, artifact key `clean_database`, research result `66`, `AUDIT: CLEAN`).
- Verified `.venv/bin/pytest -v`: **`172 passed, 1 warning in 31.49s`** (`47/47` provenance); `git diff --check` exit code `0`.

---

## Phase 9 — User-Facing Experience (2026-12-28)

### What AI Was Used For
- Designing and implementing the **Clinical Research Command Center** (`dashboard/app.py`, `data_loader.py`, `theme.py`, `charts.py`, `.streamlit/config.toml`) and `tests/test_dashboard.py`.
- Verifying live in-process integration against the existing FastAPI service and validated schema `v1.3.0` provenance ledger.

### Honest Issues & Limitations Recorded
1. **Browser visual QA blocked:** Attempted Chrome inspection of `http://127.0.0.1:8501` via the `browser` subagent, which failed because Chrome remote debugging (`DevToolsActivePort`) was not enabled on this host. Verified page rendering programmatically via Streamlit `AppTest` and live API behavior via in-process `TestClient` transport; actual pixel-level visual inspection in Chrome remains a manual review step.
2. **Sandbox loopback proxy behavior:** Inside the sandbox environment, calling `http://127.0.0.1:8000` with `httpx.Client` hit sandbox TCP/proxy restrictions (`400` / `Operation not permitted`). Confirmed live integration cleanly via `TestClient` ASGI transport against the real `clintrace_clean.duckdb`; local unsandboxed users launch both servers normally as documented in `README.md`.
3. **Minor bug caught:** `AppTest.from_file("dashboard/app.py")` resolved relative to `tests/`; fixed using `Path(__file__).resolve().parent.parent / "dashboard" / "app.py"`, and added a repo-root `sys.path` guard to `dashboard/app.py`.

### Manually Verified
- `.venv/bin/pytest -v`: **`180 passed, 1 warning in 33.82s`** (8/8 dashboard tests; zero Phase 1–8 regressions).
- Live in-process integration smoke test passed (`ledger=OK SUCCESS`, `research=66`, `diag 44054006=382`, `med 1373463=SUPPRESSED 403`, Globulin/eGFR separated with warnings).

### Phase 9 API Connectivity Fix & Visual Refinement (2026-12-28)
- Diagnosed and proved the exact cause of dashboard `HTTP 400`: `HTTP_PROXY`/`HTTPS_PROXY` (`http://127.0.0.1:49286`) intercepted loopback requests without `NO_PROXY`, returning `Direct IP access is not allowed`. Applied scoped `trust_env=not is_loopback_url(base_url)` bypass while preserving remote proxies and genuine HTTP `400` errors.
- Caught and replaced 5 deprecated `use_container_width=True` calls in `dashboard/app.py` with `width="stretch"` during the real-data 6-page `AppTest` run.
- Added Verification Chain motif, Proof Certificate research card, KPI index labels, and 10 new regression tests (`18/18` dashboard tests; `190 passed, 1 warning in 34.74s`).

### Phase 9 Final Polish (2026-12-28)
- Added individual SHA-256 Copy controls (`fingerprint_copy_component_html`), Data Quality chart margin/log-scale/toolbar polish (`PLOTLY_CHART_CONFIG`), and Connection Settings local-path privacy (`friendly_ledger_label`).
- Caught Streamlit deprecation warning on `st.components.v1.html` during real-data 6-page check and swapped cleanly to `st.iframe` (zero warnings).
- Verified `22/22` dashboard tests and **`194 passed, 1 warning in 31.98s`**; `git diff --check` exit code `0`.

