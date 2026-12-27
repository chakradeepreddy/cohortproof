"""Automated edge-case & integration tests for Phase 4 Research Query Engine."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import math
from pathlib import Path

import duckdb
import pytest

from clintrace.config import PROJECT_ROOT
from clintrace.research import run_research_query


def _create_synthetic_clean_db(
    db_path: Path,
    patients: list[tuple[str, int | None]],
    conditions: list[tuple[str, dt.date, str, str]],
    medications: list[tuple[str, dt.date | None, str]],
    observations: list[tuple[str, dt.date | None, str, str, float | None, str | None]],
) -> Path:
    con = duckdb.connect(str(db_path))
    try:
        con.execute(
            """
            CREATE TABLE clean_patients (
                patient_pseudo_id VARCHAR PRIMARY KEY,
                age_at_first_metformin INTEGER
            );
            CREATE TABLE clean_conditions (
                patient_pseudo_id VARCHAR NOT NULL,
                start_date DATE NOT NULL,
                stop_date DATE,
                stop_date_invalidated BOOLEAN NOT NULL DEFAULT FALSE,
                diagnosis_code VARCHAR NOT NULL,
                diagnosis_description VARCHAR NOT NULL
            );
            CREATE TABLE clean_medications (
                patient_pseudo_id VARCHAR NOT NULL,
                start_date DATE NOT NULL,
                stop_date DATE,
                stop_date_invalidated BOOLEAN NOT NULL DEFAULT FALSE,
                duration_days BIGINT,
                medication_code VARCHAR NOT NULL,
                generic_name VARCHAR,
                mapping_method VARCHAR NOT NULL DEFAULT 'EXACT_CODE_MAP',
                is_semantic_dup_variant BOOLEAN NOT NULL DEFAULT FALSE
            );
            -- Allow nullable obs_date/start_date in edge-case fixtures to test SQL NULL guards explicitly.
            ALTER TABLE clean_medications ALTER start_date DROP NOT NULL;
            CREATE TABLE clean_observations (
                patient_pseudo_id VARCHAR NOT NULL,
                obs_date DATE,
                observation_code VARCHAR NOT NULL,
                description VARCHAR NOT NULL,
                obs_type VARCHAR NOT NULL,
                numeric_value DOUBLE,
                normalized_unit VARCHAR,
                unit_quality_flag VARCHAR NOT NULL DEFAULT 'VALID',
                include_in_combined_unit_agg BOOLEAN NOT NULL DEFAULT TRUE,
                is_semantic_dup_variant BOOLEAN NOT NULL DEFAULT FALSE
            );
            """
        )
        if patients:
            con.executemany("INSERT INTO clean_patients VALUES (?, ?)", patients)
        for pid, sdate, code, desc in conditions:
            con.execute(
                "INSERT INTO clean_conditions (patient_pseudo_id, start_date, diagnosis_code, diagnosis_description) VALUES (?, ?, ?, ?)",
                [pid, sdate, code, desc],
            )
        for pid, sdate, code in medications:
            con.execute(
                "INSERT INTO clean_medications (patient_pseudo_id, start_date, medication_code, generic_name) VALUES (?, ?, ?, 'metformin')",
                [pid, sdate, code],
            )
        for pid, odate, code, otype, val, unit in observations:
            con.execute(
                "INSERT INTO clean_observations (patient_pseudo_id, obs_date, observation_code, description, obs_type, numeric_value, normalized_unit) VALUES (?, ?, ?, 'test', ?, ?, ?)",
                [pid, odate, code, otype, val, unit],
            )
    finally:
        con.close()
    return db_path


def test_all_22_research_edge_cases(tmp_path: Path) -> None:
    d = dt.date
    # Exactly 6 patients should qualify:
    #   PT_01 (T2D before met), PT_02 (T2D after met), PT_05 (age exactly 18),
    #   PT_06 (age > 18 + multiple qualifying HbA1c), PT_07 (multi met uses EARLIEST),
    #   PT_13 (HbA1c 1 day after met), PT_21 (duplicate qualifying obs counted once) -> 7 qualifying!
    patients = [
        ("PT_01", 40),    # QUALIFIES: T2D before metformin
        ("PT_02", 40),    # QUALIFIES: T2D after metformin
        ("PT_03", 40),    # NO: no T2D (only Prediabetes 15777000)
        ("PT_04", 17),    # NO: age < 18
        ("PT_05", 18),    # QUALIFIES: age == 18 (strict >= 18)
        ("PT_06", 65),    # QUALIFIES: age > 18, multiple qualifying HbA1c (count ONCE!)
        ("PT_07", 50),    # QUALIFIES: multiple metformin rows -> earliest is 2020-01-10 (obs 2020-01-15 qualifies!)
        ("PT_09", 45),    # NO: HbA1c == 5.7 exactly (strict > 5.7!)
        ("PT_10", 45),    # NO: HbA1c < 5.7
        ("PT_12", 45),    # NO: HbA1c on SAME date as metformin (strict > date!)
        ("PT_13", 45),    # QUALIFIES: HbA1c 1 day after metformin
        ("PT_14", 45),    # NO: HbA1c before metformin only
        ("PT_16", None),  # NO: missing metformin START date
        ("PT_17", 45),    # NO: missing HbA1c obs_date
        ("PT_18", 45),    # NO: wrong HbA1c LOINC code
        ("PT_19", 45),    # NO: wrong lab unit (mmol/mol)
        ("PT_20", 45),    # NO: non-numeric / non-finite (NaN, Inf, text)
        ("PT_21", 45),    # QUALIFIES: duplicate qualifying HbA1c rows (counted ONCE!)
    ]

    conditions = [
        ("PT_01", d(2019, 1, 1), "44054006", "Diabetes"),
        ("PT_02", d(2021, 6, 1), "44054006", "Diabetes"),  # AFTER metformin!
        ("PT_03", d(2019, 1, 1), "15777000", "Prediabetes"),
        ("PT_04", d(2019, 1, 1), "44054006", "Diabetes"),
        ("PT_05", d(2019, 1, 1), "44054006", "Diabetes"),
        ("PT_06", d(2019, 1, 1), "44054006", "Diabetes"),
        ("PT_07", d(2019, 1, 1), "44054006", "Diabetes"),
        ("PT_09", d(2019, 1, 1), "44054006", "Diabetes"),
        ("PT_10", d(2019, 1, 1), "44054006", "Diabetes"),
        ("PT_12", d(2019, 1, 1), "44054006", "Diabetes"),
        ("PT_13", d(2019, 1, 1), "44054006", "Diabetes"),
        ("PT_14", d(2019, 1, 1), "44054006", "Diabetes"),
        ("PT_16", d(2019, 1, 1), "44054006", "Diabetes"),
        ("PT_17", d(2019, 1, 1), "44054006", "Diabetes"),
        ("PT_18", d(2019, 1, 1), "44054006", "Diabetes"),
        ("PT_19", d(2019, 1, 1), "44054006", "Diabetes"),
        ("PT_20", d(2019, 1, 1), "44054006", "Diabetes"),
        ("PT_21", d(2019, 1, 1), "44054006", "Diabetes"),
    ]

    medications = [
        ("PT_01", d(2020, 1, 1), "860975"),
        ("PT_02", d(2020, 1, 1), "860975"),
        ("PT_03", d(2020, 1, 1), "860975"),
        ("PT_04", d(2020, 1, 1), "860975"),
        ("PT_05", d(2020, 1, 1), "860975"),
        ("PT_06", d(2020, 1, 1), "860975"),
        # PT_07: latest is 2020-02-01, earliest is 2020-01-10 -> MUST use earliest!
        ("PT_07", d(2020, 2, 1), "860975"),
        ("PT_07", d(2020, 1, 10), "860975"),
        ("PT_09", d(2020, 1, 1), "860975"),
        ("PT_10", d(2020, 1, 1), "860975"),
        ("PT_12", d(2020, 1, 1), "860975"),
        ("PT_13", d(2020, 1, 1), "860975"),
        ("PT_14", d(2020, 1, 1), "860975"),
        ("PT_16", None, "860975"),  # missing START date
        ("PT_17", d(2020, 1, 1), "860975"),
        ("PT_18", d(2020, 1, 1), "860975"),
        ("PT_19", d(2020, 1, 1), "860975"),
        ("PT_20", d(2020, 1, 1), "860975"),
        ("PT_21", d(2020, 1, 1), "860975"),
    ]

    observations = [
        ("PT_01", d(2020, 6, 1), "4548-4", "numeric", 6.2, "%"),
        ("PT_02", d(2020, 6, 1), "4548-4", "numeric", 6.1, "%"),
        ("PT_03", d(2020, 6, 1), "4548-4", "numeric", 7.0, "%"),
        ("PT_04", d(2020, 6, 1), "4548-4", "numeric", 7.0, "%"),
        ("PT_05", d(2020, 6, 1), "4548-4", "numeric", 5.8, "%"),
        # PT_06: 3 qualifying HbA1c observations + 1 low -> counted ONCE
        ("PT_06", d(2020, 2, 1), "4548-4", "numeric", 5.2, "%"),
        ("PT_06", d(2020, 3, 1), "4548-4", "numeric", 6.5, "%"),
        ("PT_06", d(2020, 4, 1), "4548-4", "numeric", 7.1, "%"),
        ("PT_06", d(2020, 5, 1), "4548-4", "numeric", 8.0, "%"),
        # PT_07: between earliest (Jan 10) and latest (Feb 1) metformin -> MUST qualify!
        ("PT_07", d(2020, 1, 15), "4548-4", "numeric", 6.0, "%"),
        # PT_09: exactly 5.7 -> MUST NOT qualify
        ("PT_09", d(2020, 6, 1), "4548-4", "numeric", 5.7, "%"),
        # PT_10: below 5.7 -> MUST NOT qualify
        ("PT_10", d(2020, 6, 1), "4548-4", "numeric", 5.69, "%"),
        # PT_12: same day as metformin -> MUST NOT qualify
        ("PT_12", d(2020, 1, 1), "4548-4", "numeric", 7.5, "%"),
        # PT_13: 1 day after metformin -> MUST qualify
        ("PT_13", d(2020, 1, 2), "4548-4", "numeric", 5.71, "%"),
        # PT_14: before metformin only -> MUST NOT qualify
        ("PT_14", d(2019, 12, 31), "4548-4", "numeric", 8.5, "%"),
        # PT_16: missing metformin start
        ("PT_16", d(2020, 6, 1), "4548-4", "numeric", 7.0, "%"),
        # PT_17: missing obs date
        ("PT_17", None, "4548-4", "numeric", 7.0, "%"),
        # PT_18: wrong LOINC code
        ("PT_18", d(2020, 6, 1), "2339-0", "numeric", 150.0, "%"),
        # PT_19: wrong unit
        ("PT_19", d(2020, 6, 1), "4548-4", "numeric", 42.0, "mmol/mol"),
        # PT_20: non-numeric / non-finite
        ("PT_20", d(2020, 6, 1), "4548-4", "text", None, "%"),
        ("PT_20", d(2020, 6, 2), "4548-4", "numeric", math.nan, "%"),
        ("PT_20", d(2020, 6, 3), "4548-4", "numeric", math.inf, "%"),
        # PT_21: exact duplicate qualifying obs -> counted ONCE
        ("PT_21", d(2020, 6, 1), "4548-4", "numeric", 6.4, "%"),
        ("PT_21", d(2020, 6, 1), "4548-4", "numeric", 6.4, "%"),
    ]

    db_path = _create_synthetic_clean_db(tmp_path / "synth_clean.duckdb", patients, conditions, medications, observations)
    report_path = tmp_path / "synth_research.json"
    report = run_research_query(db_path, report_path)

    assert report.validation_status == "PASSED"
    assert report.verification_agreed is True
    assert report.primary_sql_count == 7
    assert report.independent_verification_count == 7
    assert report.diagnostics_raw.total_qualifying_hba1c_observations == 10  # 1+1+3+1+1+2+1 -> confirms dedup!
    assert report.diagnostics_raw.distinct_adult_t2d_metformin_with_same_day_hba1c_gt_5_7_only == 1
    assert report.diagnostics_raw.distinct_adult_t2d_metformin_with_hba1c_eq_5_7_after_metformin == 1

    # Confirm small diagnostic counts (< 10) are suppressed in public JSON report, AND zero pseudo IDs appear!
    pub = json.loads(report_path.read_text(encoding="utf-8"))
    assert pub["intermediate_diagnostics"]["distinct_adult_t2d_metformin_with_same_day_hba1c_gt_5_7_only"]["suppressed"] is True
    rep_blob = json.dumps(pub)
    for pid, _ in patients:
        assert pid not in rep_blob


def test_rejects_staging_database(tmp_path: Path) -> None:
    stg_db = PROJECT_ROOT / "outputs" / "clintrace_staging.duckdb"
    if not stg_db.exists():
        pytest.skip("Staging DB not present")
    with pytest.raises(ValueError, match="clean_patients"):
        run_research_query(stg_db, None)


def test_real_clean_database_research_query_and_immutability(tmp_path: Path) -> None:
    clean_db = PROJECT_ROOT / "outputs" / "clintrace_clean.duckdb"
    if not clean_db.exists():
        pytest.skip("Clean DB not present")

    hash_before = hashlib.sha256(clean_db.read_bytes()).hexdigest()
    report_path = tmp_path / "real_research_report.json"

    report = run_research_query(clean_db, report_path)
    assert report.validation_status == "PASSED"
    assert report.verification_agreed is True
    assert report.primary_sql_count == report.independent_verification_count
    assert report.qualifying_patient_count > 0

    # Clean DB MUST remain byte-for-byte unchanged
    assert hashlib.sha256(clean_db.read_bytes()).hexdigest() == hash_before

    # Confirm NO pseudonymous patient IDs (`PT_...`) appear in the research report
    rep_text = report_path.read_text(encoding="utf-8")
    assert "PT_" not in rep_text
    assert "observational" in rep_text.lower()

