"""Checkpoint 10.2a: Synthetic sample dataset generator and isolated pipeline runner.

Executes all five real CohortProof pipeline stages:
    run_ingestion -> run_normalization -> run_privacy_engine -> run_research_query -> build_provenance_ledger

Safety & isolation guarantees:
- Uses a fixed, 100% synthetic 4-CSV cohort generated in memory inside a fresh
  per-run `TemporaryDirectory` (zero real patient data, zero arbitrary uploads).
- Runs inside a dedicated `spawn` child process so a deadline expiration genuinely
  terminates (`terminate()` / `kill()`) and reaps (`join()`) the executing process —
  never merely returning a timeout while a thread keeps running.
- Cleans up the temporary directory strictly AFTER the child process has exited.
- Holds the single-flight concurrency lock until the child process is confirmed
  stopped and cleaned up (returns `SamplePipelineBusyError` immediately if busy).
- Generates a fresh 256-bit ephemeral HMAC key in memory inside the child process
  and passes `secret_key=...` directly to `run_privacy_engine()`, bypassing both
  `CLINTRACE_PSEUDO_KEY` and `secrets/pseudonym.key`.
- Asserts no sample path resolves inside `PROJECT_ROOT/outputs` or `PROJECT_ROOT/secrets`.
- Returns ONLY an explicit safe aggregate allowlist (zero sample rows, zero `PT_`
  pseudonyms, zero key bytes, zero temp directory paths).
"""

from __future__ import annotations

import csv
import json
import multiprocessing
import secrets
import shutil
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

from clintrace.config import MIN_COHORT_SIZE, PROJECT_ROOT, TABLE_SCHEMA_MAP
from clintrace.ingestion import run_ingestion
from clintrace.normalization import run_normalization
from clintrace.privacy import run_privacy_engine
from clintrace.provenance import build_provenance_ledger, validate_ledger
from clintrace.research import run_research_query

DEFAULT_SAMPLE_TIMEOUT_SECONDS = 20.0
_REAP_GRACE_SECONDS = 3.0
_KILL_REAP_TIMEOUT_SECONDS = 5.0

_SAMPLE_LOCK = threading.Lock()
_RESTRICTED_ROOTS: tuple[Path, ...] = (
    (PROJECT_ROOT / "outputs").resolve(),
    (PROJECT_ROOT / "secrets").resolve(),
)


class SamplePipelineBusyError(RuntimeError):
    """Raised when a sample pipeline run is already executing."""


class SamplePipelineTimeoutError(TimeoutError):
    """Raised when the sample child process exceeds its deadline and is terminated."""


class SamplePipelineExecutionError(RuntimeError):
    """Raised when the isolated sample child process exits unsuccessfully."""


class SamplePipelineTerminationError(RuntimeError):
    """Raised when a timed-out or failing child process cannot be confirmed stopped and reaped."""


def _assert_isolated_path(path: Path) -> None:
    """Fail fast if a candidate sample path overlaps restricted project directories."""
    resolved = path.resolve()
    for root in _RESTRICTED_ROOTS:
        if resolved == root or resolved.is_relative_to(root):
            raise RuntimeError("Sample pipeline path must never overlap reference outputs or secrets.")


