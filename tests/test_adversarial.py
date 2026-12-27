"""Phase 6: Comprehensive Adversarial Bad-Input & Resilience Test Suite.

Covers all six required categories using synthetic, deterministic temporary fixtures:
  A. Malformed CSV inputs
  B. Invalid clinical data
  C. Duplicate and referential-integrity attacks
  D. Privacy and identifier attacks
  E. API adversarial inputs
  F. Pipeline failure and recovery

Never touches real clinical CSVs, real DuckDB databases, or real secret keys.
"""

from __future__ import annotations

import csv
import datetime as dt
import json
import re
from pathlib import Path

import duckdb
import pytest
from fastapi.testclient import TestClient

from clintrace.api import create_app
from clintrace.config import PROJECT_ROOT, TABLE_SCHEMA_MAP
from clintrace.ingestion import SchemaValidationError, run_ingestion
from clintrace.normalization import run_normalization
from clintrace.privacy import (
    FORBIDDEN_COLUMN_NAMES,
    PSEUDO_KEY_ENV_VAR,
    load_or_create_secret_key,
    pseudonymize_patient_id,
    run_privacy_engine,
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


def _patient_row(
    pid: str,
    *,
    birth: str = "1985-04-12",
    death: str = "",
    ssn: str = "999-01-0001",
    first: str = "SynthFirst",
    last: str = "SynthLast",
    address: str = "100 Fake St",
    drivers: str = "DRV999",
    passport: str = "PSP999",
    email_or_note: str | None = None,
) -> list[str]:
    row = [
        pid, birth, death, ssn, drivers, passport, "Mx.", first, last, "", "",
        "S", "white", "nonhispanic", "F", "TestCity MA US", address, "TestCity",
        "Massachusetts", "Suffolk County", "02101", "42.36", "-71.05", "500.0", "250.0",
    ]
    if email_or_note is not None:
        row.append(email_or_note)
    return row


def _make_base_dataset(
    base_dir: Path,
    *,
    patients: list[list[str]] | None = None,
    conditions: list[list[str]] | None = None,
    medications: list[list[str]] | None = None,
    observations: list[list[str]] | None = None,
) -> Path:
    base_dir.mkdir(parents=True, exist_ok=True)
    _write_csv(
        base_dir / "patients.csv",
        PAT_COLS,
        patients if patients is not None else [_patient_row("p1")],
    )
    _write_csv(
        base_dir / "conditions.csv",
        COND_COLS,
        conditions if conditions is not None else [["2020-01-01", "", "p1", "enc1", "44054006", "Diabetes"]],
    )
    _write_csv(
        base_dir / "medications.csv",
        MED_COLS,
        medications
        if medications is not None
        else [[
            "2020-02-01T10:00:00Z", "2020-03-01T10:00:00Z", "p1", "pay1", "enc1",
            "860975", "24 HR Metformin hydrochloride 500 MG Extended Release Oral Tablet",
            "10.0", "5.0", "1", "10.0", "44054006", "Diabetes",
        ]],
    )
    _write_csv(
        base_dir / "observations.csv",
        OBS_COLS,
        observations
        if observations is not None
        else [["2020-04-01T12:00:00Z", "p1", "enc2", "4548-4", "HbA1c", "6.8", "%", "numeric"]],
    )
    return base_dir


def _run_full_synth_pipeline(
    tmp_path: Path,
    data_dir: Path,
    *,
    key_hex: str = "12" * 32,
) -> tuple[Path, Path, Path]:
    stg_db = tmp_path / "stg.duckdb"
    clean_db = tmp_path / "clean.duckdb"
    key_file = tmp_path / "secrets" / "pseudonym.key"
    key_file.parent.mkdir(parents=True, exist_ok=True)
    key_file.write_text(key_hex + "\n", encoding="utf-8")

    run_ingestion(data_dir, stg_db, tmp_path / "ing.json")
    run_normalization(stg_db, tmp_path / "norm.json")
    run_privacy_engine(stg_db, clean_db, key_path=key_file, report_path=tmp_path / "priv.json")
    return stg_db, clean_db, key_file


# =============================================================================
# CATEGORY A: Malformed CSV Inputs
# =============================================================================


def test_a01_empty_csv_file_rejected(tmp_path: Path) -> None:
    d = _make_base_dataset(tmp_path / "data")
    (d / "observations.csv").write_text("", encoding="utf-8")
    db = tmp_path / "stg.duckdb"
    with pytest.raises(SchemaValidationError, match="empty"):
        run_ingestion(d, db)
    assert not db.exists()


def test_a02_header_only_csv_succeeds_zero_rows(tmp_path: Path) -> None:
    d = _make_base_dataset(tmp_path / "data", conditions=[], medications=[], observations=[])
    report = run_ingestion(d, tmp_path / "stg.duckdb")
    assert report.status == "SUCCESS"
    by_t = {t.table_name: t for t in report.tables}
    assert by_t["patients"].rows_accepted == 1
    assert by_t["conditions"].rows_read == 0
    assert by_t["medications"].rows_read == 0
    assert by_t["observations"].rows_read == 0
    assert report.all_conservation_checks_passed is True


def test_a03_duplicate_and_blank_column_headers_rejected(tmp_path: Path) -> None:
    d = _make_base_dataset(tmp_path / "data")
    bad_dup_header = [*OBS_COLS[:-1], "CODE"]
    _write_csv(d / "observations.csv", bad_dup_header, [["2020-01-01", "p1", "e1", "c1", "d1", "5", "%", "numeric"]])
    with pytest.raises(SchemaValidationError, match="Duplicate column"):
        run_ingestion(d, tmp_path / "stg1.duckdb")

    bad_blank_header = [*OBS_COLS, ""]
    _write_csv(d / "observations.csv", bad_blank_header, [])
    with pytest.raises(SchemaValidationError, match="Blank column"):
        run_ingestion(d, tmp_path / "stg2.duckdb")


def test_a04_extra_unexpected_column_tracked_without_corruption(tmp_path: Path) -> None:
    d = _make_base_dataset(tmp_path / "data")
    ext_cols = [*PAT_COLS, "EXTRA_NOTES"]
    _write_csv(d / "patients.csv", ext_cols, [_patient_row("p1", email_or_note="secret@example.com")])
    stg_db = tmp_path / "stg.duckdb"
    report = run_ingestion(d, stg_db)
    assert report.status == "SUCCESS"
    pat_stats = next(t for t in report.tables if t.table_name == "patients")
    assert pat_stats.extra_columns == ["EXTRA_NOTES"]
    # Privacy minimization must drop the extra column automatically!
    run_normalization(stg_db)
    clean_db = tmp_path / "clean.duckdb"
    key_file = tmp_path / "key.txt"
    key_file.write_text("aa" * 32, encoding="utf-8")
    priv = run_privacy_engine(stg_db, clean_db, key_path=key_file, report_path=tmp_path / "priv.json")
    assert priv.schema_leakage_passed is True
    assert "secret@example.com" not in (tmp_path / "priv.json").read_text(encoding="utf-8")


def test_a05_quoted_commas_newlines_escaped_quotes_and_long_text(tmp_path: Path) -> None:
    long_desc = "LongCondition " + ("A" * 5000)
    special_desc = 'Diabetes, "Type 2"\nSecondary line'
    d = _make_base_dataset(
        tmp_path / "data",
        conditions=[
            ["2020-01-01", "", "p1", "enc1", "44054006", special_desc],
            ["2020-01-02", "", "p1", "enc2", "99999", long_desc],
        ],
    )
    stg_db = tmp_path / "stg.duckdb"
    report = run_ingestion(d, stg_db)
    assert report.status == "SUCCESS"
    assert report.all_conservation_checks_passed is True
    con = duckdb.connect(str(stg_db), read_only=True)
    try:
        descs = [r[0] for r in con.execute("SELECT DESCRIPTION FROM stg_conditions ORDER BY _source_row_num").fetchall()]
        assert descs[0] == special_desc
        assert descs[1] == long_desc
    finally:
        con.close()


def test_a06_blank_row_and_malformed_quoting_handled_without_silent_loss(tmp_path: Path) -> None:
    d = _make_base_dataset(tmp_path / "data")
    raw_obs = (
        ",".join(OBS_COLS) + "\n"
        "2020-04-01T12:00:00Z,p1,enc1,4548-4,HbA1c,6.5,%,numeric\n"
        "\n"  # blank line
        '2020-04-02T12:00:00Z,p1,enc2,4548-4,"Unclosed quote HbA1c,6.9,%,numeric\n'
    )
    (d / "observations.csv").write_text(raw_obs, encoding="utf-8")
    report = run_ingestion(d, tmp_path / "stg.duckdb")
    obs = next(t for t in report.tables if t.table_name == "observations")
    assert obs.rows_read == obs.rows_accepted + obs.rows_rejected
    assert obs.rows_accepted == 1
    assert obs.malformed_rows >= 1


def test_a07_wrong_delimiter_rejected(tmp_path: Path) -> None:
    d = _make_base_dataset(tmp_path / "data")
    (d / "conditions.csv").write_text(";".join(COND_COLS) + "\n2020-01-01;;p1;e1;44054006;Diabetes\n", encoding="utf-8")
    with pytest.raises(SchemaValidationError):
        run_ingestion(d, tmp_path / "stg.duckdb")


def test_a08_invalid_utf8_encoding_fails_safely(tmp_path: Path) -> None:
    d = _make_base_dataset(tmp_path / "data")
    # Invalid UTF-8 byte sequence inside the CSV HEADER itself -> fail safely with SchemaValidationError.
    (d / "conditions.csv").write_bytes(
        b"START,STOP,PAT\xff\xfeIENT,ENCOUNTER,CODE,DESCRIPTION\n"
        b"2020-01-01,,p1,enc1,44054006,Diabetes\n"
    )
    db = tmp_path / "stg.duckdb"
    with pytest.raises(SchemaValidationError, match="UTF-8|encoding"):
        run_ingestion(d, db)
    assert not db.exists()


def test_a08b_invalid_utf8_mid_file_accounted_with_rejection_record(tmp_path: Path) -> None:
    d = _make_base_dataset(tmp_path / "data")
    # Valid header, 2 valid distinct rows, 1 invalid UTF-8 row, 1 valid trailing distinct row.
    (d / "conditions.csv").write_bytes(
        (",".join(COND_COLS) + "\n").encode("utf-8")
        + b"2020-01-01,,p1,e1,44054006,ConditionOne\n"
        + b"2020-01-02,,p1,e2,44054006,ConditionTwo\n"
        + b"2020-01-03,,p1,e3,44054006,Diab\xff\xfeetesBadRow\n"
        + b"2020-01-04,,p1,e4,44054006,ConditionFour\n"
    )
    db = tmp_path / "stg.duckdb"
    report = run_ingestion(d, db)
    assert report.status == "SUCCESS"
    assert report.all_conservation_checks_passed is True

    cond = next(t for t in report.tables if t.table_name == "conditions")
    assert cond.rows_read == 4
    assert cond.rows_accepted == 3
    assert cond.rows_rejected == 1
    assert cond.malformed_rows == 1
    assert cond.rows_read == cond.rows_accepted + cond.rows_rejected

    con = duckdb.connect(str(db), read_only=True)
    try:
        rej_rows = con.execute(
            "SELECT table_name, source_row_num, rejection_reason, record_fingerprint, details "
            "FROM ingestion_rejections WHERE table_name = 'conditions'"
        ).fetchall()
        assert len(rej_rows) == 1
        assert rej_rows[0][0] == "conditions"
        assert rej_rows[0][2] == "MALFORMED_ROW"
        assert rej_rows[0][3] != ""
        assert rej_rows[0][4] != ""
        assert "Diab" not in rej_rows[0][4]

        accepted = [
            r[0] for r in con.execute("SELECT DESCRIPTION FROM stg_conditions ORDER BY _source_row_num").fetchall()
        ]
        assert accepted == ["ConditionOne", "ConditionTwo", "ConditionFour"]
    finally:
        con.close()


def test_a09_unexpected_types_and_missing_required_fields_accounted(tmp_path: Path) -> None:
    d = _make_base_dataset(
        tmp_path / "data",
        patients=[_patient_row("p1", birth="not-a-date")],
        observations=[
            ["2020-04-01T12:00:00Z", "p1", "enc1", "4548-4", "HbA1c", "HIGH_TEXT", "%", "numeric"],
        ],
    )
    stg_db = tmp_path / "stg.duckdb"
    ing = run_ingestion(d, stg_db)
    assert ing.status == "SUCCESS"
    norm = run_normalization(stg_db)
    assert norm.status == "SUCCESS"
    assert norm.all_conservation_checks_passed is True
    by_t = {t.table_name: t for t in norm.tables}
    assert by_t["patients"].rejection_counts["INVALID_DATE"] == 1
    assert by_t["observations"].rows_out == 0
    assert by_t["observations"].rejection_counts["UNKNOWN_PATIENT_REFERENCE"] == 1


# =============================================================================
# CATEGORY B: Invalid Clinical Data
# =============================================================================


@pytest.mark.parametrize(
    "bad_date",
    ["2021-02-29", "2021-02-30", "2020-13-01", "2020-00-10", "2020-04-31", "01/02/2020", "2020-5-1", "yesterday"],
)
def test_b01_impossible_and_invalid_dates_rejected(tmp_path: Path, bad_date: str) -> None:
    d = _make_base_dataset(
        tmp_path / "data",
        observations=[[bad_date, "p1", "enc1", "4548-4", "HbA1c", "6.4", "%", "numeric"]],
    )
    stg_db = tmp_path / "stg.duckdb"
    run_ingestion(d, stg_db)
    norm = run_normalization(stg_db)
    obs = next(t for t in norm.tables if t.table_name == "observations")
    assert obs.rows_out == 0
    assert obs.rejection_counts["INVALID_DATE"] == 1
    assert obs.conservation_check_passed is True


def test_b02_stop_before_start_medication_preserved_safely(tmp_path: Path) -> None:
    d = _make_base_dataset(
        tmp_path / "data",
        medications=[[
            "2020-06-15T10:00:00Z", "2020-06-10T10:00:00Z", "p1", "pay1", "enc1",
            "860975", "24 HR Metformin hydrochloride 500 MG Extended Release Oral Tablet",
            "10.0", "0.0", "1", "10.0", "44054006", "Diabetes",
        ]],
    )
    stg_db = tmp_path / "stg.duckdb"
    run_ingestion(d, stg_db)
    norm = run_normalization(stg_db)
    med = next(t for t in norm.tables if t.table_name == "medications")
    assert med.rows_in == 1 and med.rows_out == 1 and med.rows_rejected == 0
    assert med.transformation_counts["MED_STOP_BEFORE_START_NULLED"] == 1
    con = duckdb.connect(str(stg_db), read_only=True)
    try:
        row = con.execute("SELECT start_date, stop_date, stop_date_invalidated, duration_days FROM norm_medications").fetchone()
        assert row == (dt.date(2020, 6, 15), None, True, None)
    finally:
        con.close()


def test_b03_wrong_units_non_numeric_nan_inf_and_mixed_units(tmp_path: Path) -> None:
    d = _make_base_dataset(
        tmp_path / "data",
        observations=[
            # Wrong HbA1c units -> rejected
            ["2020-04-01T10:00:00Z", "p1", "e1", "4548-4", "HbA1c", "42", "mmol/mol", "numeric"],
            ["2020-04-02T10:00:00Z", "p1", "e2", "4548-4", "HbA1c", "150", "mg/dL", "numeric"],
            ["2020-04-03T10:00:00Z", "p1", "e3", "4548-4", "HbA1c", "6.5", "", "numeric"],
            # Non-numeric / NaN / Inf -> rejected
            ["2020-04-04T10:00:00Z", "p1", "e4", "4548-4", "HbA1c", "N/A", "%", "numeric"],
            ["2020-04-05T10:00:00Z", "p1", "e5", "4548-4", "HbA1c", "NaN", "%", "numeric"],
            ["2020-04-06T10:00:00Z", "p1", "e6", "4548-4", "HbA1c", "inf", "%", "numeric"],
            ["2020-04-07T10:00:00Z", "p1", "e7", "4548-4", "HbA1c", "-Infinity", "%", "numeric"],
            # Globulin & eGFR mixed units -> preserved, flagged, excluded from combined agg
            ["2020-04-08T10:00:00Z", "p1", "e8", "10834-0", "Globulin", "2.7", "g/L", "numeric"],
            ["2020-04-09T10:00:00Z", "p1", "e9", "10834-0", "Globulin", "3.4", "g/dL", "numeric"],
            ["2020-04-10T10:00:00Z", "p1", "e10", "33914-3", "eGFR", "25.0", "mL/min/{1.73_m2}", "numeric"],
            ["2020-04-11T10:00:00Z", "p1", "e11", "33914-3", "eGFR", "75.0", "mL/min", "numeric"],
            # Literal "null" unit & huge/negative numeric values (documented, preserved unless rule forbids)
            ["2020-04-12T10:00:00Z", "p1", "e12", "99999-9", "", "1e12", "null", "numeric"],
            ["2020-04-13T10:00:00Z", "p1", "e13", "38265-5", "DXA T-score", "-2.5", "{T-score}", "numeric"],
        ],
    )
    stg_db = tmp_path / "stg.duckdb"
    run_ingestion(d, stg_db)
    norm = run_normalization(stg_db)
    obs = next(t for t in norm.tables if t.table_name == "observations")
    assert obs.conservation_check_passed is True
    assert obs.rejection_counts["UNEXPECTED_LAB_UNIT"] == 3
    assert obs.rejection_counts["NON_NUMERIC_LAB_VALUE"] == 4
    assert obs.rows_out == 6

    con = duckdb.connect(str(stg_db), read_only=True)
    try:
        flags = dict(
            con.execute(
                "SELECT code, bool_or(include_in_combined_unit_agg) FROM norm_observations "
                "WHERE code IN ('10834-0', '33914-3') GROUP BY code"
            ).fetchall()
        )
        assert flags == {"10834-0": False, "33914-3": False}
    finally:
        con.close()


def test_b04_unknown_diagnosis_medication_and_observation_codes_preserved(tmp_path: Path) -> None:
    d = _make_base_dataset(
        tmp_path / "data",
        conditions=[["2020-01-01", "", "p1", "e1", "INVALID_SNOMED", "Unknown Dx"]],
        medications=[[
            "2020-02-01T00:00:00Z", "", "p1", "pay1", "e1", "INVALID_RX",
            "BrandOnlyX [UnknownBrand]", "1", "0", "1", "1", "", "",
        ]],
        observations=[["2020-03-01T00:00:00Z", "p1", "e1", "INVALID_LOINC", "Custom Test", "12.3", "foo/bar", "numeric"]],
    )
    stg_db = tmp_path / "stg.duckdb"
    run_ingestion(d, stg_db)
    norm = run_normalization(stg_db)
    assert norm.status == "SUCCESS"
    assert norm.total_rows_rejected == 0
    con = duckdb.connect(str(stg_db), read_only=True)
    try:
        med = con.execute("SELECT generic_name, mapping_method FROM norm_medications").fetchone()
        assert med == (None, "AMBIGUOUS_BRAND_ONLY")
    finally:
        con.close()


# =============================================================================
# CATEGORY C: Duplicate & Referential-Integrity Attacks
# =============================================================================


def test_c01_orphans_duplicates_and_conflicting_patient_ids_accounted(tmp_path: Path) -> None:
    d = _make_base_dataset(
        tmp_path / "data",
        patients=[
            _patient_row("p1", first="Original"),
            _patient_row("p1", first="Original"),      # exact duplicate
            _patient_row("p1", first="Conflicting"),   # conflicting duplicate patient Id
            _patient_row("", first="MissingId"),       # missing Id
        ],
        conditions=[
            ["2020-01-01", "", "p1", "e1", "44054006", "Diabetes"],
            ["2020-01-01", "", "p-ORPHAN", "e2", "44054006", "Diabetes"],
        ],
        medications=[
            ["2020-02-01T00:00:00Z", "", "p1", "pay1", "e1", "860975", "Metformin", "5", "0", "1", "5", "", ""],
            ["2020-02-01T00:00:00Z", "", "p1", "pay2", "e1", "860975", "Metformin", "7", "2", "1", "7", "", ""],  # diff payer -> preserved & flagged
            ["2020-02-01T00:00:00Z", "", "p-ORPHAN", "pay1", "e2", "860975", "Metformin", "5", "0", "1", "5", "", ""],
        ],
        observations=[
            ["2020-03-01T00:00:00Z", "p1", "e1", "4548-4", "HbA1c", "6.5", "%", "numeric"],
            ["2020-03-01T00:00:00Z", "p1", "e1", "4548-4", "HbA1c", "6.5", "%", "numeric"],  # exact dup -> rejected
            ["2020-03-01T00:00:00Z", "p1", "e2", "4548-4", "HbA1c", "6.5", "%", "numeric"],  # diff encounter -> preserved & flagged
            ["2020-03-01T00:00:00Z", "p-ORPHAN", "e3", "4548-4", "HbA1c", "6.5", "%", "numeric"],  # orphan -> rejected
        ],
    )
    report = run_ingestion(d, tmp_path / "stg.duckdb")
    assert report.all_conservation_checks_passed is True
    by_t = {t.table_name: t for t in report.tables}
    assert (by_t["patients"].rows_read, by_t["patients"].rows_accepted, by_t["patients"].rows_rejected) == (4, 1, 3)
    assert by_t["patients"].exact_duplicates_removed == 1
    assert by_t["patients"].duplicate_patient_id_rows == 1
    assert by_t["patients"].missing_patient_id_rows == 1

    assert (by_t["conditions"].rows_read, by_t["conditions"].rows_accepted, by_t["conditions"].unknown_patient_rows) == (2, 1, 1)
    assert (by_t["medications"].rows_read, by_t["medications"].rows_accepted, by_t["medications"].unknown_patient_rows) == (3, 2, 1)
    assert by_t["medications"].anomaly_counts["MED_SEMANTIC_DUPLICATE_VARIANT"] == 1
    assert (by_t["observations"].rows_read, by_t["observations"].rows_accepted, by_t["observations"].rows_rejected) == (4, 2, 2)
    assert by_t["observations"].exact_duplicates_removed == 1
    assert by_t["observations"].unknown_patient_rows == 1
    assert by_t["observations"].anomaly_counts["OBS_SEMANTIC_DUPLICATE_VARIANT"] == 1


# =============================================================================
# CATEGORY D: Privacy and Identifier Attacks
# =============================================================================


def test_d01_comprehensive_pii_and_secret_non_leakage_across_all_outputs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    secret_hex = "fe" * 32
    sensitive_tokens = [
        "SuperSecretFirst", "SuperSecretLast", "123-45-6789", "DL-99887766", "PASS-XYZ999",
        "patient.secret@example.org", "555-019-9999", "742 Evergreen Terrace",
        "UUID-PAT-ADV-001", "UUID-ENC-ADV-001", "UUID-PAYER-ADV-001",
        "Private free-text clinical note 9876",
    ]
    patients = [
        _patient_row(
            f"UUID-PAT-ADV-{i:03d}",
            ssn=f"123-45-{6788 + i}",
            first="SuperSecretFirst",
            last="SuperSecretLast",
            address="742 Evergreen Terrace",
            drivers="DL-99887766",
            passport="PASS-XYZ999",
            email_or_note="patient.secret@example.org | 555-019-9999",
        )
        for i in range(1, 13)
    ]
    d = tmp_path / "pii_data"
    d.mkdir()
    _write_csv(d / "patients.csv", [*PAT_COLS, "CONTACT_INFO"], patients)
    _write_csv(
        d / "conditions.csv",
        COND_COLS,
        [["2020-01-01", "", f"UUID-PAT-ADV-{i:03d}", f"UUID-ENC-ADV-{i:03d}", "44054006", "Diabetes"] for i in range(1, 13)],
    )
    _write_csv(
        d / "medications.csv",
        MED_COLS,
        [[
            "2020-02-01T10:00:00Z", "", f"UUID-PAT-ADV-{i:03d}", f"UUID-PAYER-ADV-{i:03d}",
            f"UUID-ENC-ADV-{i:03d}", "860975", "24 HR Metformin hydrochloride 500 MG Extended Release Oral Tablet",
            "10", "0", "1", "10", "44054006", "Diabetes",
        ] for i in range(1, 13)],
    )
    _write_csv(
        d / "observations.csv",
        OBS_COLS,
        [
            ["2020-03-01T10:00:00Z", f"UUID-PAT-ADV-{i:03d}", f"UUID-ENC-ADV-{i:03d}", "4548-4", "HbA1c", "6.8", "%", "numeric"]
            for i in range(1, 13)
        ] + [
            ["2020-03-02T10:00:00Z", "UUID-PAT-ADV-001", "UUID-ENC-ADV-001", "29303009", "ECG", "Private free-text clinical note 9876", "", "text"],
        ],
    )

    stg_db, clean_db, _ = _run_full_synth_pipeline(tmp_path, d, key_hex=secret_hex)
    research_rep = tmp_path / "research.json"
    run_research_query(clean_db, research_rep)

    # Check API responses + all JSON reports
    monkeypatch.delenv(PSEUDO_KEY_ENV_VAR, raising=False)
    client = TestClient(create_app(db_path=clean_db, min_cohort_size=10))
    api_blobs = [
        json.dumps(client.get(ep).json())
        for ep in ("/health", "/privacy/policy", "/research/metformin-hba1c", "/aggregate/diagnoses", "/aggregate/medications", "/aggregate/labs")
    ]
    report_blobs = [
        (tmp_path / name).read_text(encoding="utf-8")
        for name in ("ing.json", "norm.json", "priv.json", "research.json")
    ]
    combined = "\n".join(api_blobs + report_blobs)

    for token in (*sensitive_tokens, secret_hex, secret_hex[:16]):
        assert token not in combined
    assert "PT_" not in "\n".join(api_blobs)
    # privacy_report.json documents format literal "PT_<32hex>", never an actual pseudonym.
    assert re.search(r"PT_[0-9a-f]{32}", combined) is None

    # Confirm forbidden identifying columns (including compound names) are absent,
    # no reversible mapping table exists, and NO string cell in ANY VARCHAR column
    # of all four clean tables contains sensitive tokens.
    con = duckdb.connect(str(clean_db), read_only=True)
    try:
        tables = {r[0] for r in con.execute("SELECT table_name FROM information_schema.tables").fetchall()}
        assert not any("map" in t.lower() or "raw" in t.lower() or "stg" in t.lower() for t in tables)

        clean_table_names = ("clean_patients", "clean_conditions", "clean_medications", "clean_observations")
        for tbl in clean_table_names:
            assert tbl in tables
            schema_info = con.execute(f'DESCRIBE "{tbl}"').fetchall()
            leaked_cols = sorted(r[0] for r in schema_info if _is_forbidden_column_name(r[0]))
            assert leaked_cols == [], f"Forbidden columns present in {tbl}: {leaked_cols}"

            varchar_cols = [r[0] for r in schema_info if "VARCHAR" in r[1].upper()]
            for col in varchar_cols:
                values = [
                    str(r[0])
                    for r in con.execute(f'SELECT DISTINCT "{col}" FROM "{tbl}" WHERE "{col}" IS NOT NULL').fetchall()
                ]
                joined_vals = "\n".join(values)
                for token in (*sensitive_tokens, secret_hex, secret_hex[:16]):
                    assert token not in joined_vals, f"Sensitive token leaked in {tbl}.{col}"
    finally:
        con.close()


_ALLOWED_SAFE_COLUMNS: frozenset[str] = frozenset(
    {
        "patient_pseudo_id",
        "generic_name",
    }
)

_FORBIDDEN_COLUMN_TOKENS: frozenset[str] = frozenset(
    {
        "id",
        "identifier",
        "identifiers",
        "ssn",
        "mrn",
        "passport",
        "driver",
        "drivers",
        "license",
        "licence",
        "name",
        "fullname",
        "firstname",
        "lastname",
        "surname",
        "maiden",
        "email",
        "phone",
        "telephone",
        "mobile",
        "contact",
        "address",
        "street",
        "zip",
        "zipcode",
        "lat",
        "lon",
        "latitude",
        "longitude",
        "birth",
        "birthdate",
        "dob",
        "death",
        "deathdate",
        "birthplace",
        "encounter",
        "payer",
    }
)


def _normalize_column_name(column_name: str) -> str:
    """Normalize snake_case, camelCase, hyphenated, and spaced column names."""
    spaced = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", column_name.strip())
    normalized = re.sub(r"[^a-z0-9]+", "_", spaced.lower()).strip("_")
    return normalized


def _is_forbidden_column_name(column_name: str) -> bool:
    """Detect direct and compound identifying column names while allowing safe fields."""
    norm = _normalize_column_name(column_name)
    if norm in _ALLOWED_SAFE_COLUMNS:
        return False
    if norm in FORBIDDEN_COLUMN_NAMES:
        return True
    tokens = set(norm.split("_"))
    return bool(tokens & _FORBIDDEN_COLUMN_TOKENS)


@pytest.mark.parametrize(
    "forbidden_col",
    [
        "patient_ssn",
        "full_name",
        "original_encounter_id",
        "patient_email",
        "driver_license_number",
        "patient_birth_date",
        "payer_identifier",
        "PatientBirthDate",
        "Contact-Phone",
        "raw_patient_id",
        "home_address_line1",
        "user_passport_no",
        "death_date_raw",
        "mrn",
        "contact_info",
    ],
)
def test_d02_forbidden_column_detector_catches_compound_names(forbidden_col: str) -> None:
    assert _is_forbidden_column_name(forbidden_col) is True


@pytest.mark.parametrize(
    "allowed_col",
    [
        "patient_pseudo_id",
        "age_at_first_metformin",
        "generic_name",
        "start_date",
        "stop_date",
        "stop_date_invalidated",
        "duration_days",
        "diagnosis_code",
        "diagnosis_description",
        "medication_code",
        "mapping_method",
        "is_semantic_dup_variant",
        "obs_date",
        "observation_code",
        "description",
        "obs_type",
        "numeric_value",
        "normalized_unit",
        "unit_quality_flag",
        "include_in_combined_unit_agg",
    ],
)
def test_d02_forbidden_column_detector_allows_safe_clean_columns(allowed_col: str) -> None:
    assert _is_forbidden_column_name(allowed_col) is False


# =============================================================================
# CATEGORY E: API Adversarial Inputs
# =============================================================================


@pytest.mark.parametrize(
    "endpoint,params",
    [
        ("/aggregate/diagnoses", {"code": "' OR '1'='1"}),
        ("/aggregate/diagnoses", {"search": "%'; DROP TABLE clean_conditions; --"}),
        ("/aggregate/medications", {"generic_name": "metformin' UNION SELECT patient_pseudo_id FROM clean_patients --"}),
        ("/aggregate/labs", {"code": "4548-4\" OR 1=1--"}),
        ("/aggregate/diagnoses", {"code": "   "}),
        ("/aggregate/medications", {"search": ""}),
        ("/aggregate/diagnoses", {"unexpected_param": "ignored_safely"}),
    ],
)
def test_e01_api_sql_injection_whitespace_and_extra_params(tmp_path: Path, endpoint: str, params: dict) -> None:
    d = _make_base_dataset(tmp_path / "data")
    _, clean_db, _ = _run_full_synth_pipeline(tmp_path, d)
    client = TestClient(create_app(db_path=clean_db, min_cohort_size=10))
    resp = client.get(endpoint, params=params)
    assert resp.status_code in (200, 403)
    text = json.dumps(resp.json())
    assert "PT_" not in text
    assert "SELECT" not in text
    assert "Traceback" not in text


@pytest.mark.parametrize(
    "endpoint,params,expected_status",
    [
        ("/aggregate/diagnoses", {"code": "A" * 500}, 422),
        ("/aggregate/medications", {"search": "B" * 500}, 422),
        ("/aggregate/diagnoses", {"limit": -5}, 422),
        ("/aggregate/diagnoses", {"limit": 9999}, 422),
        ("/aggregate/labs", {"gt": "notanumber"}, 422),
        ("/aggregate/labs", {"gt": "NaN"}, 422),
        ("/aggregate/labs", {"lt": "inf"}, 422),
        ("/aggregate/labs", {"gt": 8.0, "lt": 5.0}, 422),
    ],
)
def test_e02_api_invalid_and_extreme_parameters_return_safe_422(
    tmp_path: Path, endpoint: str, params: dict, expected_status: int
) -> None:
    d = _make_base_dataset(tmp_path / "data")
    _, clean_db, _ = _run_full_synth_pipeline(tmp_path, d)
    client = TestClient(create_app(db_path=clean_db, min_cohort_size=10))
    resp = client.get(endpoint, params=params)
    assert resp.status_code == expected_status
    body_text = json.dumps(resp.json())
    assert str(tmp_path) not in body_text
    assert "Traceback" not in body_text


def test_e03_api_db_removed_after_startup_returns_safe_500_without_path_leak(tmp_path: Path) -> None:
    d = _make_base_dataset(tmp_path / "data")
    _, clean_db, _ = _run_full_synth_pipeline(tmp_path, d)
    client = TestClient(create_app(db_path=clean_db, min_cohort_size=10), raise_server_exceptions=False)
    clean_db.unlink()
    resp = client.get("/aggregate/diagnoses")
    assert resp.status_code == 500
    body = resp.json()
    assert body["error"] == "INTERNAL_QUERY_ERROR"
    assert str(tmp_path) not in json.dumps(body)
    assert "Traceback" not in json.dumps(body)


def test_e04_api_rejects_unexpected_schema(tmp_path: Path) -> None:
    bad_db = tmp_path / "bad.duckdb"
    con = duckdb.connect(str(bad_db))
    con.execute("CREATE TABLE random_table (x INTEGER)")
    con.close()
    with pytest.raises(ValueError, match="clean_patients"):
        create_app(db_path=bad_db)


# =============================================================================
# CATEGORY F: Pipeline Failure & Recovery
# =============================================================================


def test_f01_invalid_and_short_secret_keys_rejected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(PSEUDO_KEY_ENV_VAR, "short")
    with pytest.raises(ValueError, match="too short"):
        load_or_create_secret_key(key_path=tmp_path / "unused.key")

    monkeypatch.delenv(PSEUDO_KEY_ENV_VAR, raising=False)
    bad_hex = tmp_path / "bad.key"
    bad_hex.write_text("NOT_HEX_ZZZ\n", encoding="utf-8")
    with pytest.raises(ValueError, match="valid hexadecimal"):
        load_or_create_secret_key(key_path=bad_hex)

    short_file = tmp_path / "short.key"
    short_file.write_text("ab" * 16 + "\n", encoding="utf-8")
    with pytest.raises(ValueError, match="at least 32 bytes"):
        load_or_create_secret_key(key_path=short_file)


def test_f02_rerun_after_failed_ingestion_and_existing_db_path_is_directory(tmp_path: Path) -> None:
    d_bad = _make_base_dataset(tmp_path / "bad_data")
    (d_bad / "patients.csv").unlink()
    stg_db = tmp_path / "stg.duckdb"
    with pytest.raises(SchemaValidationError):
        run_ingestion(d_bad, stg_db)
    assert not stg_db.exists()

    # Recovery: rerun with complete valid dataset produces clean SUCCESS result.
    d_good = _make_base_dataset(tmp_path / "good_data")
    rep1 = run_ingestion(d_good, stg_db)
    rep2 = run_ingestion(d_good, stg_db)  # overwrite existing DB cleanly
    assert rep1.status == "SUCCESS" and rep2.status == "SUCCESS"
    assert rep2.total_rows_accepted == 4

    # Invalid DB path (points to directory)
    dir_path = tmp_path / "is_a_dir"
    dir_path.mkdir()
    with pytest.raises((OSError, duckdb.IOException)):
        run_ingestion(d_good, dir_path)


def test_f03_privacy_engine_preserves_existing_clean_db_if_staging_missing(tmp_path: Path) -> None:
    d = _make_base_dataset(tmp_path / "data")
    _, clean_db, key_file = _run_full_synth_pipeline(tmp_path, d)
    original_bytes = clean_db.read_bytes()

    with pytest.raises(FileNotFoundError):
        run_privacy_engine(tmp_path / "nonexistent_stg.duckdb", clean_db, key_path=key_file, report_path=None)

    assert clean_db.read_bytes() == original_bytes
    assert pseudonymize_patient_id("p1", bytes.fromhex("12" * 32)) != pseudonymize_patient_id("p1", bytes.fromhex("34" * 32))


def test_f04_research_fails_loudly_on_missing_or_wrong_db(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        run_research_query(tmp_path / "missing.duckdb", None)
    real_stg = PROJECT_ROOT / "outputs" / "clintrace_staging.duckdb"
    if real_stg.exists():
        with pytest.raises(ValueError, match="clean_patients"):
            run_research_query(real_stg, None)
