"""Automated tests for Phase 1 ingestion engine."""

from __future__ import annotations

import csv
import json
from pathlib import Path

import duckdb
import pytest

from clintrace.config import PROJECT_ROOT, TABLE_SCHEMA_MAP
from clintrace.ingestion import SchemaValidationError, run_ingestion


def _write_csv(path: Path, header: list[str], rows: list[list[str]]) -> None:
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(header)
        writer.writerows(rows)


def _make_patient_row(
    pid: str,
    first: str = "Alice",
    last: str = "Synthetic",
    ssn: str = "999-00-0001",
    address: str = "123 Test St",
    birth: str = "1980-05-10",
    death: str = "",
) -> list[str]:
    return [
        pid, birth, death, ssn, "D123", "P123", "Ms.", first, last, "", "",
        "S", "white", "nonhispanic", "F", "Boston MA US", address, "Boston",
        "Massachusetts", "Suffolk County", "02101", "42.36", "-71.05",
        "1000.0", "500.0",
    ]


def _make_valid_dataset(base_dir: Path) -> None:
    base_dir.mkdir(parents=True, exist_ok=True)
    _write_csv(
        base_dir / "patients.csv",
        list(TABLE_SCHEMA_MAP["patients"].required_columns),
        [
            _make_patient_row("p-001", first="SecretAlice", ssn="111-11-1111", address="1 Secret Ln"),
            _make_patient_row("p-002", first="SecretBob", ssn="222-22-2222", address="2 Secret Ln"),
        ],
    )
    _write_csv(
        base_dir / "conditions.csv",
        list(TABLE_SCHEMA_MAP["conditions"].required_columns),
        [
            ["2020-01-01", "", "p-001", "enc-1", "44054006", "Diabetes"],
        ],
    )
    _write_csv(
        base_dir / "medications.csv",
        list(TABLE_SCHEMA_MAP["medications"].required_columns),
        [
            [
                "2020-01-01T10:00:00Z", "2020-02-01T10:00:00Z", "p-001", "payer-1",
                "enc-1", "860975", "24 HR Metformin hydrochloride 500 MG Extended Release Oral Tablet",
                "10.0", "5.0", "1", "10.0", "44054006", "Diabetes",
            ],
        ],
    )
    _write_csv(
        base_dir / "observations.csv",
        list(TABLE_SCHEMA_MAP["observations"].required_columns),
        [
            ["2020-03-01T20:00:00Z", "p-001", "enc-2", "4548-4", "Hemoglobin A1c/Hemoglobin.total in Blood", "6.8", "%", "numeric"],
        ],
    )


def test_missing_input_dir_raises(tmp_path: Path) -> None:
    with pytest.raises(SchemaValidationError, match="does not exist"):
        run_ingestion(tmp_path / "nope", tmp_path / "out.duckdb")


