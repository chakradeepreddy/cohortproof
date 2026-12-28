"""Phase 7: Deterministic Synthetic Date-Shift Invariance Tests.

Strictly uses temporary synthetic CSV fixtures only.
Never reads, modifies, or copies the real clinical dataset.
Never hardcodes any expected answer like 66.
"""

from __future__ import annotations

import csv
import datetime as dt
import hashlib
import json
from pathlib import Path

import pytest

from clintrace.config import TABLE_SCHEMA_MAP
from clintrace.date_shift import (
    DATE_COLUMNS_BY_TABLE,
    DateShiftError,
    compute_patient_offset,
    shift_dataset_csvs,
    shift_iso_date_value,
)
from clintrace.ingestion import run_ingestion
from clintrace.normalization import run_normalization
from clintrace.privacy import compute_age_years, run_privacy_engine
from clintrace.research import ResearchReport, run_research_query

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


def _hash_dir_csvs(data_dir: Path) -> dict[str, str]:
    return {
        schema.filename: hashlib.sha256((data_dir / schema.filename).read_bytes()).hexdigest()
        for schema in TABLE_SCHEMA_MAP.values()
    }


def _patient_row(pid: str, birth: str, death: str = "") -> list[str]:
    return [
        pid, birth, death, f"900-00-{pid[-4:].zfill(4)}", f"DRV-{pid}", f"PSP-{pid}",
        "Mx.", f"First_{pid}", f"Last_{pid}", "", "", "M", "white", "nonhispanic",
        "F", "SynthCity MA US", f"10 {pid} St", "SynthCity", "Massachusetts",
        "Suffolk County", "02101", "42.36", "-71.05", "500.0", "250.0",
    ]


