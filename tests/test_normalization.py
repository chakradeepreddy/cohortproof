"""Automated tests for Phase 2 normalization engine."""

from __future__ import annotations

import csv
import datetime as dt
import json
import shutil
from pathlib import Path

import duckdb
import pytest

from clintrace.config import PROJECT_ROOT, TABLE_SCHEMA_MAP
from clintrace.ingestion import run_ingestion
from clintrace.normalization import derive_generic_medication, run_normalization


def _write_csv(path: Path, header: list[str], rows: list[list[str]]) -> None:
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(header)
        writer.writerows(rows)


def _patient_row(pid: str, birth: str = "1980-05-10", death: str = "", first: str = "SecretAlice") -> list[str]:
    return [
        pid, birth, death, "999-00-0001", "D123", "P123", "Ms.", first, "Synthetic", "", "",
        "S", "white", "nonhispanic", "F", "Boston MA US", "1 Secret Ln", "Boston",
        "Massachusetts", "Suffolk County", "02101", "42.36", "-71.05", "1000.0", "500.0",
    ]


def _setup_staged_db(tmp_path: Path, patients, conditions, medications, observations) -> Path:
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    _write_csv(data_dir / "patients.csv", list(TABLE_SCHEMA_MAP["patients"].required_columns), patients)
    _write_csv(data_dir / "conditions.csv", list(TABLE_SCHEMA_MAP["conditions"].required_columns), conditions)
    _write_csv(data_dir / "medications.csv", list(TABLE_SCHEMA_MAP["medications"].required_columns), medications)
    _write_csv(data_dir / "observations.csv", list(TABLE_SCHEMA_MAP["observations"].required_columns), observations)
    db_path = tmp_path / "staging.duckdb"
    run_ingestion(data_dir, db_path)
    return db_path


