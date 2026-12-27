"""Comprehensive automated tests for Phase 3 Privacy Engine (all 18 scenarios)."""

from __future__ import annotations

import csv
import datetime as dt
import hashlib
import json
import os
import stat
import subprocess
from pathlib import Path

import duckdb
import pytest

from clintrace.config import PROJECT_ROOT, TABLE_SCHEMA_MAP
from clintrace.ingestion import run_ingestion
from clintrace.normalization import run_normalization
from clintrace.privacy import (
    CLEAN_SCHEMAS,
    FORBIDDEN_COLUMN_NAMES,
    PSEUDO_KEY_ENV_VAR,
    compute_age_years,
    load_or_create_secret_key,
    pseudonymize_patient_id,
    run_privacy_engine,
)


def _write_csv(path: Path, header: list[str], rows: list[list[str]]) -> None:
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(header)
        writer.writerows(rows)


def _build_synthetic_staging(tmp_path: Path) -> Path:
    data_dir = tmp_path / "synth_data"
    data_dir.mkdir(parents=True, exist_ok=True)

    # Patients designed to test:
    # - p-bday-before: 18th birthday is 1 day AFTER first metformin -> age 17
    # - p-bday-on:     18th birthday is SAME day as first metformin -> age 18
    # - p-leap:        born 2000-02-29; first metformin 2018-02-28 -> age 17
    # - p-leap-after:  born 2000-02-29; first metformin 2018-03-01 -> age 18
    # - p-no-met:      no metformin rows -> age_at_first_metformin = NULL
    # - p-dup-ssn:     shares SSN with p-bday-before to prove pseudonym derives from Id, NOT SSN!
    def prow(pid: str, birth: str, ssn: str, first: str, last: str, addr: str, death: str = "") -> list[str]:
        return [
            pid, birth, death, ssn, f"DRV-{pid}", f"PSP-{pid}", "Ms.", first, last, "Jr.", "MaidenX",
            "M", "white", "nonhispanic", "F", "Springfield MA US", addr, "Boston",
            "Massachusetts", "Suffolk County", "02101", "42.3601", "-71.0589", "1234.5", "678.9",
        ]

    _write_csv(
        data_dir / "patients.csv",
        list(TABLE_SCHEMA_MAP["patients"].required_columns),
        [
            prow("p-bday-before", "2002-05-10", "900-00-0001", "AlphaOne", "SecretLast", "10 Hidden St"),
            prow("p-bday-on", "2002-05-10", "900-00-0002", "BetaTwo", "HiddenName", "20 Hidden Ave"),
            prow("p-leap", "2000-02-29", "900-00-0003", "GammaThree", "LeapLast", "30 Leap Rd"),
            prow("p-leap-after", "2000-02-29", "900-00-0004", "DeltaFour", "LeapLast2", "40 Leap Blvd"),
            prow("p-no-met", "1975-01-15", "900-00-0005", "EpsilonFive", "NoMetLast", "50 Quiet Ct", "2021-01-01"),
            prow("p-dup-ssn", "1985-06-01", "900-00-0001", "ZetaSix", "DupSsnLast", "60 Shared Ln"),
        ],
    )
    _write_csv(
        data_dir / "conditions.csv",
        list(TABLE_SCHEMA_MAP["conditions"].required_columns),
        [
            ["2020-05-01", "", "p-bday-before", "enc-c1", "44054006", "Diabetes"],
            ["2020-05-01", "", "p-bday-on", "enc-c2", "44054006", "Diabetes"],
            ["2018-02-01", "", "p-leap", "enc-c3", "44054006", "Diabetes"],
            ["2018-02-01", "", "p-leap-after", "enc-c4", "44054006", "Diabetes"],
        ],
    )
    _write_csv(
        data_dir / "medications.csv",
        list(TABLE_SCHEMA_MAP["medications"].required_columns),
        [
            ["2020-05-09T18:30:00Z", "", "p-bday-before", "payer-A", "enc-m1", "860975", "24 HR Metformin hydrochloride 500 MG Extended Release Oral Tablet", "10", "0", "1", "10", "44054006", "Diabetes"],
            ["2020-05-10T10:00:00Z", "", "p-bday-on", "payer-A", "enc-m2", "860975", "24 HR Metformin hydrochloride 500 MG Extended Release Oral Tablet", "10", "0", "1", "10", "44054006", "Diabetes"],
            ["2020-06-01T10:00:00Z", "", "p-bday-on", "payer-A", "enc-m3", "860975", "24 HR Metformin hydrochloride 500 MG Extended Release Oral Tablet", "10", "0", "1", "10", "44054006", "Diabetes"],
            ["2018-02-28T10:00:00Z", "", "p-leap", "payer-B", "enc-m4", "860975", "24 HR Metformin hydrochloride 500 MG Extended Release Oral Tablet", "10", "0", "1", "10", "44054006", "Diabetes"],
            ["2018-03-01T10:00:00Z", "", "p-leap-after", "payer-B", "enc-m5", "860975", "24 HR Metformin hydrochloride 500 MG Extended Release Oral Tablet", "10", "0", "1", "10", "44054006", "Diabetes"],
            ["2019-01-01T10:00:00Z", "", "p-no-met", "payer-B", "enc-m6", "197361", "Amlodipine 5 MG Oral Tablet", "5", "0", "1", "5", "", ""],
            ["2020-01-01T10:00:00Z", "", "p-dup-ssn", "payer-B", "enc-m7", "860975", "24 HR Metformin hydrochloride 500 MG Extended Release Oral Tablet", "10", "0", "1", "10", "44054006", "Diabetes"],
        ],
    )
    _write_csv(
        data_dir / "observations.csv",
        list(TABLE_SCHEMA_MAP["observations"].required_columns),
        [
            ["2020-05-15T10:00:00Z", "p-bday-before", "enc-o1", "4548-4", "HbA1c", "6.5", "%", "numeric"],
            ["2020-05-15T10:00:00Z", "p-bday-on", "enc-o2", "4548-4", "HbA1c", "6.9", "%", "numeric"],
            ["2021-01-01T10:00:00Z", "p-no-met", "enc-o3", "69453-9", "Cause of Death", "UniqueCauseNote", "null", "text"],
            ["2021-01-02T10:00:00Z", "p-dup-ssn", "enc-o4", "29303009", "Electrocardiographic procedure", "UniqueEcgBlob", "", "text"],
        ],
    )

    stg_db = tmp_path / "staging.duckdb"
    run_ingestion(data_dir, stg_db)
    run_normalization(stg_db)
    return stg_db