def _build_rich_synthetic_cohort(base_dir: Path) -> Path:
    """Synthetic cohort exercising T2D, metformin, adult/minor, same-day, +1 day, 5.7, leap day, blank death."""
    patients = [
        _patient_row("s001", "1975-06-15", ""),             # T2D before met, HbA1c > 5.7 after (blank death)
        _patient_row("s002", "1982-12-31", "2022-01-02"),   # T2D AFTER met, year-boundary dates, deceased
        _patient_row("s003", "1990-02-28", ""),             # Multiple met rows (uses earliest) + multiple HbA1c
        _patient_row("s004", "2000-05-10", ""),             # Adult, HbA1c strictly 1 day after at 18:30:00Z
        _patient_row("s005", "1968-11-30", ""),             # Multiple obs incl. 5.7 and 5.71 after
        _patient_row("s006", "1980-01-20", ""),             # SAME-DAY HbA1c > 5.7 ONLY (must stay same-day)
        _patient_row("s007", "1979-03-10", ""),             # HbA1c == 5.7 exactly after met
        _patient_row("s008", "2005-08-01", ""),             # Minor (age < 18) at first metformin
        _patient_row("s009", "1977-04-04", ""),             # Prediabetes only (not 44054006)
        _patient_row("s010", "1970-09-09", ""),             # HbA1c before first metformin only
    ]
    conditions = [
        ["2019-01-10", "", "s001", "ec1", "44054006", "Diabetes"],
        ["2021-06-01", "", "s002", "ec2", "44054006", "Diabetes"],
        ["2018-03-01", "", "s003", "ec3", "44054006", "Diabetes"],
        ["2020-12-20", "", "s004", "ec4", "44054006", "Diabetes"],
        ["2019-12-31", "2020-01-05", "s005", "ec5", "44054006", "Diabetes"],
        ["2019-05-01", "", "s006", "ec6", "44054006", "Diabetes"],
        ["2019-05-01", "", "s007", "ec7", "44054006", "Diabetes"],
        ["2019-05-01", "", "s008", "ec8", "44054006", "Diabetes"],
        ["2019-05-01", "", "s009", "ec9", "15777000", "Prediabetes"],
        ["2019-05-01", "", "s010", "ec10", "44054006", "Diabetes"],
    ]
    med_desc = "24 HR Metformin hydrochloride 500 MG Extended Release Oral Tablet"
    medications = [
        ["2020-01-15T18:29:59Z", "", "s001", "pay1", "em1", "860975", med_desc, "10", "0", "1", "10", "44054006", "Diabetes"],
        ["2020-12-31T18:30:00Z", "2021-02-01T10:00:00Z", "s002", "pay1", "em2", "860975", med_desc, "10", "0", "1", "10", "44054006", "Diabetes"],
        ["2020-04-01T10:00:00Z", "", "s003", "pay1", "em3b", "860975", med_desc, "10", "0", "1", "10", "44054006", "Diabetes"],
        ["2020-02-28T23:59:59Z", "2020-03-31T10:00:00Z", "s003", "pay1", "em3a", "860975", med_desc, "10", "0", "1", "10", "44054006", "Diabetes"],
        ["2020-12-31T18:30:00Z", "", "s004", "pay1", "em4", "860975", med_desc, "10", "0", "1", "10", "44054006", "Diabetes"],
        ["2020-01-01T08:00:00Z", "", "s005", "pay1", "em5", "860975", med_desc, "10", "0", "1", "10", "44054006", "Diabetes"],
        ["2020-06-15T06:00:00Z", "", "s006", "pay1", "em6", "860975", med_desc, "10", "0", "1", "10", "44054006", "Diabetes"],
        ["2020-06-15T10:00:00Z", "", "s007", "pay1", "em7", "860975", med_desc, "10", "0", "1", "10", "44054006", "Diabetes"],
        ["2020-06-15T10:00:00Z", "", "s008", "pay1", "em8", "860975", med_desc, "10", "0", "1", "10", "44054006", "Diabetes"],
        ["2020-06-15T10:00:00Z", "", "s009", "pay1", "em9", "860975", med_desc, "10", "0", "1", "10", "44054006", "Diabetes"],
        ["2020-06-15T10:00:00Z", "", "s010", "pay1", "em10", "860975", med_desc, "10", "0", "1", "10", "44054006", "Diabetes"],
    ]
    observations = [
        ["2020-02-20T10:00:00Z", "s001", "eo1", "4548-4", "HbA1c", "6.4", "%", "numeric"],
        ["2021-01-01T18:30:00Z", "s002", "eo2", "4548-4", "HbA1c", "7.1", "%", "numeric"],
        ["2020-03-10T10:00:00Z", "s003", "eo3a", "4548-4", "HbA1c", "6.2", "%", "numeric"],
        ["2020-05-10T10:00:00Z", "s003", "eo3b", "4548-4", "HbA1c", "6.8", "%", "numeric"],
        ["2021-01-01T00:00:01Z", "s004", "eo4", "4548-4", "HbA1c", "5.8", "%", "numeric"],
        ["2020-02-01T10:00:00Z", "s005", "eo5a", "4548-4", "HbA1c", "5.7", "%", "numeric"],
        ["2020-03-01T10:00:00Z", "s005", "eo5b", "4548-4", "HbA1c", "5.71", "%", "numeric"],
        ["2020-06-15T23:59:59Z", "s006", "eo6", "4548-4", "HbA1c", "8.2", "%", "numeric"],
        ["2020-07-01T10:00:00Z", "s007", "eo7", "4548-4", "HbA1c", "5.7", "%", "numeric"],
        ["2020-07-01T10:00:00Z", "s008", "eo8", "4548-4", "HbA1c", "9.0", "%", "numeric"],
        ["2020-07-01T10:00:00Z", "s009", "eo9", "4548-4", "HbA1c", "7.5", "%", "numeric"],
        ["2020-06-14T23:59:59Z", "s010", "eo10", "4548-4", "HbA1c", "8.1", "%", "numeric"],
    ]

    _write_csv(base_dir / "patients.csv", PAT_COLS, patients)
    _write_csv(base_dir / "conditions.csv", COND_COLS, conditions)
    _write_csv(base_dir / "medications.csv", MED_COLS, medications)
    _write_csv(base_dir / "observations.csv", OBS_COLS, observations)
    return base_dir


def _run_full_pipeline(data_dir: Path, work_dir: Path, key_hex: str = "5a" * 32) -> ResearchReport:
    work_dir.mkdir(parents=True, exist_ok=True)
    stg_db = work_dir / "stg.duckdb"
    clean_db = work_dir / "clean.duckdb"
    key_file = work_dir / "pseudonym.key"
    key_file.write_text(key_hex + "\n", encoding="utf-8")

    run_ingestion(data_dir, stg_db)
    run_normalization(stg_db)
    run_privacy_engine(stg_db, clean_db, key_path=key_file, report_path=work_dir / "priv.json")
    return run_research_query(clean_db, work_dir / "research.json")


