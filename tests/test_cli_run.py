"""Tests for the single-command `python -m clintrace.cli run` pipeline orchestrator."""

from __future__ import annotations

import csv
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from clintrace import cli
from clintrace.config import TABLE_SCHEMA_MAP
from clintrace.provenance import validate_ledger

PAT_COLS = list(TABLE_SCHEMA_MAP["patients"].required_columns)
COND_COLS = list(TABLE_SCHEMA_MAP["conditions"].required_columns)
MED_COLS = list(TABLE_SCHEMA_MAP["medications"].required_columns)
OBS_COLS = list(TABLE_SCHEMA_MAP["observations"].required_columns)

EXPECTED_ARTIFACTS = (
    "clintrace_staging.duckdb",
    "ingestion_report.json",
    "normalization_report.json",
    "clintrace_clean.duckdb",
    "privacy_report.json",
    "research_report.json",
    "provenance_ledger.json",
)


def _write_csv(path: Path, header: list[str], rows: list[list[str]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(header)
        writer.writerows(rows)


def _build_alt_dataset(input_dir: Path, *, patient_count: int = 12) -> None:
    """Create a synthetic four-CSV dataset in an arbitrary folder (includes 1 exact dup)."""
    patients = [
        [
            f"ALT_PID_{i:03d}", "1982-04-12", "", f"999-10-{i:04d}", f"DRV_{i:03d}", f"PSP_{i:03d}",
            "Mx.", f"Alex{i}", f"Taylor{i}", "", "", "S", "white", "nonhispanic",
            "F", "City MA US", f"{i} Oak St", "City", "MA", "County",
            "02101", "42.3", "-71.0", "10.0", "5.0",
        ]
        for i in range(1, patient_count + 1)
    ]
    conditions = [
        ["2020-01-01", "", f"ALT_PID_{i:03d}", f"EC_{i}", "44054006", "Diabetes"]
        for i in range(1, patient_count + 1)
    ]
    medications = [
        ["2020-02-01T10:00:00Z", "", f"ALT_PID_{i:03d}", f"PY_{i}", f"EM_{i}", "860975", "Metformin 500 MG", "10", "0", "1", "10", "44054006", "Diabetes"]
        for i in range(1, patient_count + 1)
    ]
    observations = [
        ["2020-03-01T10:00:00Z", f"ALT_PID_{i:03d}", f"EO_{i}", "4548-4", "HbA1c", "6.9", "%", "numeric"]
        for i in range(1, patient_count + 1)
    ]
    # Add 1 exact duplicate observation to verify ingestion rejection reconciliation.
    observations.append(list(observations[0]))

    _write_csv(input_dir / "patients.csv", PAT_COLS, patients)
    _write_csv(input_dir / "conditions.csv", COND_COLS, conditions)
    _write_csv(input_dir / "medications.csv", MED_COLS, medications)
    _write_csv(input_dir / "observations.csv", OBS_COLS, observations)


def test_run_command_end_to_end_on_alternate_folder(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    alt_input = tmp_path / "alternate_cohort_csv"
    out_dir = tmp_path / "pipeline_out"
    key_file = tmp_path / "keys" / "pseudo.key"
    secret_hex = "ab" * 32
    key_file.parent.mkdir(parents=True, exist_ok=True)
    key_file.write_text(secret_hex + "\n", encoding="utf-8")
    monkeypatch.delenv("CLINTRACE_PSEUDO_KEY", raising=False)

    _build_alt_dataset(alt_input, patient_count=12)

    exit_code = cli.main([
        "run",
        "--input-dir", str(alt_input),
        "--outputs-dir", str(out_dir),
        "--key-path", str(key_file),
    ])
    captured = capsys.readouterr()
    assert exit_code == 0, captured.err
    # Secret key must never appear in stdout/stderr.
    assert secret_hex not in captured.out
    assert secret_hex not in captured.err
    assert secret_hex[:16] not in captured.out

    # Verify all expected artifacts exist.
    for artifact in EXPECTED_ARTIFACTS:
        assert (out_dir / artifact).exists(), f"Missing artifact: {artifact}"

    # Verify stage order in output.
    lines = captured.out.splitlines()
    stage_indices = [
        next(i for i, line in enumerate(lines) if line.startswith(prefix))
        for prefix in ("[1/5]", "[2/5]", "[3/5]", "[4/5]", "[5/5]")
    ]
    assert stage_indices == sorted(stage_indices)

    # Verify row reconciliation & validated provenance ledger.
    ledger = json.loads((out_dir / "provenance_ledger.json").read_text(encoding="utf-8"))
    validate_ledger(ledger)
    assert ledger["pipeline_integrity"]["overall_status"] == "SUCCESS"
    ing = ledger["source_ingestion"]
    assert ing["total_rows_read"] == 49  # 12+12+12+13
    assert ing["total_rows_accepted"] == 48
    assert ing["total_rows_rejected"] == 1
    assert ledger["normalization"]["total_rows_in"] == 48
    assert ledger["normalization"]["total_rows_out"] == 48
    assert ledger["normalization"]["total_rows_rejected"] == 0
    assert ledger["privacy"]["is_anonymized"] is False
    assert all(r["matched"] is True for r in ledger["privacy"]["table_reconciliation"])

    # Verify research query agreement.
    research = json.loads((out_dir / "research_report.json").read_text(encoding="utf-8"))
    assert research["validation_status"] == "PASSED"
    assert research["verification_agreed"] is True
    assert research["qualifying_patient_count"] == 12


def test_run_command_via_subprocess_module_invocation(tmp_path: Path) -> None:
    alt_input = tmp_path / "sub_input"
    out_dir = tmp_path / "sub_out"
    key_file = tmp_path / "sub_key" / "pseudo.key"
    _build_alt_dataset(alt_input, patient_count=10)

    proc = subprocess.run(
        [
            sys.executable, "-m", "clintrace.cli", "run",
            "--input-dir", str(alt_input),
            "--outputs-dir", str(out_dir),
            "--key-path", str(key_file),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert key_file.exists()
    assert (out_dir / "provenance_ledger.json").exists()
    # Newly generated key must never be printed.
    key_hex = key_file.read_text(encoding="utf-8").strip()
    assert key_hex not in proc.stdout
    assert key_hex not in proc.stderr


def test_run_command_rejects_invalid_input_and_protects_existing_output(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    key_file = tmp_path / "pseudo.key"

    # 1. Missing input directory -> exit 2, output dir not created.
    missing_out = tmp_path / "out_missing"
    rc = cli.main(["run", "--input-dir", str(tmp_path / "nope"), "--outputs-dir", str(missing_out), "--key-path", str(key_file)])
    assert rc == 2
    assert not missing_out.exists()

    # 2. Input directory missing required CSV -> exit 2, output dir not created.
    incomplete_in = tmp_path / "incomplete"
    incomplete_in.mkdir()
    _write_csv(incomplete_in / "patients.csv", PAT_COLS, [])
    incomplete_out = tmp_path / "out_incomplete"
    rc = cli.main(["run", "--input-dir", str(incomplete_in), "--outputs-dir", str(incomplete_out), "--key-path", str(key_file)])
    assert rc == 2
    assert not incomplete_out.exists()

    # 3. Output directory inside or equal to input directory -> exit 2.
    valid_in = tmp_path / "valid_in"
    _build_alt_dataset(valid_in, patient_count=10)
    assert cli.main(["run", "--input-dir", str(valid_in), "--outputs-dir", str(valid_in), "--key-path", str(key_file)]) == 2
    assert cli.main(["run", "--input-dir", str(valid_in), "--outputs-dir", str(valid_in / "nested_out"), "--key-path", str(key_file)]) == 2

    # 4. Existing empty output directory -> exit 2, untouched.
    empty_out = tmp_path / "empty_out"
    empty_out.mkdir()
    assert cli.main(["run", "--input-dir", str(valid_in), "--outputs-dir", str(empty_out), "--key-path", str(key_file)]) == 2
    assert list(empty_out.iterdir()) == []

    # 5. Existing non-empty output directory -> exit 2, sentinel preserved.
    nonempty_out = tmp_path / "nonempty_out"
    nonempty_out.mkdir()
    sentinel = nonempty_out / "keep.txt"
    sentinel.write_text("do not overwrite", encoding="utf-8")
    assert cli.main(["run", "--input-dir", str(valid_in), "--outputs-dir", str(nonempty_out), "--key-path", str(key_file)]) == 2
    assert sentinel.read_text(encoding="utf-8") == "do not overwrite"

    # 6. Key path placed inside output directory -> exit 2.
    fresh_out = tmp_path / "fresh_out"
    assert cli.main(["run", "--input-dir", str(valid_in), "--outputs-dir", str(fresh_out), "--key-path", str(fresh_out / "pseudo.key")]) == 2
    assert not fresh_out.exists()
    _ = capsys.readouterr()


def test_run_command_fails_fast_on_stage_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A. Schema error in Stage 1 returns exit 2 and does not run later stages.
    bad_in = tmp_path / "bad_schema_in"
    _build_alt_dataset(bad_in, patient_count=10)
    _write_csv(bad_in / "conditions.csv", ["WRONG_COL"], [["x"]])
    bad_out = tmp_path / "bad_schema_out"
    rc = cli.main(["run", "--input-dir", str(bad_in), "--outputs-dir", str(bad_out), "--key-path", str(tmp_path / "k.key")])
    assert rc == 2
    assert not (bad_out / "clintrace_clean.duckdb").exists()
    assert not (bad_out / "provenance_ledger.json").exists()

    # B. Exception in Stage 2 stops immediately before privacy/research/provenance.
    good_in = tmp_path / "good_in"
    _build_alt_dataset(good_in, patient_count=10)
    fail_out = tmp_path / "fail_stage2_out"
    called: list[str] = []

    def boom_norm(**kwargs: Any) -> None:
        called.append("normalize")
        raise RuntimeError("boom")

    def spy_priv(**kwargs: Any) -> None:
        called.append("privatize")

    monkeypatch.setattr(cli, "run_normalization", boom_norm)
    monkeypatch.setattr(cli, "run_privacy_engine", spy_priv)
    rc2 = cli.main(["run", "--input-dir", str(good_in), "--outputs-dir", str(fail_out), "--key-path", str(tmp_path / "k2.key")])
    assert rc2 == 1
    assert called == ["normalize"]
    assert not (fail_out / "clintrace_clean.duckdb").exists()
    assert not (fail_out / "provenance_ledger.json").exists()


def test_run_command_stage5_provenance_failure_returns_nonzero(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    alt_input = tmp_path / "stage5_input"
    out_dir = tmp_path / "stage5_out"
    key_file = tmp_path / "stage5.key"
    _build_alt_dataset(alt_input, patient_count=10)

    def boom_provenance(**kwargs: Any) -> dict[str, Any]:
        raise RuntimeError("simulated provenance failure")

    monkeypatch.setattr(cli, "build_provenance_ledger", boom_provenance)
    rc = cli.main([
        "run",
        "--input-dir", str(alt_input),
        "--outputs-dir", str(out_dir),
        "--key-path", str(key_file),
    ])
    captured = capsys.readouterr()
    assert rc == 1
    assert "[5/5]" not in captured.out
    assert "Pipeline outputs written to:" not in captured.out
    assert "Stage 5 (provenance) failed" in captured.err
    assert "did not complete" in captured.err.lower()
    assert str(out_dir) in captured.err
    # Earlier stage outputs remain preserved for debugging; ledger was not written.
    assert (out_dir / "clintrace_clean.duckdb").exists()
    assert (out_dir / "research_report.json").exists()
    assert not (out_dir / "provenance_ledger.json").exists()


def test_run_command_preserves_partial_outputs_without_touching_existing_data(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    alt_input = tmp_path / "partial_input"
    fail_out = tmp_path / "partial_out"
    existing_dir = tmp_path / "existing_user_data"
    existing_dir.mkdir()
    sentinel = existing_dir / "keep_me.txt"
    sentinel.write_text("original user content", encoding="utf-8")
    key_file = tmp_path / "partial.key"
    _build_alt_dataset(alt_input, patient_count=10)

    # First ensure existing user dir cannot be overwritten at all.
    rc_existing = cli.main([
        "run",
        "--input-dir", str(alt_input),
        "--outputs-dir", str(existing_dir),
        "--key-path", str(key_file),
    ])
    assert rc_existing == 2
    assert sentinel.read_text(encoding="utf-8") == "original user content"
    _ = capsys.readouterr()

    # Now fail during Stage 3 and verify Stage 1-2 partial artifacts remain intact.
    def boom_privacy(**kwargs: Any) -> Any:
        raise RuntimeError("simulated privacy failure")

    monkeypatch.setattr(cli, "run_privacy_engine", boom_privacy)
    rc_fail = cli.main([
        "run",
        "--input-dir", str(alt_input),
        "--outputs-dir", str(fail_out),
        "--key-path", str(key_file),
    ])
    captured = capsys.readouterr()
    assert rc_fail == 1
    assert "did not complete" in captured.err.lower()
    assert "partial artifacts" in captured.err.lower()
    assert str(fail_out) in captured.err
    # Stage 1 & 2 artifacts preserved in the newly created output directory.
    assert (fail_out / "clintrace_staging.duckdb").exists()
    assert (fail_out / "ingestion_report.json").exists()
    assert (fail_out / "normalization_report.json").exists()
    # Downstream artifacts not created.
    assert not (fail_out / "clintrace_clean.duckdb").exists()
    assert not (fail_out / "research_report.json").exists()
    assert not (fail_out / "provenance_ledger.json").exists()
    # Unrelated existing user data untouched.
    assert sentinel.read_text(encoding="utf-8") == "original user content"
