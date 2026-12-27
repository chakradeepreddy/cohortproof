# ClinTrace — Test Report

> Status: Phase 0 complete. Automated test suite will be created and executed starting in Phase 1. No application test results are claimed yet.

## Planned Test Categories

| Category | Status | Scope |
| --- | --- | --- |
| Phase 0 Profiling Scripts | Executed (read-only) | Full scan of 4 raw CSVs (1,891,032 rows); exit code 0 in ~20s. |
| Ingestion Unit & Integration Tests | **PASS (5/5 in 5.32s)** | Missing dir, missing file, missing column, malformed rows (missing & extra cols), dup/blank patient IDs, orphan FKs, exact dup removal, semantic dup & `STOP < START` preservation, literal `"null"` preservation, PII-free rejection logs, full 1.89M-row real dataset run. |
| Normalization Tests | Not started (Phase 2) | Calendar-date slicing (no TZ shift), generic drug parsing, lab unit handling, `"null"`/blank handling. |
| Privacy & Leak Tests | Not started (Phase 3) | Stable HMAC determinism, different keys differ, zero original IDs/names/SSNs/addresses in DB/JSON/logs. |
| Research Query Edge-Case Tests | Not started (Phase 4) | Same-day HbA1c, strict `> 5.7`, earliest metformin `START`, multiple HbA1c dedup, age `17` vs `18`, T2D after metformin, missing dates. |
| Query API & Suppression Tests | Not started (Phase 5) | Aggregate diagnosis/drug/lab endpoints, `< 10` suppression, safe error payloads. |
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