def test_hmac_stability_different_key_and_uniqueness() -> None:
    key_a = bytes.fromhex("a" * 64)
    key_b = bytes.fromhex("b" * 64)
    p1_a1 = pseudonymize_patient_id("patient-123", key_a)
    p1_a2 = pseudonymize_patient_id("patient-123", key_a)
    p1_b = pseudonymize_patient_id("patient-123", key_b)
    p2_a = pseudonymize_patient_id("patient-456", key_a)

    assert p1_a1.startswith("PT_") and len(p1_a1) == 35
    assert p1_a1 == p1_a2           # 1. Stable HMAC
    assert p1_a1 != p1_b            # 2. Different key -> different pseudonym
    assert p1_a1 != p2_a            # 3. Distinct inputs -> distinct pseudonyms


def test_key_generation_permissions_and_env_override(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(PSEUDO_KEY_ENV_VAR, raising=False)
    key_file = tmp_path / "secrets" / "pseudonym.key"
    k1, src1 = load_or_create_secret_key(key_path=key_file)
    assert src1 == "generated_local_key_file"
    assert len(k1) == 32
    assert key_file.exists()
    mode = stat.S_IMODE(key_file.stat().st_mode)
    assert mode == 0o600

    k2, src2 = load_or_create_secret_key(key_path=key_file)
    assert src2 == "local_key_file"
    assert k1 == k2

    monkeypatch.setenv(PSEUDO_KEY_ENV_VAR, "01" * 32)
    k3, src3 = load_or_create_secret_key(key_path=key_file)
    assert src3 == "env_override"
    assert k3 == bytes.fromhex("01" * 32)
    assert k3 != k1


def test_age_calculation_birthday_and_leap_year_boundaries() -> None:
    assert compute_age_years(dt.date(2002, 5, 10), dt.date(2020, 5, 9)) == 17   # day before birthday
    assert compute_age_years(dt.date(2002, 5, 10), dt.date(2020, 5, 10)) == 18  # exact birthday
    assert compute_age_years(dt.date(2002, 5, 10), dt.date(2020, 5, 11)) == 18  # day after birthday
    assert compute_age_years(dt.date(2000, 2, 29), dt.date(2018, 2, 28)) == 17  # leap-day birth, non-leap Feb 28
    assert compute_age_years(dt.date(2000, 2, 29), dt.date(2018, 3, 1)) == 18   # leap-day birth, non-leap Mar 1
    assert compute_age_years(dt.date(2000, 2, 29), dt.date(2020, 2, 29)) == 20  # leap-day exact match


def test_synthetic_privacy_engine_all_safeguards_and_idempotency(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stg_db = _build_synthetic_staging(tmp_path)
    stg_hash_before = hashlib.sha256(stg_db.read_bytes()).hexdigest()

    key_hex = "ab" * 32
    monkeypatch.setenv(PSEUDO_KEY_ENV_VAR, key_hex)
    clean_db = tmp_path / "clean.duckdb"
    report_path = tmp_path / "privacy_report.json"

    report1 = run_privacy_engine(stg_db, clean_db, key_path=tmp_path / "unused.key", report_path=report_path)
    assert report1.status == "SUCCESS"
    assert report1.is_anonymized is False
    assert report1.patients_pseudonymized == 6
    assert report1.duplicate_pseudonyms_found == 0
    assert report1.patients_with_derived_metformin_age == 5
    assert report1.patients_without_metformin_age == 1
    assert report1.referential_integrity_passed is True
    assert report1.schema_leakage_passed is True
    assert report1.value_leakage_passed is True
    assert report1.secret_leakage_passed is True
    assert report1.reproducibility_check_passed is True

    # 17. Raw staging DB MUST remain byte-for-byte unchanged
    assert hashlib.sha256(stg_db.read_bytes()).hexdigest() == stg_hash_before

    # Verify schemas, forbidden columns, derived ages, uniqueness, FK integrity, value & text-minimization
    key_bytes = bytes.fromhex(key_hex)
    con = duckdb.connect(str(clean_db), read_only=True)
    try:
        for tbl, expected_cols in CLEAN_SCHEMAS.items():
            actual_cols = tuple(r[0] for r in con.execute(f"DESCRIBE {tbl}").fetchall())
            assert actual_cols == expected_cols
            assert not (set(c.lower() for c in actual_cols) & FORBIDDEN_COLUMN_NAMES)

        # Confirm NO mapping table exists in clean DB
        tables = {r[0] for r in con.execute("SELECT table_name FROM information_schema.tables").fetchall()}
        assert tables == set(CLEAN_SCHEMAS.keys()) | {"privacy_metadata"}

        # Check derived ages (via HMAC lookup in test only — never prints PII)
        age_map = dict(con.execute("SELECT patient_pseudo_id, age_at_first_metformin FROM clean_patients").fetchall())
        assert age_map[pseudonymize_patient_id("p-bday-before", key_bytes)] == 17  # 18:30:00Z stayed 2020-05-09!
        assert age_map[pseudonymize_patient_id("p-bday-on", key_bytes)] == 18
        assert age_map[pseudonymize_patient_id("p-leap", key_bytes)] == 17
        assert age_map[pseudonymize_patient_id("p-leap-after", key_bytes)] == 18
        assert age_map[pseudonymize_patient_id("p-no-met", key_bytes)] is None

        # Confirm p-bday-before and p-dup-ssn got DIFFERENT pseudonyms despite identical SSN
        assert pseudonymize_patient_id("p-bday-before", key_bytes) != pseudonymize_patient_id("p-dup-ssn", key_bytes)

        # Confirm unique pseudonyms and reconciliation
        assert con.execute("SELECT COUNT(*), COUNT(DISTINCT patient_pseudo_id) FROM clean_patients").fetchone() == (6, 6)
        assert con.execute("SELECT COUNT(*) FROM clean_conditions").fetchone()[0] == 4
        assert con.execute("SELECT COUNT(*) FROM clean_medications").fetchone()[0] == 7
        assert con.execute("SELECT COUNT(*) FROM clean_observations").fetchone()[0] == 4

        # Confirm free-text notes & cause of death dropped (minimization!)
        obs_cols = {r[0] for r in con.execute("DESCRIBE clean_observations").fetchall()}
        assert "value_text" not in obs_cols and "text_value" not in obs_cols and "value_raw" not in obs_cols

        # Confirm no secret or sensitive values anywhere in report JSON
        rep_text = report_path.read_text(encoding="utf-8")
        assert key_hex not in rep_text
        assert key_hex[:16] not in rep_text
        for token in [
            "AlphaOne", "BetaTwo", "SecretLast", "900-00-0001", "10 Hidden St",
            "p-bday-before", "p-no-met", "enc-c1", "payer-A", "UniqueCauseNote", "UniqueEcgBlob",
        ]:
            assert token not in rep_text
    finally:
        con.close()

    # 15. Rerun idempotency: same key -> identical rows, zero duplicates
    report2 = run_privacy_engine(stg_db, clean_db, key_path=tmp_path / "unused.key", report_path=report_path)
    assert report2.status == "SUCCESS"
    con2 = duckdb.connect(str(clean_db), read_only=True)
    try:
        assert con2.execute("SELECT COUNT(*) FROM clean_patients").fetchone()[0] == 6
        assert con2.execute("SELECT COUNT(*) FROM clean_conditions").fetchone()[0] == 4
        assert con2.execute("SELECT COUNT(*) FROM clean_medications").fetchone()[0] == 7
        assert con2.execute("SELECT COUNT(*) FROM clean_observations").fetchone()[0] == 4
    finally:
        con2.close()


def test_git_ignores_secret_key_and_clean_db() -> None:
    for rel in ("secrets/pseudonym.key", "outputs/clintrace_clean.duckdb", "outputs/privacy_report.json"):
        proc = subprocess.run(
            ["git", "check-ignore", "-q", rel],
            cwd=PROJECT_ROOT,
            check=False,
        )
        assert proc.returncode == 0, f"Expected Git to ignore {rel}"


def test_real_dataset_privacy_engine_if_available(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    real_stg = PROJECT_ROOT / "outputs" / "clintrace_staging.duckdb"
    if not real_stg.exists():
        pytest.skip("Real staging DuckDB not present")

    monkeypatch.setenv(PSEUDO_KEY_ENV_VAR, "cd" * 32)
    clean_db = tmp_path / "real_clean.duckdb"
    report_path = tmp_path / "real_privacy_report.json"

    report = run_privacy_engine(real_stg, clean_db, key_path=tmp_path / "unused.key", report_path=report_path)
    assert report.status == "SUCCESS"
    assert report.patients_pseudonymized == 3539
    assert report.duplicate_pseudonyms_found == 0
    assert report.patients_with_derived_metformin_age == 215
    assert report.patients_without_metformin_age == 3539 - 215
    assert report.referential_integrity_passed is True
    assert report.schema_leakage_passed is True
    assert report.value_leakage_passed is True
    assert report.secret_leakage_passed is True
    assert report.reproducibility_check_passed is True

    by_clean = {r.clean_table: r for r in report.table_reconciliation}
    assert by_clean["clean_patients"].clean_rows == 3539
    assert by_clean["clean_conditions"].clean_rows == 35874
    assert by_clean["clean_medications"].clean_rows == 371210
    assert by_clean["clean_observations"].clean_rows == 1479160