def test_missing_file_raises(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    _make_valid_dataset(data_dir)
    (data_dir / "observations.csv").unlink()
    with pytest.raises(SchemaValidationError, match="observations.csv"):
        run_ingestion(data_dir, tmp_path / "out.duckdb")


def test_missing_required_column_raises(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    _make_valid_dataset(data_dir)
    # Remove UNITS column from observations.csv
    _write_csv(
        data_dir / "observations.csv",
        ["DATE", "PATIENT", "ENCOUNTER", "CODE", "DESCRIPTION", "VALUE", "TYPE"],
        [["2020-03-01T20:00:00Z", "p-001", "enc-2", "4548-4", "HbA1c", "6.8", "numeric"]],
    )
    with pytest.raises(SchemaValidationError, match="UNITS"):
        run_ingestion(data_dir, tmp_path / "out.duckdb")


def test_rejections_duplicates_orphans_and_raw_preservation(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    _make_valid_dataset(data_dir)

    # Patients: blank Id, exact dup of p-001, duplicate Id p-002 with different name
    _write_csv(
        data_dir / "patients.csv",
        list(TABLE_SCHEMA_MAP["patients"].required_columns),
        [
            _make_patient_row("p-001", first="SecretAlice", ssn="111-11-1111", address="1 Secret Ln"),
            _make_patient_row("p-001", first="SecretAlice", ssn="111-11-1111", address="1 Secret Ln"),  # exact dup
            _make_patient_row("p-002", first="SecretBob", ssn="222-22-2222", address="2 Secret Ln"),
            _make_patient_row("p-002", first="DupBob", ssn="333-33-3333", address="3 Secret Ln"),  # dup Id
            _make_patient_row("", first="GhostPerson", ssn="444-44-4444", address="4 Secret Ln"),  # blank Id
        ],
    )

    # Conditions: valid row + orphan patient + blank patient
    _write_csv(
        data_dir / "conditions.csv",
        list(TABLE_SCHEMA_MAP["conditions"].required_columns),
        [
            ["2020-01-01", "", "p-001", "enc-1", "44054006", "Diabetes"],
            ["2020-01-02", "", "p-UNKNOWN", "enc-2", "44054006", "Diabetes"],
            ["2020-01-03", "", "", "enc-3", "44054006", "Diabetes"],
        ],
    )

    # Medications: valid + STOP < START (MUST be preserved in Phase 1!) + semantic dup (MUST be preserved!) + orphan
    _write_csv(
        data_dir / "medications.csv",
        list(TABLE_SCHEMA_MAP["medications"].required_columns),
        [
            [
                "2020-01-01T10:00:00Z", "2020-02-01T10:00:00Z", "p-001", "payer-1",
                "enc-1", "855332", "Warfarin Sodium 5 MG Oral Tablet",
                "10.0", "5.0", "1", "10.0", "", "",
            ],
            # Same (PATIENT, CODE, START, STOP), different BASE_COST/TOTALCOST -> preserved & flagged
            [
                "2020-01-01T10:00:00Z", "2020-02-01T10:00:00Z", "p-001", "payer-1",
                "enc-1", "855332", "Warfarin Sodium 5 MG Oral Tablet",
                "12.0", "5.0", "1", "12.0", "", "",
            ],
            # Invalid STOP < START -> preserved & flagged in Phase 1 (nulling happens in Phase 2)
            [
                "2020-05-10T10:00:00Z", "2020-05-08T10:00:00Z", "p-002", "payer-1",
                "enc-2", "197361", "Amlodipine 5 MG Oral Tablet",
                "5.0", "0.0", "1", "5.0", "", "",
            ],
            # Orphan patient -> rejected
            [
                "2020-05-10T10:00:00Z", "2020-05-15T10:00:00Z", "p-GHOST", "payer-1",
                "enc-3", "860975", "Metformin", "5.0", "0.0", "1", "5.0", "", "",
            ],
        ],
    )

    # Observations: valid + exact dup + semantic dup (diff ENCOUNTER) + literal "null" unit + malformed row
    obs_header = list(TABLE_SCHEMA_MAP["observations"].required_columns)
    obs_path = data_dir / "observations.csv"
    with obs_path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(obs_header)
        writer.writerow(["2020-03-01T20:00:00Z", "p-001", "enc-2", "4548-4", "HbA1c", "6.8", "%", "numeric"])
        writer.writerow(["2020-03-01T20:00:00Z", "p-001", "enc-2", "4548-4", "HbA1c", "6.8", "%", "numeric"])  # exact dup
        writer.writerow(["2020-03-01T20:00:00Z", "p-001", "enc-99", "4548-4", "HbA1c", "6.8", "%", "numeric"])  # semantic dup
        writer.writerow(["2020-03-02T20:00:00Z", "p-001", "", "69453-9", "Cause of Death", "Diabetes", "null", "text"])  # literal null
        writer.writerow(["2020-03-03T20:00:00Z", "p-001"])  # malformed (2 cols instead of 8)
        writer.writerow(["2020-03-04T20:00:00Z", "p-001", "e1", "c1", "d1", "5.5", "%", "numeric", "EXTRA1", "EXTRA2"])  # malformed (10 cols)

    db_path = tmp_path / "staging.duckdb"
    report_path = tmp_path / "report.json"
    report = run_ingestion(data_dir, db_path, report_path)

    assert report.status == "SUCCESS"
    assert report.all_conservation_checks_passed is True

    by_table = {t.table_name: t for t in report.tables}

    # Patients: 5 read, 2 accepted, 3 rejected (1 exact dup, 1 dup Id, 1 blank Id)
    p = by_table["patients"]
    assert (p.rows_read, p.rows_accepted, p.rows_rejected) == (5, 2, 3)
    assert p.exact_duplicates_removed == 1
    assert p.duplicate_patient_id_rows == 1
    assert p.missing_patient_id_rows == 1

    # Conditions: 3 read, 1 accepted, 2 rejected (1 unknown patient, 1 blank)
    c = by_table["conditions"]
    assert (c.rows_read, c.rows_accepted, c.rows_rejected) == (3, 1, 2)
    assert c.unknown_patient_rows == 1
    assert c.missing_patient_id_rows == 1

    # Medications: 4 read, 3 accepted (semantic dup + STOP<START preserved!), 1 rejected (orphan)
    m = by_table["medications"]
    assert (m.rows_read, m.rows_accepted, m.rows_rejected) == (4, 3, 1)
    assert m.unknown_patient_rows == 1
    assert m.anomaly_counts.get("MED_STOP_BEFORE_START") == 1
    assert m.anomaly_counts.get("MED_SEMANTIC_DUPLICATE_VARIANT") == 1

    # Observations: 6 read, 3 accepted (exact dup + 2 malformed rejected; semantic dup + literal "null" preserved!)
    o = by_table["observations"]
    assert (o.rows_read, o.rows_accepted, o.rows_rejected) == (6, 3, 3)
    assert o.exact_duplicates_removed == 1
    assert o.malformed_rows == 2
    assert o.anomaly_counts.get("OBS_SEMANTIC_DUPLICATE_VARIANT") == 1
    assert o.literal_null_counts["UNITS"] == 1
    assert o.blank_value_counts["ENCOUNTER"] == 1

    # Verify literal "null" preserved untouched in staging table
    con = duckdb.connect(str(db_path), read_only=True)
    try:
        null_val = con.execute("SELECT UNITS FROM stg_observations WHERE CODE = '69453-9'").fetchone()[0]
        assert null_val == "null"
        # Verify internal DuckDB rejects table with raw csv_line was dropped
        leftover = con.execute(
            "SELECT table_name FROM information_schema.tables WHERE table_name LIKE '_csv_%'"
        ).fetchall()
        assert leftover == []

        # Verify zero PII/original IDs leaked into ingestion_rejections or ingestion_anomalies
        rej_blob = json.dumps(con.execute("SELECT * FROM ingestion_rejections").fetchall())
        anom_blob = json.dumps(con.execute("SELECT * FROM ingestion_anomalies").fetchall())
        report_blob = report_path.read_text(encoding="utf-8")
        for sensitive in [
            "SecretAlice", "SecretBob", "DupBob", "GhostPerson",
            "111-11-1111", "222-22-2222", "333-33-3333", "444-44-4444",
            "1 Secret Ln", "2 Secret Ln", "p-001", "p-002", "p-UNKNOWN", "p-GHOST",
        ]:
            assert sensitive not in rej_blob
            assert sensitive not in anom_blob
            assert sensitive not in report_blob
    finally:
        con.close()


def test_real_dataset_ingestion_if_available(tmp_path: Path) -> None:
    real_dir = PROJECT_ROOT / "coherent-clinical-data-csv"
    if not real_dir.exists():
        pytest.skip("Real dataset folder not present")

    db_path = tmp_path / "real_staging.duckdb"
    report_path = tmp_path / "real_ingestion_report.json"
    report = run_ingestion(real_dir, db_path, report_path)

    assert report.status == "SUCCESS"
    assert report.all_conservation_checks_passed is True

    by_table = {t.table_name: t for t in report.tables}
    assert by_table["patients"].rows_read == 3539
    assert by_table["patients"].rows_accepted == 3539
    assert by_table["patients"].rows_rejected == 0

    assert by_table["conditions"].rows_read == 35874
    assert by_table["conditions"].rows_accepted == 35874
    assert by_table["conditions"].rows_rejected == 0

    assert by_table["medications"].rows_read == 371210
    assert by_table["medications"].rows_accepted == 371210
    assert by_table["medications"].rows_rejected == 0
    assert by_table["medications"].anomaly_counts["MED_STOP_BEFORE_START"] == 70
    assert by_table["medications"].anomaly_counts["MED_SEMANTIC_DUPLICATE_VARIANT"] == 93

    assert by_table["observations"].rows_read == 1480409
    assert by_table["observations"].exact_duplicates_removed == 1249
    assert by_table["observations"].rows_rejected == 1249
    assert by_table["observations"].rows_accepted == 1480409 - 1249
    assert by_table["observations"].anomaly_counts["OBS_SEMANTIC_DUPLICATE_VARIANT"] == 22
    assert by_table["observations"].literal_null_counts["UNITS"] == 1539
