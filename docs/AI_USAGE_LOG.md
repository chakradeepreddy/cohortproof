# ClinTrace — AI Usage Log (Honest Record)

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

