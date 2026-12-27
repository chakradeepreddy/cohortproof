"""Automated tests for Phase 5 Privacy-Preserving Aggregate Query API (post-audit)."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
from pathlib import Path

import duckdb
import pytest
from fastapi.testclient import TestClient

from clintrace.api import create_app
from clintrace.config import PROJECT_ROOT


def _make_api_test_db(db_path: Path) -> Path:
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
            CREATE TABLE clean_observations (
                patient_pseudo_id VARCHAR NOT NULL,
                obs_date DATE NOT NULL,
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
        # 12 patients:
        # - Common diagnosis (44054006): 12 patients (>= 10 -> disclosed)
        # - Rare diagnosis (99999999): 3 patients (< 10 -> omitted from breakdown, 403 targeted)
        # - Common drug (860975 metformin): 12 patients (>= 10 -> disclosed)
        # - Rare drug (1373463 canagliflozin): 2 patients (< 10 -> omitted from breakdown, 403 targeted)
        # - Boundary drug (555555 exact 9 patients): omitted / 403
        # - Boundary drug (666666 exact 10 patients): disclosed / 200
        # - Boundary lab (77777-9 exact 9 patients): omitted / 403
        # - Boundary lab (77777-0 exact 10 patients): disclosed / 200
        # - Globulin g/L (12 patients -> disclosed with warning) vs g/dL (2 patients -> omitted / 403)
        for i in range(12):
            pid = f"PT_{i:04d}"
            con.execute("INSERT INTO clean_patients VALUES (?, 40)", [pid])
            con.execute(
                "INSERT INTO clean_conditions VALUES (?, ?, NULL, FALSE, '44054006', 'Diabetes')",
                [pid, dt.date(2020, 1, 1)],
            )
            con.execute(
                "INSERT INTO clean_medications VALUES (?, ?, NULL, FALSE, NULL, '860975', 'metformin', 'EXACT_CODE_MAP', FALSE)",
                [pid, dt.date(2020, 2, 1)],
            )
            con.execute(
                "INSERT INTO clean_observations VALUES (?, ?, '4548-4', 'HbA1c', 'numeric', ?, '%', 'VALID', TRUE, FALSE)",
                [pid, dt.date(2020, 3, 1), 6.0 + (i * 0.1)],
            )
            con.execute(
                "INSERT INTO clean_observations VALUES (?, ?, '10834-0', 'Globulin', 'numeric', ?, 'g/L', 'AMBIGUOUS_UNIT_LABEL', FALSE, FALSE)",
                [pid, dt.date(2020, 3, 2), 2.5 + (i * 0.05)],
            )
            if i < 2:
                con.execute(
                    "INSERT INTO clean_observations VALUES (?, ?, '10834-0', 'Globulin', 'numeric', 3.3, 'g/dL', 'AMBIGUOUS_UNIT_LABEL', FALSE, FALSE)",
                    [pid, dt.date(2020, 3, 3)],
                )
            if i < 3:
                con.execute(
                    "INSERT INTO clean_conditions VALUES (?, ?, NULL, FALSE, '99999999', 'Rare Test Condition')",
                    [pid, dt.date(2020, 1, 2)],
                )
            if i < 2:
                con.execute(
                    "INSERT INTO clean_medications VALUES (?, ?, NULL, FALSE, NULL, '1373463', 'canagliflozin', 'EXACT_CODE_MAP', FALSE)",
                    [pid, dt.date(2020, 2, 2)],
                )
            if i < 9:
                con.execute(
                    "INSERT INTO clean_medications VALUES (?, ?, NULL, FALSE, NULL, '555555', 'boundary_nine', 'RULE_CLEANED', FALSE)",
                    [pid, dt.date(2020, 2, 3)],
                )
                con.execute(
                    "INSERT INTO clean_observations VALUES (?, ?, '77777-9', 'RareLabNine', 'numeric', ?, 'mg/dL', 'VALID', TRUE, FALSE)",
                    [pid, dt.date(2020, 3, 4), 10.0 + i],
                )
            if i < 10:
                con.execute(
                    "INSERT INTO clean_medications VALUES (?, ?, NULL, FALSE, NULL, '666666', 'boundary_ten', 'RULE_CLEANED', FALSE)",
                    [pid, dt.date(2020, 2, 4)],
                )
                con.execute(
                    "INSERT INTO clean_observations VALUES (?, ?, '77777-0', 'LabTen', 'numeric', ?, 'mg/dL', 'VALID', TRUE, FALSE)",
                    [pid, dt.date(2020, 3, 5), 20.0 + i],
                )
    finally:
        con.close()
    return db_path


def _assert_no_suppression_hints(payload: dict) -> None:
    """Assert breakdown payloads never expose suppressed-group counts or labels."""
    assert "suppressed_groups" not in payload
    for item in payload.get("results", []):
        assert "suppressed" not in item
        assert "suppression_reason" not in item


def test_startup_rejects_missing_staging_and_threshold_below_10(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        create_app(db_path=tmp_path / "missing.duckdb")

    db = _make_api_test_db(tmp_path / "valid.duckdb")
    with pytest.raises(ValueError, match="less than 10"):
        create_app(db_path=db, min_cohort_size=5)
    with pytest.raises(ValueError, match="less than 10"):
        create_app(db_path=db, min_cohort_size=9)
    with pytest.raises(ValueError, match="less than 10"):
        create_app(db_path=db, min_cohort_size=1)

    # Exact minimum (10) and higher (15) MUST be accepted
    assert create_app(db_path=db, min_cohort_size=10) is not None
    assert create_app(db_path=db, min_cohort_size=15) is not None

    stg_db = PROJECT_ROOT / "outputs" / "clintrace_staging.duckdb"
    if stg_db.exists():
        with pytest.raises(ValueError, match="clean_patients"):
            create_app(db_path=stg_db)


def test_no_suppressed_group_metadata_leakage_across_all_breakdowns(tmp_path: Path) -> None:
    db = _make_api_test_db(tmp_path / "api_synth.duckdb")
    client = TestClient(create_app(db_path=db, min_cohort_size=10))

    # Diagnoses breakdown: ONLY 44054006 (12) returned; ZERO trace of 99999999 / Rare Test Condition!
    d_all = client.get("/aggregate/diagnoses")
    assert d_all.status_code == 200
    d_body = d_all.json()
    _assert_no_suppression_hints(d_body)
    assert d_body["returned_groups"] == 1
    d_blob = json.dumps(d_body)
    assert "99999999" not in d_blob
    assert "Rare Test Condition" not in d_blob
    assert d_body["results"][0]["diagnosis_code"] == "44054006"

    # Targeted rare diagnosis -> generic HTTP 403 COHORT_SUPPRESSED with no metadata/count
    d_rare = client.get("/aggregate/diagnoses", params={"code": "99999999"})
    assert d_rare.status_code == 403
    d_rare_blob = json.dumps(d_rare.json())
    assert d_rare.json()["detail"]["error"] == "COHORT_SUPPRESSED"
    assert "99999999" not in d_rare_blob
    assert "Rare Test Condition" not in d_rare_blob

    # Medications breakdown: ONLY metformin (12) and boundary_ten (10) returned;
    # ZERO trace of canagliflozin (2) or boundary_nine (9)!
    m_all = client.get("/aggregate/medications")
    assert m_all.status_code == 200
    m_body = m_all.json()
    _assert_no_suppression_hints(m_body)
    assert m_body["returned_groups"] == 2
    m_blob = json.dumps(m_body)
    for forbidden in ("1373463", "canagliflozin", "555555", "boundary_nine"):
        assert forbidden not in m_blob

    # Medication boundary: 9 -> 403; 10 -> 200
    assert client.get("/aggregate/medications", params={"code": "555555"}).status_code == 403
    assert client.get("/aggregate/medications", params={"generic_name": "canagliflozin"}).status_code == 403
    m10 = client.get("/aggregate/medications", params={"code": "666666"})
    assert m10.status_code == 200
    assert m10.json()["results"][0]["distinct_patient_count"] == 10

    # Labs breakdown: Globulin g/L (12), HbA1c (12), LabTen (10) returned;
    # ZERO trace of Globulin g/dL (2) or RareLabNine (9)!
    l_all = client.get("/aggregate/labs")
    assert l_all.status_code == 200
    l_body = l_all.json()
    _assert_no_suppression_hints(l_body)
    assert l_body["returned_groups"] == 3
    l_blob = json.dumps(l_body)
    for forbidden in ('"g/dL"', "77777-9", "RareLabNine"):
        assert forbidden not in l_blob
    assert all(
        not (r["observation_code"] == "10834-0" and r["normalized_unit"] == "g/dL")
        for r in l_body["results"]
    )

    # Globulin filtered breakdown reveals ONLY g/L (12), never g/dL (2)
    labs_glob = client.get("/aggregate/labs", params={"code": "10834-0"})
    assert labs_glob.status_code == 200
    _assert_no_suppression_hints(labs_glob.json())
    assert labs_glob.json()["returned_groups"] == 1
    assert labs_glob.json()["results"][0]["normalized_unit"] == "g/L"
    assert labs_glob.json()["results"][0]["unit_safety_warning"] is not None
    assert "min_value" not in labs_glob.json()["results"][0]
    assert "max_value" not in labs_glob.json()["results"][0]

    # Targeted lab unit < 10 -> HTTP 403
    assert client.get("/aggregate/labs", params={"code": "10834-0", "unit": "g/dL"}).status_code == 403

    # Lab boundary: 9 -> 403; 10 -> 200
    l9 = client.get("/aggregate/labs", params={"code": "77777-9"})
    assert l9.status_code == 403
    assert "RareLabNine" not in json.dumps(l9.json())
    l10 = client.get("/aggregate/labs", params={"code": "77777-0"})
    assert l10.status_code == 200
    assert l10.json()["results"][0]["distinct_patient_count"] == 10

    # Targeted lab threshold producing < 10 patients -> HTTP 403
    assert client.get("/aggregate/labs", params={"code": "4548-4", "gt": 6.8}).status_code == 403

    # Validation errors & SQL injection safety
    assert client.get("/aggregate/labs", params={"gt": 7.0, "lt": 6.0}).status_code == 422
    assert client.get("/aggregate/diagnoses", params={"limit": 0}).status_code == 422
    inj = client.get("/aggregate/diagnoses", params={"code": "' OR '1'='1; DROP TABLE clean_patients;--"})
    assert inj.status_code == 200
    assert inj.json()["results"] == []


def _make_research_count_db(db_path: Path, qualifying_count: int) -> Path:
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
            CREATE TABLE clean_observations (
                patient_pseudo_id VARCHAR NOT NULL,
                obs_date DATE NOT NULL,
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
        for i in range(qualifying_count):
            pid = f"PT_{i:04d}"
            con.execute("INSERT INTO clean_patients VALUES (?, 45)", [pid])
            con.execute(
                "INSERT INTO clean_conditions VALUES (?, ?, NULL, FALSE, '44054006', 'Diabetes')",
                [pid, dt.date(2020, 1, 1)],
            )
            con.execute(
                "INSERT INTO clean_medications VALUES (?, ?, NULL, FALSE, NULL, '860975', 'metformin', 'EXACT_CODE_MAP', FALSE)",
                [pid, dt.date(2020, 2, 1)],
            )
            con.execute(
                "INSERT INTO clean_observations VALUES (?, ?, '4548-4', 'HbA1c', 'numeric', 6.5, '%', 'VALID', TRUE, FALSE)",
                [pid, dt.date(2020, 3, 1)],
            )
    finally:
        con.close()
    return db_path


EXPECTED_PUBLIC_RESEARCH_KEYS = {
    "research_question",
    "clinical_codes",
    "qualifying_patient_count",
    "verification_agreed",
    "verification_method",
    "observational_disclaimer",
    "pipeline_version",
    "min_cohort_size",
}


def test_research_endpoint_suppression_boundaries_and_minimal_payload(tmp_path: Path) -> None:
    # Final count 0 -> HTTP 403 COHORT_SUPPRESSED
    client_0 = TestClient(create_app(db_path=_make_research_count_db(tmp_path / "r0.duckdb", 0)))
    r0 = client_0.get("/research/metformin-hba1c")
    assert r0.status_code == 403
    assert r0.json()["detail"]["error"] == "COHORT_SUPPRESSED"

    # Final count 9 -> HTTP 403 COHORT_SUPPRESSED
    client_9 = TestClient(create_app(db_path=_make_research_count_db(tmp_path / "r9.duckdb", 9)))
    r9 = client_9.get("/research/metformin-hba1c")
    assert r9.status_code == 403
    assert r9.json()["detail"]["error"] == "COHORT_SUPPRESSED"

    # Final count 10 -> HTTP 200 with exact minimal fields ONLY
    client_10 = TestClient(create_app(db_path=_make_research_count_db(tmp_path / "r10.duckdb", 10)))
    r10 = client_10.get("/research/metformin-hba1c")
    assert r10.status_code == 200
    body = r10.json()
    assert set(body.keys()) == EXPECTED_PUBLIC_RESEARCH_KEYS
    assert body["qualifying_patient_count"] == 10
    assert body["verification_agreed"] is True
    assert body["min_cohort_size"] == 10
    assert "intermediate_diagnostics" not in body
    assert "primary_sql_count" not in body
    assert "independent_verification_count" not in body
    assert "PT_" not in json.dumps(body)


def test_real_clean_database_api_leakage_and_immutability() -> None:
    clean_db = PROJECT_ROOT / "outputs" / "clintrace_clean.duckdb"
    if not clean_db.exists():
        pytest.skip("Clean DB not present")

    hash_before = hashlib.sha256(clean_db.read_bytes()).hexdigest()
    client = TestClient(create_app(db_path=clean_db, min_cohort_size=10))

    h = client.get("/health")
    pol = client.get("/privacy/policy")
    res = client.get("/research/metformin-hba1c")
    diags = client.get("/aggregate/diagnoses", params={"limit": 200})
    meds = client.get("/aggregate/medications", params={"limit": 200})
    labs = client.get("/aggregate/labs", params={"limit": 200})
    rare_drug = client.get("/aggregate/medications", params={"code": "1373463"})
    glob = client.get("/aggregate/labs", params={"code": "10834-0"})
    egfr = client.get("/aggregate/labs", params={"code": "33914-3"})
    hba1c = client.get("/aggregate/labs", params={"code": "4548-4"})
    t2d = client.get("/aggregate/diagnoses", params={"code": "44054006"})

    # Health & policy
    assert h.status_code == 200 and h.json()["database_mode"] == "read_only"
    assert pol.status_code == 200 and pol.json()["suppressed_group_metadata_disclosed"] is False

    # Research endpoint: exact verified count 66, verification agrees, minimal fields ONLY!
    assert res.status_code == 200
    rbody = res.json()
    assert set(rbody.keys()) == EXPECTED_PUBLIC_RESEARCH_KEYS
    assert rbody["qualifying_patient_count"] == 66
    assert rbody["verification_agreed"] is True
    assert rbody["min_cohort_size"] == 10
    assert "intermediate_diagnostics" not in rbody
    assert "primary_sql_count" not in rbody
    assert "independent_verification_count" not in rbody
    assert "suppressed" not in json.dumps(rbody).lower()

    # All breakdowns: zero counts < 10, zero suppression labels/counts, zero rare drug metadata!
    for resp in (diags, meds, labs):
        assert resp.status_code == 200
        body = resp.json()
        _assert_no_suppression_hints(body)
        assert body["returned_groups"] == len(body["results"])
        for item in body["results"]:
            assert item["distinct_patient_count"] >= 10

    assert "1373463" not in json.dumps(meds.json())
    assert "canagliflozin" not in json.dumps(meds.json())
    assert rare_drug.status_code == 403
    assert "1373463" not in json.dumps(rare_drug.json())

    # Unit safety preserved for Globulin (g/L: 1065, g/dL: 10) and eGFR
    assert set(r["normalized_unit"] for r in glob.json()["results"]) == {"g/L", "g/dL"}
    assert glob.json()["results"][0]["include_in_combined_unit_agg"] is False
    assert glob.json()["results"][0]["unit_safety_warning"] is not None
    assert set(r["normalized_unit"] for r in egfr.json()["results"]) == {"mL/min", "mL/min/{1.73_m2}"}
    assert hba1c.json()["results"][0]["distinct_patient_count"] == 1786
    assert "min_value" not in hba1c.json()["results"][0] and "max_value" not in hba1c.json()["results"][0]
    assert t2d.json()["results"][0]["distinct_patient_count"] == 382

    # Scan ALL response bodies for PT_ pseudonyms
    for resp in (h, pol, res, diags, meds, labs, rare_drug, glob, egfr, hba1c, t2d):
        assert "PT_" not in json.dumps(resp.json())

    # Cross-check zero original direct identifiers (SSN/names/addresses/patient_ids) from staging
    stg_db = PROJECT_ROOT / "outputs" / "clintrace_staging.duckdb"
    if stg_db.exists():
        con = duckdb.connect(str(stg_db), read_only=True)
        try:
            sample_ids = [r[0] for r in con.execute("SELECT patient_id FROM norm_patients LIMIT 100").fetchall()]
            sample_ssns = [r[0] for r in con.execute("SELECT ssn FROM norm_patients LIMIT 100").fetchall()]
            sample_addrs = [r[0] for r in con.execute("SELECT address FROM norm_patients LIMIT 100").fetchall()]
            sample_names = [
                r[0] for r in con.execute("SELECT first_name || ' ' || last_name FROM norm_patients LIMIT 100").fetchall()
            ]
        finally:
            con.close()
        all_bodies = "\n".join(
            json.dumps(r.json()) for r in (h, pol, res, diags, meds, labs, rare_drug, glob, egfr, hba1c, t2d)
        )
        for token in (*sample_ids, *sample_ssns, *sample_addrs, *sample_names):
            assert token not in all_bodies

    # Clean DB byte-for-byte unchanged
    assert hashlib.sha256(clean_db.read_bytes()).hexdigest() == hash_before