def test_date_normalization_boundary_and_invalid_cases(tmp_path: Path) -> None:
    """Tests: date-only, UTC timestamp, 18:29:59Z, 18:30:00Z, impossible date, blank date, leap year."""
    db_path = _setup_staged_db(
        tmp_path,
        patients=[
            _patient_row("p1", birth="1980-05-10", death=""),                      # valid date-only, blank optional
            _patient_row("p2", birth="1980-02-29", death="2020-05-10T18:30:00Z"),  # valid leap year + boundary TS
            _patient_row("p3", birth="2021-02-30", death=""),                      # impossible date -> rejected
            _patient_row("p4", birth="", death=""),                                # blank required -> rejected
            _patient_row("p5", birth="1990-01-01", death="1989-12-31"),            # death < birth -> rejected
            _patient_row("p6", birth="1990-01-01", death="2021-02-29"),            # non-leap optional death -> nulled
        ],
        conditions=[
            ["2020-05-10", "", "p1", "e1", "44054006", "Diabetes"],
            ["2020-05-10T18:29:59Z", "", "p1", "e2", "44054006", "Diabetes"],
            ["2020-05-10T18:30:00Z", "", "p2", "e3", "44054006", "Diabetes"],
            ["2020-13-01", "", "p1", "e4", "44054006", "Diabetes"],               # invalid month -> rejected
            ["2020-5-1", "", "p1", "e5", "44054006", "Diabetes"],                 # non-padded date -> rejected
        ],
        medications=[
            ["2020-05-10T18:29:59Z", "2020-05-15T00:00:00Z", "p1", "pay1", "e1", "860975", "24 HR Metformin hydrochloride 500 MG Extended Release Oral Tablet", "1", "0", "1", "1", "", ""],
            ["2020-05-10T18:30:00Z", "", "p2", "pay1", "e2", "860975", "24 HR Metformin hydrochloride 500 MG Extended Release Oral Tablet", "1", "0", "1", "1", "", ""],
        ],
        observations=[
            ["2020-05-10T18:29:59Z", "p1", "e1", "4548-4", "HbA1c", "5.8", "%", "numeric"],
            ["2020-05-10T18:30:00Z", "p1", "e2", "4548-4", "HbA1c", "5.7", "%", "numeric"],
            ["2020-05-10", "p1", "e3", "4548-4", "HbA1c", "6.0", "%", "numeric"],
            ["2021-02-30T10:00:00Z", "p1", "e4", "4548-4", "HbA1c", "6.1", "%", "numeric"],
            ["", "p1", "e5", "4548-4", "HbA1c", "6.2", "%", "numeric"],
        ],
    )

    report = run_normalization(db_path, tmp_path / "norm_report.json")
    assert report.status == "SUCCESS"
    assert report.all_conservation_checks_passed is True

    con = duckdb.connect(str(db_path), read_only=True)
    try:
        # Both 18:29:59Z and 18:30:00Z must stay 2020-05-10 (NO IST +05:30 shift to 2020-05-11!)
        obs_dates = con.execute("SELECT obs_date FROM norm_observations ORDER BY _source_row_num").fetchall()
        assert obs_dates == [(dt.date(2020, 5, 10),), (dt.date(2020, 5, 10),), (dt.date(2020, 5, 10),)]

        med_dates = con.execute("SELECT start_date FROM norm_medications ORDER BY _source_row_num").fetchall()
        assert med_dates == [(dt.date(2020, 5, 10),), (dt.date(2020, 5, 10),)]

        pat_rows = con.execute("SELECT patient_id, birth_date, death_date, death_date_invalidated FROM norm_patients ORDER BY _source_row_num").fetchall()
        assert pat_rows == [
            ("p1", dt.date(1980, 5, 10), None, False),
            ("p2", dt.date(1980, 2, 29), dt.date(2020, 5, 10), False),
            ("p6", dt.date(1990, 1, 1), None, True),
        ]

        # Original raw staging values MUST remain unchanged
        raw_p3 = con.execute("SELECT BIRTHDATE FROM stg_patients WHERE Id = 'p3'").fetchone()[0]
        assert raw_p3 == "2021-02-30"
        raw_obs_ts = con.execute("SELECT DATE FROM stg_observations WHERE ENCOUNTER = 'e2'").fetchone()[0]
        assert raw_obs_ts == "2020-05-10T18:30:00Z"

        # Rejection reasons recorded
        rej = dict(
            con.execute(
                "SELECT rejection_reason, COUNT(*) FROM normalization_rejections GROUP BY rejection_reason"
            ).fetchall()
        )
        assert rej["INVALID_DATE"] == 4  # p3, 2 conditions, 1 obs
        assert rej["MISSING_REQUIRED_DATE"] == 2  # p4, 1 obs
        assert rej["DEATH_BEFORE_BIRTH"] == 1  # p5
    finally:
        con.close()