def _assert_reports_invariant(orig: ResearchReport, shifted: ResearchReport) -> None:
    assert orig.validation_status == "PASSED"
    assert shifted.validation_status == "PASSED"
    assert orig.verification_agreed is True
    assert shifted.verification_agreed is True
    assert shifted.qualifying_patient_count == orig.qualifying_patient_count
    assert shifted.primary_sql_count == orig.primary_sql_count
    assert shifted.independent_verification_count == orig.independent_verification_count
    assert shifted.diagnostics_raw == orig.diagnostics_raw


@pytest.mark.parametrize(
    "raw,offset,expected",
    [
        ("2020-12-31", 1, "2021-01-01"),
        ("2021-01-01", -1, "2020-12-31"),
        ("2020-02-28", 1, "2020-02-29"),
        ("2020-02-29", 1, "2020-03-01"),
        ("2020-03-01", -1, "2020-02-29"),
        ("2020-06-15T18:30:00Z", 30, "2020-07-15T18:30:00Z"),
        ("2020-06-15T18:29:59Z", -30, "2020-05-16T18:29:59Z"),
        ("2020-06-15", 0, "2020-06-15"),
        ("", 120, ""),
    ],
)
def test_shift_iso_date_value_boundaries(raw: str, offset: int, expected: str) -> None:
    shifted, _ = shift_iso_date_value(raw, offset)
    assert shifted == expected


def test_shift_rejects_invalid_offsets_dates_and_same_dir(tmp_path: Path) -> None:
    with pytest.raises(DateShiftError):
        shift_iso_date_value("2020-01-01", True)  # type: ignore[arg-type]
    with pytest.raises(DateShiftError):
        shift_iso_date_value("2020-01-01", 1.5)  # type: ignore[arg-type]
    with pytest.raises(DateShiftError):
        shift_iso_date_value("2021-02-30", 5)
    with pytest.raises(DateShiftError):
        shift_iso_date_value("0001-01-01", -1)
    with pytest.raises(DateShiftError):
        shift_iso_date_value("9999-12-31", 1)

    src = _build_rich_synthetic_cohort(tmp_path / "src")
    with pytest.raises(DateShiftError, match="distinct"):
        shift_dataset_csvs(src, src, uniform_offset_days=10)

    # Nested output_dir inside input_dir -> rejected safely (no directory created).
    nested_out = src / "shifted"
    with pytest.raises(DateShiftError, match="outside input_dir"):
        shift_dataset_csvs(src, nested_out, uniform_offset_days=10)
    assert not nested_out.exists()

    # Nested path containing '..' that still resolves inside input_dir -> rejected safely.
    traversal_nested_out = src / ".." / "src" / "sub" / "shifted"
    with pytest.raises(DateShiftError, match="outside input_dir"):
        shift_dataset_csvs(src, traversal_nested_out, uniform_offset_days=10)
    assert not traversal_nested_out.resolve().exists()

    # Valid sibling output_dir (even sharing prefix 'src_shifted') -> accepted!
    sibling_out = tmp_path / "src_shifted"
    rep = shift_dataset_csvs(src, sibling_out, uniform_offset_days=10)
    assert rep.patients_shifted == 10
    assert (sibling_out / "observations.csv").exists()


@pytest.mark.parametrize("offset_days", [0, 37, -37, 400, -400])
def test_uniform_date_shift_invariance_end_to_end(tmp_path: Path, offset_days: int) -> None:
    src = _build_rich_synthetic_cohort(tmp_path / "src")
    before_hashes = _hash_dir_csvs(src)
    orig_report = _run_full_pipeline(src, tmp_path / "orig_run")

    shifted_dir = tmp_path / f"shifted_{offset_days}"
    ds_report = shift_dataset_csvs(src, shifted_dir, uniform_offset_days=offset_days)
    shifted_report = _run_full_pipeline(shifted_dir, tmp_path / f"shifted_run_{offset_days}")

    _assert_reports_invariant(orig_report, shifted_report)
    assert ds_report.patients_shifted == 10
    assert ds_report.blank_dates_preserved_by_table["patients"] == 9
    assert _hash_dir_csvs(src) == before_hashes

    rep_blob = json.dumps(ds_report.to_dict())
    for pid_num in range(1, 11):
        assert f"s{pid_num:03d}" not in rep_blob
    assert "PT_" not in rep_blob


