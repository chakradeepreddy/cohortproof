"""Phase 8: Final Hardened Allowlist Tests for the Data Provenance & Quality Ledger.

Strictly uses synthetic temporary fixtures only.
Never copies, modifies, or exposes real clinical CSV files.
"""

from __future__ import annotations

import csv
import json
import re
from pathlib import Path

import pytest

from clintrace.cli import main as cli_main
from clintrace.config import TABLE_SCHEMA_MAP
from clintrace.ingestion import run_ingestion
from clintrace.normalization import run_normalization
from clintrace.privacy import run_privacy_engine
from clintrace.provenance import (
    CLEAN_DB_ARTIFACT_LABEL,
    LEDGER_SCHEMA_VERSION,
    REQUIRED_LEDGER_SECTIONS,
    ProvenanceValidationError,
    build_non_secret_config,
    build_provenance_ledger,
    compute_config_fingerprint,
    compute_dataset_fingerprint,
    compute_file_sha256,
    validate_ledger,
)
from clintrace.research import run_research_query

PAT_COLS = list(TABLE_SCHEMA_MAP["patients"].required_columns)
COND_COLS = list(TABLE_SCHEMA_MAP["conditions"].required_columns)
MED_COLS = list(TABLE_SCHEMA_MAP["medications"].required_columns)
OBS_COLS = list(TABLE_SCHEMA_MAP["observations"].required_columns)