def test_medication_normalization_and_stop_before_start_preservation(tmp_path: Path) -> None:
    assert derive_generic_medication("860975", "24 HR Metformin hydrochloride 500 MG Extended Release Oral Tablet") == ("metformin", "EXACT_CODE_MAP")
    assert derive_generic_medication("106892", "insulin human  isophane 70 UNT/ML / Regular Insulin  Human 30 UNT/ML Injectable Suspension [Humulin]") == ("insulin human isophane / regular insulin human", "EXACT_CODE_MAP")
    assert derive_generic_medication("308971", "Carbamazepine[Tegretol]") == ("carbamazepine", "EXACT_CODE_MAP")
    assert derive_generic_medication("1049221", "Acetaminophen 325 MG / oxyCODONE Hydrochloride 5 MG Oral Tablet") == ("acetaminophen / oxycodone", "EXACT_CODE_MAP")
    assert derive_generic_medication("1049221", "Acetaminophen 325 MG / Oxycodone Hydrochloride 5 MG Oral Tablet") == ("acetaminophen / oxycodone", "EXACT_CODE_MAP")
    assert derive_generic_medication("834357", "3 ML Amiodarone hydrocholoride 50 MG/ML Prefilled Syringe") == ("amiodarone", "EXACT_CODE_MAP")
    assert derive_generic_medication("748856", "Yaz 28 Day Pack") == (None, "AMBIGUOUS_BRAND_ONLY")
    assert derive_generic_medication("999999", "UnknownBrand 10 MG [Mystery]") == (None, "AMBIGUOUS_BRAND_ONLY")
    assert derive_generic_medication("308136", "amLODIPine 2.5 MG Oral Tablet") == ("amlodipine", "RULE_CLEANED")

    db_path = _setup_staged_db(
        tmp_path,
        patients=[_patient_row("p1")],
        conditions=[],
        medications=[
            # Invalid STOP < START -> preserve START, set STOP = NULL, duration = NULL!
            ["2020-06-10T09:00:00Z", "2020-06-08T09:00:00Z", "p1", "pay1", "e1", "855332", "Warfarin Sodium 5 MG Oral Tablet", "5", "0", "1", "5", "", ""],
            # Valid metformin rows (earliest START = 2020-01-02)
            ["2020-02-01T10:00:00Z", "2020-03-01T10:00:00Z", "p1", "pay1", "e2", "860975", "24 HR Metformin hydrochloride 500 MG Extended Release Oral Tablet", "5", "0", "1", "5", "44054006", "Diabetes"],
            ["2020-01-02T20:00:00Z", "2020-02-01T20:00:00Z", "p1", "pay1", "e3", "860975", "24 HR Metformin hydrochloride 500 MG Extended Release Oral Tablet", "5", "0", "1", "5", "44054006", "Diabetes"],
            # Unrelated diabetes med must NOT merge into metformin
            ["2020-01-01T10:00:00Z", "", "p1", "pay1", "e4", "1373463", "canagliflozin 100 MG Oral Tablet", "10", "0", "1", "10", "44054006", "Diabetes"],
            # Brand-only pack -> unmapped generic_name NULL
            ["2020-04-01T10:00:00Z", "", "p1", "pay1", "e5", "748856", "Yaz 28 Day Pack", "10", "0", "1", "10", "", ""],
        ],
        observations=[],
    )

    report = run_normalization(db_path)
    assert report.status == "SUCCESS"

    con = duckdb.connect(str(db_path), read_only=True)
    try:
        warfarin = con.execute(
            "SELECT start_date, stop_date, stop_date_invalidated, duration_days, generic_name FROM norm_medications WHERE code = '855332'"
        ).fetchone()
        assert warfarin == (dt.date(2020, 6, 10), None, True, None, "warfarin")

        # Earliest metformin START ignores earlier canagliflozin row and preserves 2020-01-02!
        first_met = con.execute(
            "SELECT MIN(start_date) FROM norm_medications WHERE code = '860975' AND generic_name = 'metformin'"
        ).fetchone()[0]
        assert first_met == dt.date(2020, 1, 2)

        yaz = con.execute(
            "SELECT generic_name, mapping_method FROM norm_medications WHERE code = '748856'"
        ).fetchone()
        assert yaz == (None, "AMBIGUOUS_BRAND_ONLY")

        # Transformation logged safely
        tx = con.execute(
            "SELECT rule_id, COUNT(*) FROM normalization_transformations WHERE table_name = 'medications' GROUP BY rule_id"
        ).fetchall()
        assert tx == [("MED_STOP_BEFORE_START_NULLED", 1)]

        # Original STOP value still untouched in staging table
        stg_stop = con.execute("SELECT STOP FROM stg_medications WHERE CODE = '855332'").fetchone()[0]
        assert stg_stop == "2020-06-08T09:00:00Z"
    finally:
        con.close()