def _write_csv(path: Path, header: tuple[str, ...], rows: list[list[str]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(header)
        writer.writerows(rows)


def _patient_row(idx: int, birth_date: str) -> list[str]:
    return [
        f"SAMPLE_PT_{idx:03d}",
        birth_date,
        "",
        f"900-00-{idx:04d}",
        f"SDRV_{idx:03d}",
        f"SPSP_{idx:03d}",
        "Mx.",
        f"DemoFirst{idx}",
        f"DemoLast{idx}",
        "",
        "",
        "S",
        "white",
        "nonhispanic",
        "F" if idx % 2 == 0 else "M",
        "Sample City MA US",
        f"{idx} Demo Lane",
        "Sample City",
        "Massachusetts",
        "Demo County",
        "02101",
        "42.36",
        "-71.05",
        "100.0",
        "50.0",
    ]


def write_synthetic_sample_dataset(input_dir: Path) -> Path:
    """Generate a deterministic, 100% synthetic 4-CSV demo cohort inside `input_dir`.

    Expected cohort semantics (exercising all 5 real pipeline stages):
    - 12 qualifying adult T2D + metformin + HbA1c > 5.7% strictly after first metformin:
        * SAMPLE_PT_001..012 (incl. T2D after metformin on 002, multi-metformin earliest
          date on 003, multi-HbA1c dedup on 004, exact 18th birthday on 005)
    - Non-qualifying clinical edge cases:
        * SAMPLE_PT_013: age 17 on first metformin date
        * SAMPLE_PT_014: HbA1c > 5.7% on the SAME calendar day as first metformin
        * SAMPLE_PT_015: HbA1c exactly 5.7% after first metformin
        * SAMPLE_PT_016: no T2D diagnosis
    - Data-quality transformations & rejections:
        * SAMPLE_PT_017: STOP < START medication row (preserved, STOP nulled)
        * SAMPLE_PT_018: Globulin 10834-0 labeled g/L (flagged AMBIGUOUS_UNIT_LABEL) +
                         literal "null" unit observation (coerced to SQL NULL)
        * 1 exact duplicate observation row (rejected in ingestion)
        * 1 orphan observation referencing SAMPLE_ORPHAN_999 (rejected in ingestion)
        * 1 HbA1c row with wrong unit mmol/mol (rejected in normalization)
        * 1 observation with impossible calendar date 2021-02-29 (rejected in normalization)
    """
    input_dir = Path(input_dir)
    patients: list[list[str]] = []
    conditions: list[list[str]] = []
    medications: list[list[str]] = []
    observations: list[list[str]] = []

    # 12 qualifying adults (SAMPLE_PT_001..012)
    for i in range(1, 13):
        bdate = "2002-02-01" if i == 5 else f"{1970 + i}-05-10"
        patients.append(_patient_row(i, bdate))

        # SAMPLE_PT_002: T2D diagnosis strictly AFTER first metformin (still qualifies)
        cond_date = "2020-04-01" if i == 2 else "2019-06-15"
        conditions.append([cond_date, "", f"SAMPLE_PT_{i:03d}", f"SENC_C_{i:03d}", "44054006", "Diabetes"])

        if i == 3:
            # Multiple metformin rows -> earliest START (2020-02-01) governs
            medications.append([
                "2020-06-01T09:00:00Z", "", f"SAMPLE_PT_{i:03d}", f"SPAY_{i:03d}", f"SENC_M_{i:03d}B",
                "860975", "24 HR Metformin hydrochloride 500 MG Extended Release Oral Tablet",
                "10.0", "0.0", "1", "10.0", "44054006", "Diabetes",
            ])
        medications.append([
            "2020-02-01T18:30:00Z" if i == 1 else "2020-02-01T10:00:00Z",
            "",
            f"SAMPLE_PT_{i:03d}",
            f"SPAY_{i:03d}",
            f"SENC_M_{i:03d}",
            "860975",
            "24 HR Metformin hydrochloride 500 MG Extended Release Oral Tablet",
            "10.0",
            "0.0",
            "1",
            "10.0",
            "44054006",
            "Diabetes",
        ])

        hba1c_val = "5.71" if i == 6 else "6.9"
        observations.append([
            "2020-03-01T10:00:00Z", f"SAMPLE_PT_{i:03d}", f"SENC_O_{i:03d}",
            "4548-4", "Hemoglobin A1c/Hemoglobin.total in Blood", hba1c_val, "%", "numeric",
        ])
        if i == 4:
            # Second qualifying HbA1c for same patient (must still count once)
            observations.append([
                "2020-05-15T10:00:00Z", f"SAMPLE_PT_{i:03d}", f"SENC_O_{i:03d}B",
                "4548-4", "Hemoglobin A1c/Hemoglobin.total in Blood", "7.4", "%", "numeric",
            ])

    # SAMPLE_PT_013: age 17 on first metformin date (excluded)
    patients.append(_patient_row(13, "2002-02-02"))
    conditions.append(["2019-06-15", "", "SAMPLE_PT_013", "SENC_C_013", "44054006", "Diabetes"])
    medications.append([
        "2020-02-01T10:00:00Z", "", "SAMPLE_PT_013", "SPAY_013", "SENC_M_013",
        "860975", "24 HR Metformin hydrochloride 500 MG Extended Release Oral Tablet",
        "10.0", "0.0", "1", "10.0", "44054006", "Diabetes",
    ])
    observations.append([
        "2020-03-01T10:00:00Z", "SAMPLE_PT_013", "SENC_O_013",
        "4548-4", "Hemoglobin A1c/Hemoglobin.total in Blood", "7.1", "%", "numeric",
    ])

    # SAMPLE_PT_014: same-calendar-day HbA1c only (excluded by strict obs_date > fm_date)
    patients.append(_patient_row(14, "1985-04-12"))
    conditions.append(["2019-06-15", "", "SAMPLE_PT_014", "SENC_C_014", "44054006", "Diabetes"])
    medications.append([
        "2020-02-01T08:00:00Z", "", "SAMPLE_PT_014", "SPAY_014", "SENC_M_014",
        "860975", "24 HR Metformin hydrochloride 500 MG Extended Release Oral Tablet",
        "10.0", "0.0", "1", "10.0", "44054006", "Diabetes",
    ])
    observations.append([
        "2020-02-01T22:00:00Z", "SAMPLE_PT_014", "SENC_O_014",
        "4548-4", "Hemoglobin A1c/Hemoglobin.total in Blood", "7.2", "%", "numeric",
    ])

    # SAMPLE_PT_015: HbA1c exactly 5.7% (excluded by strict > 5.7)
    patients.append(_patient_row(15, "1982-09-20"))
    conditions.append(["2019-06-15", "", "SAMPLE_PT_015", "SENC_C_015", "44054006", "Diabetes"])
    medications.append([
        "2020-02-01T10:00:00Z", "", "SAMPLE_PT_015", "SPAY_015", "SENC_M_015",
        "860975", "24 HR Metformin hydrochloride 500 MG Extended Release Oral Tablet",
        "10.0", "0.0", "1", "10.0", "44054006", "Diabetes",
    ])
    observations.append([
        "2020-03-01T10:00:00Z", "SAMPLE_PT_015", "SENC_O_015",
        "4548-4", "Hemoglobin A1c/Hemoglobin.total in Blood", "5.7", "%", "numeric",
    ])

    # SAMPLE_PT_016: no T2D diagnosis (excluded)
    patients.append(_patient_row(16, "1979-11-05"))
    medications.append([
        "2020-02-01T10:00:00Z", "", "SAMPLE_PT_016", "SPAY_016", "SENC_M_016",
        "860975", "24 HR Metformin hydrochloride 500 MG Extended Release Oral Tablet",
        "10.0", "0.0", "1", "10.0", "", "",
    ])
    observations.append([
        "2020-03-01T10:00:00Z", "SAMPLE_PT_016", "SENC_O_016",
        "4548-4", "Hemoglobin A1c/Hemoglobin.total in Blood", "8.0", "%", "numeric",
    ])

    # SAMPLE_PT_017: STOP < START medication (preserved with STOP nulled)
    patients.append(_patient_row(17, "1975-03-14"))
    medications.append([
        "2020-05-10T10:00:00Z", "2020-05-08T10:00:00Z", "SAMPLE_PT_017", "SPAY_017", "SENC_M_017",
        "310798", "Hydrochlorothiazide 25 MG Oral Tablet",
        "5.0", "0.0", "1", "5.0", "", "",
    ])

    # SAMPLE_PT_018: Globulin ambiguous g/L + literal "null" unit observation
    patients.append(_patient_row(18, "1972-07-07"))
    observations.append([
        "2020-03-01T10:00:00Z", "SAMPLE_PT_018", "SENC_O_018G",
        "10834-0", "Globulin [Mass/volume] in Serum by calculation", "2.7", "g/L", "numeric",
    ])
    observations.append([
        "2020-03-02T10:00:00Z", "SAMPLE_PT_018", "SENC_O_018N",
        "69453-9", "Cause of Death [US Standard Certificate of Death]", "Demo Entry", "null", "text",
    ])

    # Intentional data-quality rejections:
    # 1) Exact duplicate observation
    observations.append(list(observations[0]))
    # 2) Orphan observation (unknown patient)
    observations.append([
        "2020-03-05T10:00:00Z", "SAMPLE_ORPHAN_999", "SENC_O_ORPHAN",
        "4548-4", "Hemoglobin A1c/Hemoglobin.total in Blood", "6.5", "%", "numeric",
    ])
    # 3) Wrong HbA1c unit (mmol/mol)
    observations.append([
        "2020-03-06T10:00:00Z", "SAMPLE_PT_018", "SENC_O_BADUNIT",
        "4548-4", "Hemoglobin A1c/Hemoglobin.total in Blood", "48", "mmol/mol", "numeric",
    ])
    # 4) Impossible calendar date
    observations.append([
        "2021-02-29T10:00:00Z", "SAMPLE_PT_018", "SENC_O_BADDATE",
        "4548-4", "Hemoglobin A1c/Hemoglobin.total in Blood", "6.2", "%", "numeric",
    ])

    _write_csv(input_dir / "patients.csv", TABLE_SCHEMA_MAP["patients"].required_columns, patients)
    _write_csv(input_dir / "conditions.csv", TABLE_SCHEMA_MAP["conditions"].required_columns, conditions)
    _write_csv(input_dir / "medications.csv", TABLE_SCHEMA_MAP["medications"].required_columns, medications)
    _write_csv(input_dir / "observations.csv", TABLE_SCHEMA_MAP["observations"].required_columns, observations)
    return input_dir


def _serialize_sample_result(
    *,
    ledger: dict[str, Any],
    duration_seconds: float,
    key_source: str,
) -> dict[str, Any]:
    """Build a strict safe aggregate summary with zero raw rows, pseudonyms, keys, or paths."""
    validate_ledger(ledger)
    ing = ledger["source_ingestion"]
    norm = ledger["normalization"]
    priv = ledger["privacy"]
    rv = ledger["research_verification"]
    metrics = norm.get("metrics") or {}

    return {
        "run_mode": "SYNTHETIC_SAMPLE",
        "is_reference_dataset": False,
        "status": ledger["pipeline_integrity"]["overall_status"],
        "duration_seconds": round(duration_seconds, 3),
        "privacy_key_source": key_source,
        "research_result": {
            "qualifying_patient_count": rv["qualifying_patient_count"],
            "min_cohort_size": rv["min_cohort_size"],
            "suppressed": rv["suppressed"],
            "methods_agreed": rv["methods_agreed"],
            "sql_validation_status": rv["sql_validation_status"],
            "independent_python_verification_status": rv["independent_python_verification_status"],
        },
        "ingestion_summary": {
            "total_rows_read": ing["total_rows_read"],
            "total_rows_accepted": ing["total_rows_accepted"],
            "total_rows_rejected": ing["total_rows_rejected"],
            "conservation_checks_passed": ing["conservation_checks_passed"],
        },
        "normalization_summary": {
            "total_rows_in": norm["total_rows_in"],
            "total_rows_out": norm["total_rows_out"],
            "total_rows_rejected": norm["total_rows_rejected"],
            "conservation_checks_passed": norm["conservation_checks_passed"],
            "invalid_medication_stop_nulled_rows": metrics.get("invalid_medication_stop_nulled_rows"),
            "globulin_ambiguous_unit_flagged_rows": metrics.get("globulin_ambiguous_unit_flagged_rows"),
            "literal_null_unit_coerced_rows": metrics.get("literal_null_unit_coerced_rows"),
        },
        "privacy_summary": {
            "classification": priv["classification"],
            "is_anonymized": priv["is_anonymized"],
            "pseudonym_algorithm": priv["pseudonym_algorithm"],
            "patients_pseudonymized": priv["patients_pseudonymized"],
            "duplicate_pseudonyms_found": priv["duplicate_pseudonyms_found"],
            "table_reconciliation": list(priv["table_reconciliation"]),
        },
        "provenance_ledger": ledger,
    }


def _sample_child_worker(run_dir_str: str, result_file_str: str) -> None:
    """Execute all 5 real pipeline stages strictly inside `run_dir` in an isolated child process."""
    t0 = time.perf_counter()
    run_dir = Path(run_dir_str)
    result_file = Path(result_file_str)
    input_dir = run_dir / "input"
    outputs_dir = run_dir / "outputs"
    outputs_dir.mkdir(parents=True, exist_ok=True)

    staging_db = outputs_dir / "sample_staging.duckdb"
    clean_db = outputs_dir / "sample_clean.duckdb"
    ing_report = outputs_dir / "ingestion_report.json"
    norm_report = outputs_dir / "normalization_report.json"
    priv_report = outputs_dir / "privacy_report.json"
    res_report = outputs_dir / "research_report.json"
    ledger_path = outputs_dir / "provenance_ledger.json"

    try:
        for candidate in (
            input_dir,
            outputs_dir,
            staging_db,
            clean_db,
            ing_report,
            norm_report,
            priv_report,
            res_report,
            ledger_path,
        ):
            _assert_isolated_path(candidate)

        write_synthetic_sample_dataset(input_dir)
        run_ingestion(input_dir=input_dir, db_path=staging_db, report_path=ing_report)
        run_normalization(db_path=staging_db, report_path=norm_report)

        # Fresh 256-bit ephemeral key strictly in memory — bypasses CLINTRACE_PSEUDO_KEY & disk.
        ephemeral_key = secrets.token_bytes(32)
        priv = run_privacy_engine(
            staging_db_path=staging_db,
            clean_db_path=clean_db,
            report_path=priv_report,
            secret_key=ephemeral_key,
        )
        run_research_query(db_path=clean_db, report_path=res_report)
        ledger = build_provenance_ledger(
            outputs_dir=outputs_dir,
            input_dir=input_dir,
            clean_db_path=clean_db,
            min_cohort_size=MIN_COHORT_SIZE,
            ledger_path=ledger_path,
        )

        payload = _serialize_sample_result(
            ledger=ledger,
            duration_seconds=time.perf_counter() - t0,
            key_source=priv.key_source,
        )
        result_file.write_text(json.dumps(payload), encoding="utf-8")
    except Exception:
        result_file.write_text(
            json.dumps({"_error": "SAMPLE_PIPELINE_FAILED"}),
            encoding="utf-8",
        )
        raise SystemExit(1)


def _terminate_and_reap(proc: multiprocessing.process.BaseProcess) -> None:
    """Terminate (escalating to SIGKILL) and conclusively reap a child process.

    Uses a bounded blocking reap after SIGKILL (`_KILL_REAP_TIMEOUT_SECONDS`) so a
    request thread cannot hang indefinitely if a process is ever stuck in
    uninterruptible kernel sleep (`D` state). If the child is still alive or has no
    reaped exit code afterward, fails closed by raising
    `SamplePipelineTerminationError` so callers do NOT delete the active working
    directory or release `_SAMPLE_LOCK`.
    """
    if proc.is_alive():
        try:
            proc.terminate()
        except ProcessLookupError:
            pass
        proc.join(timeout=_REAP_GRACE_SECONDS)
        if proc.is_alive():
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            proc.join(timeout=_KILL_REAP_TIMEOUT_SECONDS)
    else:
        # Process already exited; join to conclusively reap the zombie.
        proc.join(timeout=_KILL_REAP_TIMEOUT_SECONDS)

    if proc.is_alive() or proc.exitcode is None:
        raise SamplePipelineTerminationError(
            "Sample pipeline child process could not be confirmed terminated and reaped."
        )


def run_sample_pipeline(
    *,
    timeout_seconds: float = DEFAULT_SAMPLE_TIMEOUT_SECONDS,
    _worker_target: Any | None = None,
) -> dict[str, Any]:
    """Run the synthetic 4-CSV pipeline in an isolated, killable child process.

    Guarantees:
    - Single-flight concurrency lock (`SamplePipelineBusyError` if already running).
    - Hard process termination + verified reap on deadline (`SamplePipelineTimeoutError`).
    - Fails closed (`SamplePipelineTerminationError`) if the child cannot be confirmed
      stopped and reaped: preserves `run_dir` and keeps `_SAMPLE_LOCK` held.
    - Temp directory is removed ONLY after the child process is confirmed exited and reaped.
    - Concurrency lock is released ONLY after confirmed termination and cleanup finish.
    """
    if not isinstance(timeout_seconds, (int, float)) or isinstance(timeout_seconds, bool) or timeout_seconds <= 0:
        raise ValueError("timeout_seconds must be a positive number.")

    if not _SAMPLE_LOCK.acquire(blocking=False):
        raise SamplePipelineBusyError("A sample pipeline run is already in progress.")

    run_dir: Path | None = None
    proc: multiprocessing.process.BaseProcess | None = None
    target = _worker_target or _sample_child_worker
    termination_attempted = False
    child_confirmed_stopped = True
    try:
        run_dir = Path(tempfile.mkdtemp(prefix="cp_sample_"))
        _assert_isolated_path(run_dir)
        result_file = run_dir / "result.json"

        ctx = multiprocessing.get_context("spawn")
        proc = ctx.Process(
            target=target,
            args=(str(run_dir), str(result_file)),
            daemon=True,
        )
        child_confirmed_stopped = False
        proc.start()
        proc.join(timeout=float(timeout_seconds))

        if proc.is_alive():
            termination_attempted = True
            _terminate_and_reap(proc)
            child_confirmed_stopped = True
            raise SamplePipelineTimeoutError(
                "Sample pipeline exceeded its execution deadline and was terminated."
            )

        termination_attempted = True
        _terminate_and_reap(proc)
        child_confirmed_stopped = True

        if proc.exitcode != 0 or not result_file.exists():
            raise SamplePipelineExecutionError("Sample pipeline failed during execution.")

        data = json.loads(result_file.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or "_error" in data:
            raise SamplePipelineExecutionError("Sample pipeline reported an execution failure.")
        return data
    finally:
        # Never clean up temp files or release the lock unless the child is confirmed stopped and reaped.
        if not child_confirmed_stopped:
            if proc is None or proc.pid is None:
                child_confirmed_stopped = True
            elif not termination_attempted:
                termination_attempted = True
                _terminate_and_reap(proc)
                child_confirmed_stopped = True
        if child_confirmed_stopped:
            try:
                if run_dir is not None and run_dir.exists():
                    shutil.rmtree(run_dir)
            finally:
                _SAMPLE_LOCK.release()