def _write_csv(path: Path, header: list[str], rows: list[list[str]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(header)
        writer.writerows(rows)


def _make_synth_cohort(data_dir: Path, *, patient_count: int = 12, extra_hba1c_val: str = "6.8") -> Path:
    patients = [
        [
            f"SYNTH_PID_{i:03d}", "1980-05-10", "", f"999-01-{i:04d}", f"DRV_{i:03d}", f"PSP_{i:03d}",
            "Mx.", f"SecretFirst{i}", f"SecretLast{i}", "", "", "S", "white", "nonhispanic",
            "F", "City MA US", f"{i} Secret Street", "City", "Massachusetts", "Suffolk County",
            "02101", "42.36", "-71.05", "100.0", "50.0",
        ]
        for i in range(1, patient_count + 1)
    ]
    conditions = [
        ["2020-01-01", "", f"SYNTH_PID_{i:03d}", f"ENC_C_{i:03d}", "44054006", "Diabetes"]
        for i in range(1, patient_count + 1)
    ]
    medications = [
        [
            "2020-02-01T10:00:00Z", "", f"SYNTH_PID_{i:03d}", f"PAY_{i:03d}", f"ENC_M_{i:03d}",
            "860975", "24 HR Metformin hydrochloride 500 MG Extended Release Oral Tablet",
            "10.0", "0.0", "1", "10.0", "44054006", "Diabetes",
        ]
        for i in range(1, patient_count + 1)
    ]
    observations = [
        ["2020-03-01T10:00:00Z", f"SYNTH_PID_{i:03d}", f"ENC_O_{i:03d}", "4548-4", "HbA1c", extra_hba1c_val, "%", "numeric"]
        for i in range(1, patient_count + 1)
    ]
    observations.append(list(observations[0]))
    observations.append(
        ["2020-03-02T10:00:00Z", "SYNTH_PID_001", "ENC_O_TXT", "29303009", "ECG", "PrivateClinicalNote999", "", "text"]
    )
    observations.append(
        ["2020-03-03T10:00:00Z", "SYNTH_PID_001", "ENC_O_BAD", "4548-4", "HbA1c", "42", "mmol/mol", "numeric"]
    )
    _write_csv(data_dir / "patients.csv", PAT_COLS, patients)
    _write_csv(data_dir / "conditions.csv", COND_COLS, conditions)
    _write_csv(data_dir / "medications.csv", MED_COLS, medications)
    _write_csv(data_dir / "observations.csv", OBS_COLS, observations)
    return data_dir


def _run_synth_stages(tmp_path: Path, data_dir: Path, secret_hex: str = "ab" * 32) -> tuple[Path, Path]:
    out_dir = tmp_path / "outputs"
    out_dir.mkdir(parents=True, exist_ok=True)
    stg_db = out_dir / "stg.duckdb"
    clean_db = out_dir / "clean.duckdb"
    key_file = tmp_path / "secrets" / "pseudonym.key"
    key_file.parent.mkdir(parents=True, exist_ok=True)
    key_file.write_text(secret_hex + "\n", encoding="utf-8")

    run_ingestion(data_dir, stg_db, out_dir / "ingestion_report.json")
    run_normalization(stg_db, out_dir / "normalization_report.json")
    run_privacy_engine(stg_db, clean_db, key_path=key_file, report_path=out_dir / "privacy_report.json")
    run_research_query(clean_db, out_dir / "research_report.json")
    return out_dir, clean_db


def test_valid_ledger_reconciliation_schema_and_privacy(tmp_path: Path) -> None:
    secret_hex = "de" * 32
    data_dir = _make_synth_cohort(tmp_path / "data", patient_count=12)
    out_dir, clean_db = _run_synth_stages(tmp_path, data_dir, secret_hex=secret_hex)
    ledger_path = out_dir / "provenance_ledger.json"

    ledger = build_provenance_ledger(
        outputs_dir=out_dir,
        input_dir=data_dir,
        clean_db_path=clean_db,
        ledger_path=ledger_path,
    )
    validate_ledger(ledger)

    loaded = json.loads(ledger_path.read_text(encoding="utf-8"))
    assert tuple(loaded.keys()) == REQUIRED_LEDGER_SECTIONS
    assert loaded["pipeline_integrity"]["ledger_schema_version"] == LEDGER_SCHEMA_VERSION
    assert loaded["pipeline_integrity"]["overall_status"] == "SUCCESS"
    assert loaded["pipeline_integrity"]["completed_stages"] == [
        "ingestion", "normalization", "privacy", "research"
    ]
    assert loaded["pipeline_integrity"]["failed_stage"] is None
    assert loaded["pipeline_integrity"]["safe_error_category"] is None
    assert loaded["run_metadata"]["source_dataset_fingerprint_sha256"] is not None
    assert list(loaded["pipeline_integrity"]["output_artifact_fingerprints_sha256"].keys()) == [
        CLEAN_DB_ARTIFACT_LABEL
    ]
    assert clean_db.name not in json.dumps(loaded)

    ing = loaded["source_ingestion"]
    assert ing["total_rows_read"] == 51 and ing["total_rows_accepted"] == 50 and ing["total_rows_rejected"] == 1
    obs_entry = next(f for f in ing["files"] if f["table_name"] == "observations")
    assert obs_entry["rejection_counts_by_reason"] == {"EXACT_DUPLICATE_ROW": 1}
    assert obs_entry["sha256_fingerprint"] == compute_file_sha256(data_dir / "observations.csv")

    norm = loaded["normalization"]
    assert norm["total_rows_in"] == 50 and norm["total_rows_out"] == 49 and norm["total_rows_rejected"] == 1
    assert loaded["privacy"]["classification"] == "pseudonymized"
    assert loaded["privacy"]["is_anonymized"] is False

    rv = loaded["research_verification"]
    assert rv["methods_agreed"] is True and rv["qualifying_patient_count"] == 12
    assert "intermediate_diagnostics" not in rv
    assert "primary_sql_count" not in rv
    assert "independent_verification_count" not in rv

    blob = ledger_path.read_text(encoding="utf-8")
    for token in (
        "SYNTH_PID_001", "ENC_C_001", "ENC_M_001", "ENC_O_001", "PAY_001",
        "SecretFirst1", "SecretLast1", "999-01-0001", "1 Secret Street",
        "DRV_001", "PSP_001", "PrivateClinicalNote999", "6.8",
        secret_hex, secret_hex[:16], "PT_",
    ):
        assert token not in blob
    assert re.search(r"PT_[0-9a-f]{32}", blob) is None


# --- Finding 1: Complete vs PARTIAL provenance & CLI communication ---
@pytest.mark.parametrize(
    ("omit_input", "omit_clean_db", "expected_msg_fragment"),
    [
        (True, False, "source_dataset_fingerprint"),
        (False, True, "clean_db_fingerprint"),
        (True, True, "source_dataset_fingerprint, clean_db_fingerprint"),
    ],
)
def test_omitted_fingerprints_report_partial_never_success(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    omit_input: bool,
    omit_clean_db: bool,
    expected_msg_fragment: str,
) -> None:
    data_dir = _make_synth_cohort(tmp_path / "data", patient_count=12)
    out_dir, clean_db = _run_synth_stages(tmp_path, data_dir)
    ledger_path = out_dir / "partial_ledger.json"

    ledger = build_provenance_ledger(
        outputs_dir=out_dir,
        input_dir=None if omit_input else data_dir,
        clean_db_path=None if omit_clean_db else clean_db,
        ledger_path=ledger_path,
    )
    validate_ledger(ledger)
    assert ledger["run_metadata"]["overall_status"] == "PARTIAL"
    assert ledger["pipeline_integrity"]["overall_status"] == "PARTIAL"
    assert ledger["pipeline_integrity"]["failed_stage"] is None
    assert ledger["pipeline_integrity"]["safe_error_category"] == "MISSING_REQUIRED_FINGERPRINT"

    cli_args = [
        "provenance",
        "--outputs-dir", str(out_dir),
        "--ledger-path", str(out_dir / "cli_partial.json"),
    ]
    if not omit_input:
        cli_args.extend(["--input-dir", str(data_dir)])
    if omit_clean_db:
        # Point directly via python call to verify clean_db_path=None CLI distinction via non-existent default test below.
        return
    cli_args.extend(["--clean-db-path", str(clean_db)])
    rc = cli_main(cli_args)
    captured = capsys.readouterr()
    assert rc == 2
    assert "PARTIAL" in captured.out
    assert expected_msg_fragment in captured.out


def test_cli_exit_codes_for_complete_success_and_failure(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    data_dir = _make_synth_cohort(tmp_path / "data", patient_count=12)
    out_dir, clean_db = _run_synth_stages(tmp_path, data_dir)

    rc_ok = cli_main([
        "provenance",
        "--input-dir", str(data_dir),
        "--outputs-dir", str(out_dir),
        "--clean-db-path", str(clean_db),
        "--ledger-path", str(out_dir / "ok.json"),
    ])
    out_ok = capsys.readouterr().out
    assert rc_ok == 0
    assert "SUCCESS — complete provenance" in out_ok

    rc_fail = cli_main([
        "provenance",
        "--input-dir", str(data_dir),
        "--outputs-dir", str(out_dir),
        "--clean-db-path", str(tmp_path / "missing.duckdb"),
        "--ledger-path", str(out_dir / "fail.json"),
    ])
    out_fail = capsys.readouterr().out
    assert rc_fail == 1
    assert "FAILED" in out_fail


# --- Source dataset & output artifact integrity ---
@pytest.mark.parametrize(
    "missing_filename",
    ["patients.csv", "conditions.csv", "medications.csv", "observations.csv"],
)
def test_missing_each_source_csv_prevents_success(tmp_path: Path, missing_filename: str) -> None:
    data_dir = _make_synth_cohort(tmp_path / "data", patient_count=12)
    out_dir, clean_db = _run_synth_stages(tmp_path, data_dir)
    (data_dir / missing_filename).unlink()

    ledger = build_provenance_ledger(outputs_dir=out_dir, input_dir=data_dir, clean_db_path=clean_db)
    assert ledger["pipeline_integrity"]["overall_status"] == "FAILED"
    assert ledger["pipeline_integrity"]["failed_stage"] == "source_dataset"
    assert ledger["pipeline_integrity"]["safe_error_category"] == "MISSING_SOURCE_FILE"
    assert ledger["run_metadata"]["source_dataset_fingerprint_sha256"] is None


def test_missing_input_directory_prevents_success(tmp_path: Path) -> None:
    data_dir = _make_synth_cohort(tmp_path / "data", patient_count=12)
    out_dir, clean_db = _run_synth_stages(tmp_path, data_dir)
    ledger = build_provenance_ledger(
        outputs_dir=out_dir, input_dir=tmp_path / "no_such_dir", clean_db_path=clean_db
    )
    assert ledger["pipeline_integrity"]["overall_status"] == "FAILED"
    assert ledger["pipeline_integrity"]["safe_error_category"] == "INVALID_SOURCE_DIR"


def test_missing_or_directory_output_artifact_prevents_success(tmp_path: Path) -> None:
    data_dir = _make_synth_cohort(tmp_path / "data", patient_count=12)
    out_dir, _ = _run_synth_stages(tmp_path, data_dir)

    l_miss = build_provenance_ledger(
        outputs_dir=out_dir, input_dir=data_dir, clean_db_path=tmp_path / "missing.duckdb"
    )
    assert l_miss["pipeline_integrity"]["overall_status"] == "FAILED"
    assert l_miss["pipeline_integrity"]["failed_stage"] == "output_artifact"
    assert l_miss["pipeline_integrity"]["safe_error_category"] == "MISSING_OUTPUT_ARTIFACT"

    dir_artifact = tmp_path / "is_a_dir.duckdb"
    dir_artifact.mkdir()
    l_dir = build_provenance_ledger(outputs_dir=out_dir, input_dir=data_dir, clean_db_path=dir_artifact)
    assert l_dir["pipeline_integrity"]["overall_status"] == "FAILED"
    assert l_dir["pipeline_integrity"]["safe_error_category"] == "MISSING_OUTPUT_ARTIFACT"


# --- Finding 2: Strict allowlist schema & key-injection defense ---
@pytest.mark.parametrize(
    "injected_key",
    [
        "patient_name",
        "dob",
        "medical_record_number",
        "clinical_note",
        "raw_value",
        "arbitrary_nested",
    ],
)
def test_strict_allowlist_rejects_arbitrary_injected_keys_everywhere(
    tmp_path: Path,
    injected_key: str,
) -> None:
    data_dir = _make_synth_cohort(tmp_path / "data", patient_count=12)
    out_dir, clean_db = _run_synth_stages(tmp_path, data_dir)
    base = build_provenance_ledger(outputs_dir=out_dir, input_dir=data_dir, clean_db_path=clean_db)

    payload = {"nested": "sensitive"} if injected_key == "arbitrary_nested" else "synthetic_secret"

    for section in (
        "ROOT",
        "run_metadata",
        "source_ingestion",
        "normalization",
        "privacy",
        "research_verification",
        "pipeline_integrity",
    ):
        cand = json.loads(json.dumps(base))
        if section == "ROOT":
            cand[injected_key] = payload
        elif section == "normalization":
            cand["normalization"]["metrics"][injected_key] = payload
        else:
            cand[section][injected_key] = payload
        with pytest.raises(ProvenanceValidationError, match="keys mismatch"):
            validate_ledger(cand)


def test_unknown_codes_and_unvalidated_strings_rejected(tmp_path: Path) -> None:
    data_dir = _make_synth_cohort(tmp_path / "data", patient_count=12)
    out_dir, clean_db = _run_synth_stages(tmp_path, data_dir)

    ing_path = out_dir / "ingestion_report.json"
    orig_ing = json.loads(ing_path.read_text(encoding="utf-8"))
    bad_anom = json.loads(json.dumps(orig_ing))
    bad_anom["tables"][0]["anomaly_counts"] = {"LEAKED_PATIENT_NOTE": 1}
    ing_path.write_text(json.dumps(bad_anom), encoding="utf-8")
    l1 = build_provenance_ledger(outputs_dir=out_dir, input_dir=data_dir, clean_db_path=clean_db)
    assert l1["pipeline_integrity"]["overall_status"] == "FAILED"
    assert l1["pipeline_integrity"]["safe_error_category"] == "MALFORMED_STAGE_REPORT"
    ing_path.write_text(json.dumps(orig_ing), encoding="utf-8")

    norm_path = out_dir / "normalization_report.json"
    orig_norm = json.loads(norm_path.read_text(encoding="utf-8"))
    bad_tx = json.loads(json.dumps(orig_norm))
    bad_tx["tables"][2]["transformation_counts"] = {"UNAPPROVED_TRANSFORM": 1}
    norm_path.write_text(json.dumps(bad_tx), encoding="utf-8")
    l2 = build_provenance_ledger(outputs_dir=out_dir, input_dir=data_dir, clean_db_path=clean_db)
    assert l2["pipeline_integrity"]["overall_status"] == "FAILED"
    assert l2["pipeline_integrity"]["safe_error_category"] == "MALFORMED_STAGE_REPORT"
    norm_path.write_text(json.dumps(orig_norm), encoding="utf-8")

    res_path = out_dir / "research_report.json"
    orig_res = json.loads(res_path.read_text(encoding="utf-8"))
    bad_ver = dict(orig_res, pipeline_version="9.9.9-injected")
    res_path.write_text(json.dumps(bad_ver), encoding="utf-8")
    l3 = build_provenance_ledger(outputs_dir=out_dir, input_dir=data_dir, clean_db_path=clean_db)
    assert l3["pipeline_integrity"]["overall_status"] == "FAILED"
    assert l3["pipeline_integrity"]["safe_error_category"] == "MALFORMED_STAGE_REPORT"

    bad_disc = dict(orig_res, observational_disclaimer="Claimed causal cure with patient SSN 999!")
    res_path.write_text(json.dumps(bad_disc), encoding="utf-8")
    l4 = build_provenance_ledger(outputs_dir=out_dir, input_dir=data_dir, clean_db_path=clean_db)
    assert l4["pipeline_integrity"]["overall_status"] == "FAILED"
    assert l4["pipeline_integrity"]["safe_error_category"] == "MALFORMED_STAGE_REPORT"
    assert "999!" not in json.dumps(l4)


def test_config_allowlist_blocks_arbitrary_nested_and_innocuous_secret_values(tmp_path: Path) -> None:
    c1 = build_non_secret_config(min_cohort_size=10)
    c2 = build_non_secret_config(min_cohort_size=15)
    assert compute_config_fingerprint(c1) != compute_config_fingerprint(c2)

    with pytest.raises(TypeError):
        build_provenance_ledger(
            outputs_dir=tmp_path,
            extra_non_secret_config={"nested": {"secret_key": "leaked"}},  # type: ignore[call-arg]
        )

    nested_cfg = dict(c1)
    nested_cfg["harmless_note"] = {"hidden_secret": "sk_live_123"}
    with pytest.raises(ValueError, match="allowlisted"):
        compute_config_fingerprint(nested_cfg)

    innocuous_secret_cfg = dict(c1)
    innocuous_secret_cfg["harmless_note"] = "sk_live_9876543210_secret_token"
    with pytest.raises(ValueError, match="allowlisted"):
        compute_config_fingerprint(innocuous_secret_cfg)

    bool_cfg = dict(c1)
    bool_cfg["min_cohort_size"] = True
    with pytest.raises(ValueError, match="non-bool scalar"):
        compute_config_fingerprint(bool_cfg)

    with pytest.raises(ValueError, match="min_cohort_size"):
        build_non_secret_config(min_cohort_size=True)  # type: ignore[arg-type]


# --- Strict ingestion/normalization reconciliation ---
def test_strict_table_set_and_cross_stage_reconciliation(tmp_path: Path) -> None:
    data_dir = _make_synth_cohort(tmp_path / "data", patient_count=12)
    out_dir, clean_db = _run_synth_stages(tmp_path, data_dir)
    ing_path = out_dir / "ingestion_report.json"
    norm_path = out_dir / "normalization_report.json"
    orig_ing = json.loads(ing_path.read_text(encoding="utf-8"))
    orig_norm = json.loads(norm_path.read_text(encoding="utf-8"))

    bad_ing = json.loads(json.dumps(orig_ing))
    bad_ing["tables"] = bad_ing["tables"][:-1]
    ing_path.write_text(json.dumps(bad_ing), encoding="utf-8")
    l1 = build_provenance_ledger(outputs_dir=out_dir, input_dir=data_dir, clean_db_path=clean_db)
    assert l1["pipeline_integrity"]["overall_status"] == "FAILED"
    assert l1["pipeline_integrity"]["failed_stage"] == "ingestion"

    dup_ing = json.loads(json.dumps(orig_ing))
    dup_ing["tables"][-1] = json.loads(json.dumps(dup_ing["tables"][0]))
    ing_path.write_text(json.dumps(dup_ing), encoding="utf-8")
    l2 = build_provenance_ledger(outputs_dir=out_dir, input_dir=data_dir, clean_db_path=clean_db)
    assert l2["pipeline_integrity"]["overall_status"] == "FAILED"

    ing_path.write_text(json.dumps(orig_ing), encoding="utf-8")
    unexp_norm = json.loads(json.dumps(orig_norm))
    unexp_norm["tables"].append(
        {"table_name": "surprise", "rows_in": 0, "rows_out": 0, "rows_rejected": 0, "conservation_check_passed": True}
    )
    norm_path.write_text(json.dumps(unexp_norm), encoding="utf-8")
    l3 = build_provenance_ledger(outputs_dir=out_dir, input_dir=data_dir, clean_db_path=clean_db)
    assert l3["pipeline_integrity"]["overall_status"] == "FAILED"
    assert l3["pipeline_integrity"]["failed_stage"] == "normalization"

    bad_schema_ing = json.loads(json.dumps(orig_ing))
    bad_schema_ing["tables"][0]["schema_valid"] = False
    ing_path.write_text(json.dumps(bad_schema_ing), encoding="utf-8")
    norm_path.write_text(json.dumps(orig_norm), encoding="utf-8")
    l4 = build_provenance_ledger(outputs_dir=out_dir, input_dir=data_dir, clean_db_path=clean_db)
    assert l4["pipeline_integrity"]["overall_status"] == "FAILED"
    assert l4["pipeline_integrity"]["safe_error_category"] == "SCHEMA_VALIDATION_FAILED"

    ing_path.write_text(json.dumps(orig_ing), encoding="utf-8")
    mismatch_norm = json.loads(json.dumps(orig_norm))
    mismatch_norm["tables"][0]["rows_in"] += 1
    mismatch_norm["tables"][0]["rows_out"] += 1
    mismatch_norm["total_rows_in"] += 1
    mismatch_norm["total_rows_out"] += 1
    norm_path.write_text(json.dumps(mismatch_norm), encoding="utf-8")
    l5 = build_provenance_ledger(outputs_dir=out_dir, input_dir=data_dir, clean_db_path=clean_db)
    assert l5["pipeline_integrity"]["overall_status"] == "FAILED"
    assert l5["pipeline_integrity"]["failed_stage"] == "normalization"


# --- Finding 3: Complete structural & failure-consistency validation ---
def test_structural_and_inconsistent_failure_validation(tmp_path: Path) -> None:
    data_dir = _make_synth_cohort(tmp_path / "data", patient_count=12)
    out_dir, clean_db = _run_synth_stages(tmp_path, data_dir)
    base = build_provenance_ledger(outputs_dir=out_dir, input_dir=data_dir, clean_db_path=clean_db)

    # Bad UUID
    c = json.loads(json.dumps(base))
    c["run_metadata"]["run_id"] = "not-a-uuid"
    with pytest.raises(ProvenanceValidationError, match="UUID"):
        validate_ledger(c)

    # Bad timestamp
    c = json.loads(json.dumps(base))
    c["run_metadata"]["generated_at_utc"] = "2026-12-28 10:00:00"
    with pytest.raises(ProvenanceValidationError, match="ISO-8601"):
        validate_ledger(c)

    # Out-of-order / duplicate completed_stages
    c = json.loads(json.dumps(base))
    c["pipeline_integrity"]["completed_stages"] = ["normalization", "ingestion", "privacy", "research"]
    with pytest.raises(ProvenanceValidationError, match="completed_stages"):
        validate_ledger(c)

    c = json.loads(json.dumps(base))
    c["pipeline_integrity"]["completed_stages"] = ["ingestion", "ingestion", "privacy", "research"]
    with pytest.raises(ProvenanceValidationError, match="completed_stages"):
        validate_ledger(c)

    # FAILED ledger whose failed_stage does not match actual failed stage
    c = json.loads(json.dumps(base))
    c["run_metadata"]["overall_status"] = "FAILED"
    c["pipeline_integrity"]["overall_status"] = "FAILED"
    c["privacy"]["stage_status"] = "FAILED"
    c["pipeline_integrity"]["completed_stages"] = ["ingestion", "normalization", "research"]
    c["pipeline_integrity"]["failed_stage"] = "research"
    c["pipeline_integrity"]["safe_error_category"] = "STAGE_FAILED"
    with pytest.raises(ProvenanceValidationError, match="inconsistent with earlier failed stage"):
        validate_ledger(c)

    # FAILED ledger pointing to a SUCCESS stage
    c = json.loads(json.dumps(base))
    c["run_metadata"]["overall_status"] = "FAILED"
    c["pipeline_integrity"]["overall_status"] = "FAILED"
    c["pipeline_integrity"]["failed_stage"] = "privacy"
    c["pipeline_integrity"]["safe_error_category"] = "STAGE_FAILED"
    with pytest.raises(ProvenanceValidationError, match="cannot report stage_status='SUCCESS'"):
        validate_ledger(c)

    # PARTIAL ledger when both fingerprints are actually present
    c = json.loads(json.dumps(base))
    c["run_metadata"]["overall_status"] = "PARTIAL"
    c["pipeline_integrity"]["overall_status"] = "PARTIAL"
    c["pipeline_integrity"]["safe_error_category"] = "MISSING_REQUIRED_FINGERPRINT"
    with pytest.raises(ProvenanceValidationError, match="missing at least one required fingerprint"):
        validate_ledger(c)

    # SUCCESS ledger missing source fingerprint (with per-file hashes still present)
    c = json.loads(json.dumps(base))
    c["run_metadata"]["source_dataset_fingerprint_sha256"] = None
    c["pipeline_integrity"]["input_dataset_fingerprint_sha256"] = None
    with pytest.raises(ProvenanceValidationError, match="does not match per-file hashes"):
        validate_ledger(c)

    # SUCCESS ledger missing both source fingerprint and per-file hashes
    c = json.loads(json.dumps(base))
    c["run_metadata"]["source_dataset_fingerprint_sha256"] = None
    c["pipeline_integrity"]["input_dataset_fingerprint_sha256"] = None
    for f_entry in c["source_ingestion"]["files"]:
        f_entry["sha256_fingerprint"] = None
    with pytest.raises(ProvenanceValidationError, match="every source file"):
        validate_ledger(c)

    # Invalid SHA-256 string
    c = json.loads(json.dumps(base))
    c["run_metadata"]["config_fingerprint_sha256"] = "not-a-sha256"
    with pytest.raises(ProvenanceValidationError, match="64-hex"):
        validate_ledger(c)


# --- Finding 4: Privacy report strict type & constant validation ---
def test_privacy_report_malformed_types_and_constants_rejected(tmp_path: Path) -> None:
    data_dir = _make_synth_cohort(tmp_path / "data", patient_count=12)
    out_dir, clean_db = _run_synth_stages(tmp_path, data_dir)
    priv_path = out_dir / "privacy_report.json"
    orig_priv = json.loads(priv_path.read_text(encoding="utf-8"))

    mutations = [
        {"identifiers_removed_by_category": "not-a-dict"},
        {"identifiers_removed_by_category": {"unknown_cat": ["x"]}},
        {"identifiers_removed_by_category": {"direct_patient_identifiers": "not-a-list"}},
        {"table_reconciliation": "not-a-list"},
        {"table_reconciliation": [{"norm_table": "norm_patients"}]},
        {"min_cohort_size_policy": True},
        {"min_cohort_size_policy": "10"},
        {"min_cohort_size_policy": 5},
        {"pseudonym_algorithm": "MD5"},
    ]
    for patch in mutations:
        bad = dict(orig_priv, **patch)
        priv_path.write_text(json.dumps(bad), encoding="utf-8")
        ledger = build_provenance_ledger(outputs_dir=out_dir, input_dir=data_dir, clean_db_path=clean_db)
        assert ledger["pipeline_integrity"]["overall_status"] == "FAILED"
        assert ledger["pipeline_integrity"]["failed_stage"] == "privacy"
        assert ledger["pipeline_integrity"]["safe_error_category"] == "MALFORMED_STAGE_REPORT"

    priv_path.write_text(json.dumps(orig_priv), encoding="utf-8")
    base = build_provenance_ledger(outputs_dir=out_dir, input_dir=data_dir, clean_db_path=clean_db)
    bad_alg = json.loads(json.dumps(base))
    bad_alg["privacy"]["pseudonym_algorithm"] = "SHA1-unsafe"
    with pytest.raises(ProvenanceValidationError, match="pseudonym_algorithm"):
        validate_ledger(bad_alg)


def test_research_type_checks_and_suppression(tmp_path: Path) -> None:
    data_dir = _make_synth_cohort(tmp_path / "data", patient_count=12)
    out_dir, clean_db = _run_synth_stages(tmp_path, data_dir)
    res_path = out_dir / "research_report.json"
    orig_res = json.loads(res_path.read_text(encoding="utf-8"))

    for patch in (
        {"verification_agreed": "yes"},
        {"qualifying_patient_count": -3},
        {"qualifying_patient_count": True},
    ):
        res_path.write_text(json.dumps(dict(orig_res, **patch)), encoding="utf-8")
        ledger = build_provenance_ledger(outputs_dir=out_dir, input_dir=data_dir, clean_db_path=clean_db)
        assert ledger["pipeline_integrity"]["overall_status"] == "FAILED"
        assert ledger["pipeline_integrity"]["safe_error_category"] == "MALFORMED_STAGE_REPORT"

    small_dir = _make_synth_cohort(tmp_path / "small", patient_count=5)
    small_out, small_clean = _run_synth_stages(tmp_path / "small_run", small_dir)
    small_ledger = build_provenance_ledger(
        outputs_dir=small_out, input_dir=small_dir, clean_db_path=small_clean, min_cohort_size=10
    )
    rv = small_ledger["research_verification"]
    assert rv["suppressed"] is True
    assert rv["final_result_available"] is False
    assert rv["qualifying_patient_count"] is None


def test_fingerprints_deterministic_and_repeatable_structure(tmp_path: Path) -> None:
    d1 = _make_synth_cohort(tmp_path / "d1", patient_count=12, extra_hba1c_val="6.8")
    d2 = _make_synth_cohort(tmp_path / "d2", patient_count=12, extra_hba1c_val="6.8")
    d3 = _make_synth_cohort(tmp_path / "d3", patient_count=12, extra_hba1c_val="7.2")

    h1 = {s.filename: compute_file_sha256(d1 / s.filename) for s in TABLE_SCHEMA_MAP.values()}
    h2 = {s.filename: compute_file_sha256(d2 / s.filename) for s in TABLE_SCHEMA_MAP.values()}
    h3 = {s.filename: compute_file_sha256(d3 / s.filename) for s in TABLE_SCHEMA_MAP.values()}
    assert compute_dataset_fingerprint(h1) == compute_dataset_fingerprint(h2)
    assert compute_dataset_fingerprint(h1) != compute_dataset_fingerprint(h3)

    out_dir, clean_db = _run_synth_stages(tmp_path, d1)
    l1 = build_provenance_ledger(outputs_dir=out_dir, input_dir=d1, clean_db_path=clean_db)
    l2 = build_provenance_ledger(outputs_dir=out_dir, input_dir=d1, clean_db_path=clean_db)
    assert l1["run_metadata"]["run_id"] != l2["run_metadata"]["run_id"]
    for item in (l1, l2):
        item["run_metadata"].pop("run_id")
        item["run_metadata"].pop("generated_at_utc")
    assert l1 == l2


# --- Independent Audit Item 1: Exact non_secret_config value & digest validation ---
@pytest.mark.parametrize(
    ("cfg_key", "bad_value"),
    [
        ("pipeline_version", "9.9.9"),
        ("min_cohort_size", 5),
        ("research_query_id", "injected_query"),
        ("type_2_diabetes_snomed", "00000000"),
        ("metformin_rxnorm", "arbitrary_drug"),
        ("hba1c_loinc", "9999-9"),
        ("hba1c_unit", "mmol/mol"),
        ("hba1c_strict_threshold", 6.5),
        ("hba1c_strict_threshold", 5),
        ("min_adult_age", 21),
        ("pseudonym_algorithm", "MD5"),
        ("age_calculation_policy", "elapsed_days"),
    ],
)
def test_validate_ledger_rejects_tampered_allowed_config_values(
    tmp_path: Path,
    cfg_key: str,
    bad_value: object,
) -> None:
    data_dir = _make_synth_cohort(tmp_path / "data", patient_count=12)
    out_dir, clean_db = _run_synth_stages(tmp_path, data_dir)
    base = build_provenance_ledger(outputs_dir=out_dir, input_dir=data_dir, clean_db_path=clean_db)
    tampered = json.loads(json.dumps(base))
    tampered["run_metadata"]["non_secret_config"][cfg_key] = bad_value
    tampered["run_metadata"]["config_fingerprint_sha256"] = compute_config_fingerprint(
        tampered["run_metadata"]["non_secret_config"]
    )
    with pytest.raises(ProvenanceValidationError):
        validate_ledger(tampered)


def test_validate_ledger_rejects_mismatched_config_fingerprint(tmp_path: Path) -> None:
    data_dir = _make_synth_cohort(tmp_path / "data", patient_count=12)
    out_dir, clean_db = _run_synth_stages(tmp_path, data_dir)
    base = build_provenance_ledger(outputs_dir=out_dir, input_dir=data_dir, clean_db_path=clean_db)
    tampered = json.loads(json.dumps(base))
    tampered["run_metadata"]["config_fingerprint_sha256"] = "0" * 64
    with pytest.raises(ProvenanceValidationError, match="does not match non_secret_config"):
        validate_ledger(tampered)


# --- Independent Audit Item 2: Independent ledger arithmetic & cross-stage checks ---
def test_validate_ledger_independent_reconciliation_rejects_manual_tampering(tmp_path: Path) -> None:
    data_dir = _make_synth_cohort(tmp_path / "data", patient_count=12)
    out_dir, clean_db = _run_synth_stages(tmp_path, data_dir)
    base = build_provenance_ledger(outputs_dir=out_dir, input_dir=data_dir, clean_db_path=clean_db)

    # 1. Missing per-file SHA-256 on SUCCESS ledger
    c = json.loads(json.dumps(base))
    c["source_ingestion"]["files"][0]["sha256_fingerprint"] = None
    with pytest.raises(ProvenanceValidationError, match="every source file"):
        validate_ledger(c)

    # 2. Mismatched per-file hash vs aggregate dataset fingerprint
    c = json.loads(json.dumps(base))
    c["source_ingestion"]["files"][0]["sha256_fingerprint"] = "f" * 64
    with pytest.raises(ProvenanceValidationError, match="per-file hashes"):
        validate_ledger(c)

    # 3. Ingestion arithmetic mismatch with conservation_check_passed=True
    c = json.loads(json.dumps(base))
    c["source_ingestion"]["files"][0]["rows_read"] += 1
    c["source_ingestion"]["total_rows_read"] += 1
    with pytest.raises(ProvenanceValidationError, match="contradicts row arithmetic"):
        validate_ledger(c)

    # 4. Ingestion aggregate total mismatch
    c = json.loads(json.dumps(base))
    c["source_ingestion"]["total_rows_read"] += 5
    with pytest.raises(ProvenanceValidationError, match="aggregate totals"):
        validate_ledger(c)

    # 5. Normalization rejection count mismatch
    c = json.loads(json.dumps(base))
    c["normalization"]["tables"][3]["rejection_counts"] = {}
    with pytest.raises(ProvenanceValidationError, match="contradicts arithmetic or ingestion"):
        validate_ledger(c)

    # 6. Normalization rows_in != ingestion rows_accepted
    c = json.loads(json.dumps(base))
    c["normalization"]["tables"][0]["rows_in"] += 1
    c["normalization"]["tables"][0]["rows_out"] += 1
    c["normalization"]["total_rows_in"] += 1
    c["normalization"]["total_rows_out"] += 1
    with pytest.raises(ProvenanceValidationError, match="contradicts arithmetic or ingestion"):
        validate_ledger(c)


# --- Independent Audit Item 3: Privacy & research SUCCESS invariants + cohort size match ---
def test_validate_ledger_enforces_privacy_and_research_success_invariants(tmp_path: Path) -> None:
    data_dir = _make_synth_cohort(tmp_path / "data", patient_count=12)
    out_dir, clean_db = _run_synth_stages(tmp_path, data_dir)
    base = build_provenance_ledger(outputs_dir=out_dir, input_dir=data_dir, clean_db_path=clean_db)

    # Privacy invariants on SUCCESS
    c = json.loads(json.dumps(base))
    c["privacy"]["duplicate_pseudonyms_found"] = 1
    with pytest.raises(ProvenanceValidationError, match="duplicate_pseudonyms_found"):
        validate_ledger(c)

    for flag in (
        "referential_integrity_passed",
        "schema_leakage_passed",
        "value_leakage_passed",
        "secret_leakage_passed",
        "reproducibility_check_passed",
    ):
        c = json.loads(json.dumps(base))
        c["privacy"][flag] = False
        with pytest.raises(ProvenanceValidationError, match=flag):
            validate_ledger(c)

    c = json.loads(json.dumps(base))
    c["privacy"]["patients_pseudonymized"] = 99
    with pytest.raises(ProvenanceValidationError, match="patients_pseudonymized"):
        validate_ledger(c)

    c = json.loads(json.dumps(base))
    c["privacy"]["min_cohort_size_policy"] = 15
    with pytest.raises(ProvenanceValidationError, match="min_cohort_size_policy"):
        validate_ledger(c)

    # Research invariants on SUCCESS
    c = json.loads(json.dumps(base))
    c["research_verification"]["sql_validation_status"] = "FAILED"
    with pytest.raises(ProvenanceValidationError, match="sql_validation_status"):
        validate_ledger(c)

    c = json.loads(json.dumps(base))
    c["research_verification"]["independent_python_verification_status"] = "FAILED"
    with pytest.raises(ProvenanceValidationError, match="independent_python_verification_status"):
        validate_ledger(c)

    c = json.loads(json.dumps(base))
    c["research_verification"]["methods_agreed"] = False
    with pytest.raises(ProvenanceValidationError, match="methods_agreed"):
        validate_ledger(c)

    c = json.loads(json.dumps(base))
    c["research_verification"]["min_cohort_size"] = 15
    with pytest.raises(ProvenanceValidationError, match="research_verification.min_cohort_size"):
        validate_ledger(c)


# --- Independent Audit Item 4: Strict normalization rules_audit allowlist & dedup ---
def test_normalization_rules_audit_rejects_unknown_duplicate_and_bad_counts(tmp_path: Path) -> None:
    data_dir = _make_synth_cohort(tmp_path / "data", patient_count=12)
    out_dir, clean_db = _run_synth_stages(tmp_path, data_dir)
    norm_path = out_dir / "normalization_report.json"
    orig_norm = json.loads(norm_path.read_text(encoding="utf-8"))

    # Unknown rule ID
    bad = json.loads(json.dumps(orig_norm))
    bad["rules_audit"].append({"rule_id": "UNLISTED_RULE_XYZ", "affected_rows": 1})
    norm_path.write_text(json.dumps(bad), encoding="utf-8")
    l1 = build_provenance_ledger(outputs_dir=out_dir, input_dir=data_dir, clean_db_path=clean_db)
    assert l1["pipeline_integrity"]["overall_status"] == "FAILED"
    assert l1["pipeline_integrity"]["failed_stage"] == "normalization"
    assert l1["pipeline_integrity"]["safe_error_category"] == "MALFORMED_STAGE_REPORT"

    # Duplicate rule ID
    dup = json.loads(json.dumps(orig_norm))
    dup["rules_audit"].append(dict(dup["rules_audit"][0]))
    norm_path.write_text(json.dumps(dup), encoding="utf-8")
    l2 = build_provenance_ledger(outputs_dir=out_dir, input_dir=data_dir, clean_db_path=clean_db)
    assert l2["pipeline_integrity"]["overall_status"] == "FAILED"
    assert l2["pipeline_integrity"]["safe_error_category"] == "MALFORMED_STAGE_REPORT"

    # Boolean affected_rows
    bad_cnt = json.loads(json.dumps(orig_norm))
    bad_cnt["rules_audit"][0]["affected_rows"] = True
    norm_path.write_text(json.dumps(bad_cnt), encoding="utf-8")
    l3 = build_provenance_ledger(outputs_dir=out_dir, input_dir=data_dir, clean_db_path=clean_db)
    assert l3["pipeline_integrity"]["overall_status"] == "FAILED"
    assert l3["pipeline_integrity"]["safe_error_category"] == "MALFORMED_STAGE_REPORT"


# --- Independent Audit Item 5: Artifact filename privacy ---
def test_identifying_artifact_filename_never_leaks_into_ledger(tmp_path: Path) -> None:
    data_dir = _make_synth_cohort(tmp_path / "data", patient_count=12)
    out_dir, clean_db = _run_synth_stages(tmp_path, data_dir)
    pii_db_name = "john_doe_ssn_123-45-6789.duckdb"
    pii_db_path = tmp_path / pii_db_name
    pii_db_path.write_bytes(clean_db.read_bytes())

    ledger = build_provenance_ledger(outputs_dir=out_dir, input_dir=data_dir, clean_db_path=pii_db_path)
    assert ledger["pipeline_integrity"]["overall_status"] == "SUCCESS"
    assert list(ledger["pipeline_integrity"]["output_artifact_fingerprints_sha256"].keys()) == [
        CLEAN_DB_ARTIFACT_LABEL
    ]
    blob = json.dumps(ledger)
    assert pii_db_name not in blob
    assert "john_doe" not in blob
    assert "123-45-6789" not in blob

    # Validator rejects arbitrary filename key even if regex-safe.
    bad_label = json.loads(json.dumps(ledger))
    digest = bad_label["pipeline_integrity"]["output_artifact_fingerprints_sha256"].pop(CLEAN_DB_ARTIFACT_LABEL)
    bad_label["pipeline_integrity"]["output_artifact_fingerprints_sha256"]["patient_alice.duckdb"] = digest
    with pytest.raises(ProvenanceValidationError, match="Unexpected output artifact label"):
        validate_ledger(bad_label)


# --- Independent Audit Item 6: Strict UTC-only timestamp validation ---
@pytest.mark.parametrize(
    ("timestamp", "should_pass"),
    [
        ("2026-12-28T03:00:00+00:00", True),
        ("2026-12-28T03:00:00Z", True),
        ("2026-12-28T08:30:00+05:30", False),
        ("2026-12-27T22:00:00-05:00", False),
        ("2026-12-28T03:00:00", False),
    ],
)
def test_validate_ledger_requires_strict_utc_timestamp(
    tmp_path: Path,
    timestamp: str,
    should_pass: bool,
) -> None:
    data_dir = _make_synth_cohort(tmp_path / "data", patient_count=12)
    out_dir, clean_db = _run_synth_stages(tmp_path, data_dir)
    base = build_provenance_ledger(outputs_dir=out_dir, input_dir=data_dir, clean_db_path=clean_db)
    cand = json.loads(json.dumps(base))
    cand["run_metadata"]["generated_at_utc"] = timestamp
    if should_pass:
        validate_ledger(cand)
    else:
        with pytest.raises(ProvenanceValidationError, match="UTC ISO-8601"):
            validate_ledger(cand)


# --- v1.3.0: Privacy table_reconciliation preserved & independently validated ---
def test_privacy_table_reconciliation_preserved_and_tampering_rejected(tmp_path: Path) -> None:
    data_dir = _make_synth_cohort(tmp_path / "data", patient_count=12)
    out_dir, clean_db = _run_synth_stages(tmp_path, data_dir)
    base = build_provenance_ledger(outputs_dir=out_dir, input_dir=data_dir, clean_db_path=clean_db)
    assert base["pipeline_integrity"]["ledger_schema_version"] == "1.3.0"

    rec = base["privacy"]["table_reconciliation"]
    assert len(rec) == 4
    expected_keys = {"norm_table", "norm_rows", "clean_rows", "matched"}
    assert [r["norm_table"] for r in rec] == [
        "norm_patients",
        "norm_conditions",
        "norm_medications",
        "norm_observations",
    ]
    for entry in rec:
        assert set(entry.keys()) == expected_keys
        assert entry["matched"] is True
        assert entry["norm_rows"] == entry["clean_rows"]

    # 1. Remove a reconciliation record
    c = json.loads(json.dumps(base))
    c["privacy"]["table_reconciliation"].pop()
    with pytest.raises(ProvenanceValidationError, match="exactly 4 records"):
        validate_ledger(c)

    # 2. Duplicate a table
    c = json.loads(json.dumps(base))
    c["privacy"]["table_reconciliation"][-1] = json.loads(
        json.dumps(c["privacy"]["table_reconciliation"][0])
    )
    with pytest.raises(ProvenanceValidationError, match="Invalid or duplicate norm_table"):
        validate_ledger(c)

    # 3. Insert an unknown table
    c = json.loads(json.dumps(base))
    c["privacy"]["table_reconciliation"][-1]["norm_table"] = "norm_unknown"
    with pytest.raises(ProvenanceValidationError, match="Invalid or duplicate norm_table"):
        validate_ledger(c)

    # 4. Change norm_rows (both mismatch vs clean_rows and vs normalization rows_out)
    c = json.loads(json.dumps(base))
    c["privacy"]["table_reconciliation"][1]["norm_rows"] += 1
    with pytest.raises(ProvenanceValidationError, match="contradicts row counts"):
        validate_ledger(c)

    c = json.loads(json.dumps(base))
    c["privacy"]["table_reconciliation"][1]["norm_rows"] += 1
    c["privacy"]["table_reconciliation"][1]["clean_rows"] += 1
    with pytest.raises(ProvenanceValidationError, match="must match normalization rows_out"):
        validate_ledger(c)

    # 5. Change clean_rows
    c = json.loads(json.dumps(base))
    c["privacy"]["table_reconciliation"][2]["clean_rows"] -= 1
    with pytest.raises(ProvenanceValidationError, match="contradicts row counts"):
        validate_ledger(c)

    # 6. Set matched to False
    c = json.loads(json.dumps(base))
    c["privacy"]["table_reconciliation"][3]["matched"] = False
    with pytest.raises(ProvenanceValidationError, match="matched=True"):
        validate_ledger(c)

    # 7. Change patient table count (mismatch against patients_pseudonymized)
    c = json.loads(json.dumps(base))
    c["privacy"]["table_reconciliation"][0]["clean_rows"] = 99
    c["privacy"]["table_reconciliation"][0]["norm_rows"] = 99
    with pytest.raises(ProvenanceValidationError):
        validate_ledger(c)

    # Extra unsafe key (e.g., columns_removed) rejected
    c = json.loads(json.dumps(base))
    c["privacy"]["table_reconciliation"][0]["columns_removed"] = ["ssn"]
    with pytest.raises(ProvenanceValidationError, match="keys mismatch"):
        validate_ledger(c)

    # Non-boolean matched & bool row count rejected
    c = json.loads(json.dumps(base))
    c["privacy"]["table_reconciliation"][0]["matched"] = "true"
    with pytest.raises(ProvenanceValidationError, match="must be boolean"):
        validate_ledger(c)

    c = json.loads(json.dumps(base))
    c["privacy"]["table_reconciliation"][0]["norm_rows"] = True
    with pytest.raises(ProvenanceValidationError, match="non-negative integers"):
        validate_ledger(c)