def test_lab_unit_rules_missing_values_and_pii_free_logs(tmp_path: Path) -> None:
    db_path = _setup_staged_db(
        tmp_path,
        patients=[_patient_row("p-SECRET-1", first="PrivateName")],
        conditions=[],
        medications=[],
        observations=[
            # Globulin anomaly: preserved untouched, flagged AMBIGUOUS_UNIT_LABEL, excluded from combined agg
            ["2020-01-01T10:00:00Z", "p-SECRET-1", "e1", "10834-0", "Globulin", "2.7", "g/L", "numeric"],
            ["2020-01-02T10:00:00Z", "p-SECRET-1", "e2", "10834-0", "Globulin", "3.4", "g/dL", "numeric"],
            # eGFR distinct definitions: preserved untouched, excluded from combined agg
            ["2020-01-03T10:00:00Z", "p-SECRET-1", "e3", "33914-3", "eGFR", "25.3", "mL/min/{1.73_m2}", "numeric"],
            ["2020-01-04T10:00:00Z", "p-SECRET-1", "e4", "33914-3", "eGFR", "71.0", "mL/min", "numeric"],
            # ALP/ALT/AST synonymous unit [iU]/L -> U/L (factor 1.0)
            ["2020-01-05T10:00:00Z", "p-SECRET-1", "e5", "1742-6", "ALT (Elevated)", "145.7", "[iU]/L", "numeric"],
            # Free T4 case variant ng/dl -> ng/dL
            ["2020-01-06T10:00:00Z", "p-SECRET-1", "e6", "3024-7", "T4", "1.2", "ng/dl", "numeric"],
            # HbA1c valid exact 5.7 and 5.71, plus bad unit and non-numeric
            ["2020-01-07T10:00:00Z", "p-SECRET-1", "e7", "4548-4", "HbA1c", "5.7", "%", "numeric"],
            ["2020-01-08T10:00:00Z", "p-SECRET-1", "e8", "4548-4", "HbA1c", "5.71", "%", "numeric"],
            ["2020-01-09T10:00:00Z", "p-SECRET-1", "e9", "4548-4", "HbA1c", "42", "mmol/mol", "numeric"],  # rejected
            ["2020-01-10T10:00:00Z", "p-SECRET-1", "e10", "4548-4", "HbA1c", "NaN", "%", "numeric"],       # rejected
            ["2020-01-11T10:00:00Z", "p-SECRET-1", "e11", "4548-4", "HbA1c", "abc", "%", "numeric"],       # rejected
            # Literal "null" unit -> SQL NULL
            ["2020-01-12T10:00:00Z", "p-SECRET-1", " ", "69453-9", "Cause of Death", "Diabetes", "null", "text"],
        ],
    )

    report_path = tmp_path / "norm_report.json"
    report = run_normalization(db_path, report_path)
    assert report.status == "SUCCESS"

    con = duckdb.connect(str(db_path), read_only=True)
    try:
        glob_rows = con.execute(
            "SELECT value_numeric, unit_original, unit_normalized, unit_quality_flag, include_in_combined_unit_agg "
            "FROM norm_observations WHERE code = '10834-0' ORDER BY obs_date"
        ).fetchall()
        assert glob_rows == [
            (2.7, "g/L", "g/L", "AMBIGUOUS_UNIT_LABEL", False),
            (3.4, "g/dL", "g/dL", "AMBIGUOUS_UNIT_LABEL", False),
        ]

        egfr_rows = con.execute(
            "SELECT value_numeric, unit_normalized, unit_quality_flag, include_in_combined_unit_agg "
            "FROM norm_observations WHERE code = '33914-3' ORDER BY obs_date"
        ).fetchall()
        assert egfr_rows == [
            (25.3, "mL/min/{1.73_m2}", "DISTINCT_CLINICAL_DEFINITION", False),
            (71.0, "mL/min", "DISTINCT_CLINICAL_DEFINITION", False),
        ]

        alt_row = con.execute(
            "SELECT value_numeric, unit_original, unit_normalized, unit_quality_flag, include_in_combined_unit_agg "
            "FROM norm_observations WHERE code = '1742-6'"
        ).fetchone()
        assert alt_row == (145.7, "[iU]/L", "U/L", "SYNONYMOUS_UNIT_NORMALIZED", True)

        t4_row = con.execute(
            "SELECT unit_original, unit_normalized, unit_quality_flag FROM norm_observations WHERE code = '3024-7'"
        ).fetchone()
        assert t4_row == ("ng/dl", "ng/dL", "SYNONYMOUS_UNIT_NORMALIZED")

        hba1c_gt = con.execute(
            "SELECT COUNT(*) FROM norm_observations WHERE code = '4548-4' AND value_numeric > 5.7"
        ).fetchone()[0]
        assert hba1c_gt == 1  # 5.71 only, NOT 5.7

        cod_row = con.execute(
            "SELECT encounter_id, unit_original, unit_normalized, unit_quality_flag FROM norm_observations WHERE code = '69453-9'"
        ).fetchone()
        assert cod_row == (None, None, None, "MISSING_UNIT_QUALITATIVE")

        rej = dict(
            con.execute(
                "SELECT rejection_reason, COUNT(*) FROM normalization_rejections GROUP BY rejection_reason"
            ).fetchall()
        )
        assert rej == {"NON_NUMERIC_LAB_VALUE": 2, "UNEXPECTED_LAB_UNIT": 1}

        # Verify staging literal "null" untouched
        assert con.execute("SELECT UNITS FROM stg_observations WHERE CODE = '69453-9'").fetchone()[0] == "null"

        # Verify zero PII/original IDs leaked
        blob = (
            json.dumps(con.execute("SELECT * FROM normalization_rejections").fetchall())
            + json.dumps(con.execute("SELECT * FROM normalization_transformations").fetchall())
            + report_path.read_text(encoding="utf-8")
        )
        for sensitive in ["p-SECRET-1", "PrivateName", "1 Secret Ln", "999-00-0001"]:
            assert sensitive not in blob
    finally:
        con.close()