def test_per_patient_distinct_offsets_invariance_and_non_date_preservation(tmp_path: Path) -> None:
    src = _build_rich_synthetic_cohort(tmp_path / "src")
    before_hashes = _hash_dir_csvs(src)
    orig_report = _run_full_pipeline(src, tmp_path / "orig_run")

    shifted_a = tmp_path / "shifted_a"
    shifted_b = tmp_path / "shifted_b"
    rep_a = shift_dataset_csvs(src, shifted_a, min_days=-500, max_days=500, seed="repro-seed-1")
    shift_dataset_csvs(src, shifted_b, min_days=-500, max_days=500, seed="repro-seed-1")

    assert _hash_dir_csvs(shifted_a) == _hash_dir_csvs(shifted_b)
    assert rep_a.min_offset_days != rep_a.max_offset_days

    for schema in TABLE_SCHEMA_MAP.values():
        date_cols = set(DATE_COLUMNS_BY_TABLE[schema.table_name])
        with (
            (src / schema.filename).open("r", encoding="utf-8", newline="") as f1,
            (shifted_a / schema.filename).open("r", encoding="utf-8", newline="") as f2,
        ):
            r1 = list(csv.DictReader(f1))
            r2 = list(csv.DictReader(f2))
            assert len(r1) == len(r2)
            for row1, row2 in zip(r1, r2):
                for col in row1:
                    if col not in date_cols:
                        assert row1[col] == row2[col]

    expected_s006_offset = compute_patient_offset("s006", min_days=-500, max_days=500, seed="repro-seed-1")
    with (shifted_a / "medications.csv").open("r", encoding="utf-8", newline="") as mf:
        m_date = next(r["START"] for r in csv.DictReader(mf) if r["PATIENT"] == "s006")
    with (shifted_a / "observations.csv").open("r", encoding="utf-8", newline="") as of:
        o_date = next(r["DATE"] for r in csv.DictReader(of) if r["PATIENT"] == "s006")
    expected_day, _ = shift_iso_date_value("2020-06-15", expected_s006_offset)
    assert m_date[:10] == expected_day
    assert o_date[:10] == expected_day

    shifted_report = _run_full_pipeline(shifted_a, tmp_path / "shifted_run")
    _assert_reports_invariant(orig_report, shifted_report)
    assert orig_report.diagnostics_raw.distinct_adult_t2d_metformin_with_same_day_hba1c_gt_5_7_only == 1
    assert shifted_report.diagnostics_raw.distinct_adult_t2d_metformin_with_same_day_hba1c_gt_5_7_only == 1
    assert _hash_dir_csvs(src) == before_hashes


def test_documented_leap_day_age_boundary_edge_case(tmp_path: Path) -> None:
    """Documents the exact leap-day boundary caveat: Feb 29 + 1 day -> Mar 1 shifts age 17 -> 18."""
    src = tmp_path / "leap_src"
    _write_csv(src / "patients.csv", PAT_COLS, [_patient_row("lp1", "2000-02-29", "")])
    _write_csv(src / "conditions.csv", COND_COLS, [["2018-01-01", "", "lp1", "ec1", "44054006", "Diabetes"]])
    _write_csv(
        src / "medications.csv",
        MED_COLS,
        [["2018-02-28T10:00:00Z", "", "lp1", "pay1", "em1", "860975", "24 HR Metformin hydrochloride 500 MG Extended Release Oral Tablet", "10", "0", "1", "10", "44054006", "Diabetes"]],
    )
    _write_csv(src / "observations.csv", OBS_COLS, [["2018-03-05T10:00:00Z", "lp1", "eo1", "4548-4", "HbA1c", "6.8", "%", "numeric"]])

    orig = _run_full_pipeline(src, tmp_path / "leap_orig")
    assert orig.qualifying_patient_count == 0

    shifted_cycle = tmp_path / "leap_cycle"
    shift_dataset_csvs(src, shifted_cycle, uniform_offset_days=1461)
    rep_cycle = _run_full_pipeline(shifted_cycle, tmp_path / "leap_cycle_run")
    assert rep_cycle.qualifying_patient_count == 0

    shifted_one = tmp_path / "leap_one"
    shift_dataset_csvs(src, shifted_one, uniform_offset_days=1)
    rep_one = _run_full_pipeline(shifted_one, tmp_path / "leap_one_run")
    assert rep_one.qualifying_patient_count == 1