def test_real_dataset_normalization_if_available(tmp_path: Path) -> None:
    real_db = PROJECT_ROOT / "outputs" / "clintrace_staging.duckdb"
    if not real_db.exists():
        pytest.skip("Phase 1 staging DuckDB not present")

    isolated_db = tmp_path / "real_copy.duckdb"
    shutil.copy2(real_db, isolated_db)

    report = run_normalization(isolated_db, tmp_path / "real_norm_report.json")
    assert report.status == "SUCCESS"
    assert report.all_conservation_checks_passed is True
    assert report.total_rows_rejected == 0

    by_table = {t.table_name: t for t in report.tables}
    assert by_table["patients"].rows_out == 3539
    assert by_table["conditions"].rows_out == 35874
    assert by_table["medications"].rows_out == 371210
    assert by_table["medications"].transformation_counts["MED_STOP_BEFORE_START_NULLED"] == 70
    assert by_table["observations"].rows_out == 1479160

    con = duckdb.connect(str(isolated_db), read_only=True)
    try:
        # Confirm 0 negative medication durations!
        neg_dur = con.execute("SELECT COUNT(*) FROM norm_medications WHERE duration_days < 0").fetchone()[0]
        assert neg_dur == 0
        # Confirm all 28,065 metformin rows mapped cleanly
        met_cnt = con.execute(
            "SELECT COUNT(*) FROM norm_medications WHERE code = '860975' AND generic_name = 'metformin'"
        ).fetchone()[0]
        assert met_cnt == 28065
        # Confirm Globulin & eGFR excluded from combined unit aggregation
        glob_comb = con.execute(
            "SELECT COUNT(*) FROM norm_observations WHERE code = '10834-0' AND include_in_combined_unit_agg"
        ).fetchone()[0]
        egfr_comb = con.execute(
            "SELECT COUNT(*) FROM norm_observations WHERE code = '33914-3' AND include_in_combined_unit_agg"
        ).fetchone()[0]
        assert glob_comb == 0
        assert egfr_comb == 0
        # Confirm 39 synonymous units normalized (30 [iU]/L + 9 ng/dl)
        syn = con.execute(
            "SELECT COUNT(*) FROM norm_observations WHERE unit_quality_flag = 'SYNONYMOUS_UNIT_NORMALIZED'"
        ).fetchone()[0]
        assert syn == 39
    finally:
        con.close()