def test_calendar_age_vs_elapsed_day_threshold_comparison() -> None:
    """Proves no fixed elapsed-day threshold matches exact calendar-birthday age 18 for all births."""
    b4, e4 = dt.date(2001, 1, 1), dt.date(2019, 1, 1)
    assert compute_age_years(b4, e4) == 18
    assert (e4 - b4).days == 6574
    assert ((e4 - b4).days >= 6575) is False

    b5, e5_before = dt.date(2002, 5, 10), dt.date(2020, 5, 9)
    assert compute_age_years(b5, e5_before) == 17
    assert (e5_before - b5).days == 6574
    assert ((e5_before - b5).days >= 6574) is True
    assert compute_age_years(b5, dt.date(2020, 5, 10)) == 18
    assert compute_age_years(b5, dt.date(2020, 5, 11)) == 18

    bl, el = dt.date(2000, 2, 29), dt.date(2018, 2, 28)
    assert compute_age_years(bl, el) == 17
    for k in (-365, -1, 0, 1, 365, 1461):
        assert ((el + dt.timedelta(days=k)) - (bl + dt.timedelta(days=k))).days == (el - bl).days
    assert compute_age_years(bl + dt.timedelta(days=1), el + dt.timedelta(days=1)) == 18
    assert compute_age_years(bl + dt.timedelta(days=-1), el + dt.timedelta(days=-1)) == 17


def test_existing_empty_and_non_empty_output_dirs_rejected(tmp_path: Path) -> None:
    src = _build_rich_synthetic_cohort(tmp_path / "src")

    # 1. Existing EMPTY output_dir MUST be rejected and remain empty.
    empty_dir = tmp_path / "existing_empty"
    empty_dir.mkdir()
    with pytest.raises(DateShiftError, match="already exists"):
        shift_dataset_csvs(src, empty_dir, uniform_offset_days=10)
    assert empty_dir.exists() and list(empty_dir.iterdir()) == []
    assert list(tmp_path.glob(".clintrace_shift_tmp_*")) == []

    # 2. Existing NON-EMPTY output_dir MUST be rejected and remain unchanged.
    non_empty = tmp_path / "existing_non_empty"
    non_empty.mkdir()
    sentinel = non_empty / "keep_me.txt"
    sentinel.write_text("important", encoding="utf-8")
    with pytest.raises(DateShiftError, match="already exists"):
        shift_dataset_csvs(src, non_empty, uniform_offset_days=10)
    assert sentinel.read_text(encoding="utf-8") == "important"
    assert [p.name for p in non_empty.iterdir()] == ["keep_me.txt"]
    assert list(tmp_path.glob(".clintrace_shift_tmp_*")) == []


def test_malformed_rows_and_empty_patient_id_rejected_without_residue(tmp_path: Path) -> None:
    # 1. Row with TOO FEW columns rejected cleanly.
    few_src = _build_rich_synthetic_cohort(tmp_path / "few_src")
    with (few_src / "observations.csv").open("a", encoding="utf-8", newline="") as f:
        csv.writer(f).writerow(["2020-05-01T10:00:00Z", "s001"])
    out_few = tmp_path / "out_few"
    with pytest.raises(DateShiftError, match="expected 8 columns, found 2"):
        shift_dataset_csvs(few_src, out_few, uniform_offset_days=10)
    assert not out_few.exists()
    assert list(tmp_path.glob(".clintrace_shift_tmp_*")) == []

    # 2. Row with TOO MANY columns rejected cleanly.
    many_src = _build_rich_synthetic_cohort(tmp_path / "many_src")
    with (many_src / "conditions.csv").open("a", encoding="utf-8", newline="") as f:
        csv.writer(f).writerow(["2020-05-01", "", "s001", "ecX", "44054006", "Diabetes", "EXTRA"])
    out_many = tmp_path / "out_many"
    with pytest.raises(DateShiftError, match="expected 6 columns, found 7"):
        shift_dataset_csvs(many_src, out_many, uniform_offset_days=10)
    assert not out_many.exists()
    assert list(tmp_path.glob(".clintrace_shift_tmp_*")) == []

    # 3. Empty / whitespace-only patient identifier rejected cleanly.
    empty_pid_src = _build_rich_synthetic_cohort(tmp_path / "empty_pid_src")
    with (empty_pid_src / "medications.csv").open("a", encoding="utf-8", newline="") as f:
        csv.writer(f).writerow([
            "2020-05-01T10:00:00Z", "", "   ", "pay1", "emX", "860975",
            "Metformin", "10", "0", "1", "10", "", "",
        ])
    out_empty_pid = tmp_path / "out_empty_pid"
    with pytest.raises(DateShiftError, match="Empty patient identifier"):
        shift_dataset_csvs(empty_pid_src, out_empty_pid, uniform_offset_days=10)
    assert not out_empty_pid.exists()
    assert list(tmp_path.glob(".clintrace_shift_tmp_*")) == []


@pytest.mark.parametrize("mode", ["uniform", "explicit", "deterministic"])
def test_unknown_child_patient_reference_rejected_in_all_modes(tmp_path: Path, mode: str) -> None:
    src = _build_rich_synthetic_cohort(tmp_path / "orphan_src")
    with (src / "observations.csv").open("a", encoding="utf-8", newline="") as f:
        csv.writer(f).writerow(["2020-05-01T10:00:00Z", "SECRET_ORPHAN_PID", "eoX", "4548-4", "HbA1c", "6.5", "%", "numeric"])

    out_dir = tmp_path / f"out_{mode}"
    kwargs: dict = {}
    if mode == "uniform":
        kwargs["uniform_offset_days"] = 10
    elif mode == "explicit":
        kwargs["patient_offsets"] = {f"s{i:03d}": i for i in range(1, 11)}
    else:
        kwargs["min_days"] = -30
        kwargs["max_days"] = 30
        kwargs["seed"] = "test-seed"

    with pytest.raises(DateShiftError, match="Unknown patient reference") as exc_info:
        shift_dataset_csvs(src, out_dir, **kwargs)
    assert "SECRET_ORPHAN_PID" not in str(exc_info.value)
    assert not out_dir.exists()
    assert list(tmp_path.glob(".clintrace_shift_tmp_*")) == []


def test_patient_offsets_safety_and_no_partial_outputs(tmp_path: Path) -> None:
    src = _build_rich_synthetic_cohort(tmp_path / "src")
    all_ids = [f"s{i:03d}" for i in range(1, 11)]

    missing_map = {pid: 10 for pid in all_ids[:-1]}
    out_missing = tmp_path / "out_missing"
    with pytest.raises(DateShiftError, match="missing offset"):
        shift_dataset_csvs(src, out_missing, patient_offsets=missing_map)
    assert not out_missing.exists()
    assert list(tmp_path.glob(".clintrace_shift_tmp_*")) == []

    unknown_map = {pid: 10 for pid in all_ids}
    unknown_map["SECRET_UNKNOWN_PID"] = 5
    out_unknown = tmp_path / "out_unknown"
    with pytest.raises(DateShiftError, match="unknown patient") as exc_info:
        shift_dataset_csvs(src, out_unknown, patient_offsets=unknown_map)
    assert "SECRET_UNKNOWN_PID" not in str(exc_info.value)
    assert not out_unknown.exists()
    assert list(tmp_path.glob(".clintrace_shift_tmp_*")) == []

    valid_map = {pid: (i * 7) - 35 for i, pid in enumerate(all_ids)}
    out_ok = tmp_path / "out_ok"
    rep = shift_dataset_csvs(src, out_ok, patient_offsets=valid_map)
    assert rep.patients_shifted == 10
    assert (out_ok / "observations.csv").exists()

    bad_src = _build_rich_synthetic_cohort(tmp_path / "bad_src")
    obs_path = bad_src / "observations.csv"
    obs_text = obs_path.read_text(encoding="utf-8") + "2021-02-30T10:00:00Z,s001,eBAD,4548-4,HbA1c,6.5,%,numeric\n"
    obs_path.write_text(obs_text, encoding="utf-8")
    out_partial = tmp_path / "out_partial"
    with pytest.raises(DateShiftError):
        shift_dataset_csvs(bad_src, out_partial, uniform_offset_days=10)
    assert not out_partial.exists()
    assert list(tmp_path.glob(".clintrace_shift_tmp_*")) == []
