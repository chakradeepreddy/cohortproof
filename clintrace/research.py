"""Phase 4 Clinical Research Query Engine.

Answers the official research question using ONLY the clean pseudonymized DuckDB store:
    "How many patients aged 18 or over when they started metformin, with type 2 diabetes,
     had at least one HbA1c above 5.7% after their first metformin date?"

Design guarantees:
- Opens ONLY `clintrace_clean.duckdb` in strict READ-ONLY mode.
- Never reads `clintrace_staging.duckdb` or the raw source CSVs.
- Never uses original patient IDs, birthdates, or hardcoded expected results.
- Executes a transparent 5-CTE DuckDB SQL query and cross-checks it against an
  independent pure-Python evaluator over minimal single-table extracts.
- Never writes original or pseudonymous patient IDs or patient-level ages into reports.
- Observational cohort query only — NOT evidence of clinical causation.
"""

from __future__ import annotations

import json
import math
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import duckdb

from clintrace import __version__
from clintrace.config import MIN_COHORT_SIZE, DEFAULT_OUTPUT_DIR
from clintrace.privacy import DEFAULT_CLEAN_DB_PATH

DEFAULT_RESEARCH_REPORT_PATH = DEFAULT_OUTPUT_DIR / "research_report.json"

RESEARCH_QUESTION = (
    "How many patients aged 18 or over when they started metformin, "
    "with type 2 diabetes, had at least one HbA1c above 5.7% after "
    "their first metformin date?"
)

# Exact official clinical code definitions.
T2D_SNOMED_CODE = "44054006"
METFORMIN_RXNORM_CODE = "860975"
HBA1C_LOINC_CODE = "4548-4"
HBA1C_UNIT = "%"
HBA1C_THRESHOLD = 5.7
MIN_ADULT_AGE = 18

REQUIRED_CLEAN_COLUMNS: dict[str, set[str]] = {
    "clean_patients": {"patient_pseudo_id", "age_at_first_metformin"},
    "clean_conditions": {"patient_pseudo_id", "diagnosis_code"},
    "clean_medications": {"patient_pseudo_id", "medication_code", "start_date"},
    "clean_observations": {
        "patient_pseudo_id",
        "observation_code",
        "obs_type",
        "obs_date",
        "numeric_value",
        "normalized_unit",
    },
}

# Primary DuckDB analytical query using five documented CTEs.
# All joins strictly use patient_pseudo_id; no birthdates or original IDs exist.
RESEARCH_SQL = """
WITH
-- 1. Distinct patients with a Type 2 Diabetes diagnosis (SNOMED 44054006) on ANY date.
t2d_patients AS (
    SELECT DISTINCT patient_pseudo_id
    FROM clean_conditions
    WHERE diagnosis_code = ?
),
-- 2. Earliest valid metformin START date (RxNorm 860975) per patient (ignores STOP date).
first_metformin AS (
    SELECT
        patient_pseudo_id,
        MIN(start_date) AS first_metformin_date
    FROM clean_medications
    WHERE medication_code = ?
      AND start_date IS NOT NULL
    GROUP BY patient_pseudo_id
),
-- 3. Adult patients (age >= 18 on first metformin date) who also have T2D.
eligible_adults AS (
    SELECT
        fm.patient_pseudo_id,
        fm.first_metformin_date
    FROM first_metformin fm
    INNER JOIN t2d_patients t2d
        ON fm.patient_pseudo_id = t2d.patient_pseudo_id
    INNER JOIN clean_patients p
        ON fm.patient_pseudo_id = p.patient_pseudo_id
    WHERE p.age_at_first_metformin >= ?
),
-- 4. Qualifying numeric HbA1c (%) observations strictly > 5.7 and strictly AFTER first metformin date.
qualifying_hba1c AS (
    SELECT
        ea.patient_pseudo_id,
        o.obs_date,
        o.numeric_value
    FROM eligible_adults ea
    INNER JOIN clean_observations o
        ON ea.patient_pseudo_id = o.patient_pseudo_id
    WHERE o.observation_code = ?
      AND o.obs_type = 'numeric'
      AND o.normalized_unit = ?
      AND o.numeric_value IS NOT NULL
      AND isfinite(o.numeric_value)
      AND o.numeric_value > ?
      AND o.obs_date IS NOT NULL
      AND o.obs_date > ea.first_metformin_date
),
-- 5. Deduplicate so each qualifying patient is counted exactly once.
final_qualifying_patients AS (
    SELECT DISTINCT patient_pseudo_id
    FROM qualifying_hba1c
)
SELECT COUNT(*) AS qualifying_patient_count
FROM final_qualifying_patients
"""


@dataclass
class ResearchDiagnostics:
    """Internal aggregate validation metrics (no patient IDs or patient-level values)."""

    distinct_t2d_patients: int
    distinct_metformin_patients_any_row: int
    distinct_patients_with_valid_first_metformin_date: int
    distinct_t2d_and_metformin_patients: int
    distinct_adult_t2d_metformin_patients: int
    distinct_patients_with_qualifying_hba1c_after_metformin: int
    distinct_adult_t2d_metformin_with_same_day_hba1c_gt_5_7_only: int
    distinct_adult_t2d_metformin_with_hba1c_eq_5_7_after_metformin: int
    total_qualifying_hba1c_observations: int

    def to_safe_dict(self, min_cohort_size: int = MIN_COHORT_SIZE) -> dict[str, Any]:
        """Return report-safe dictionary suppressing small positive counts (< min_cohort_size)."""
        raw = asdict(self)
        safe: dict[str, Any] = {}
        for key, value in raw.items():
            if 0 < value < min_cohort_size:
                safe[key] = {
                    "suppressed": True,
                    "reason": f"Cohort count below minimum threshold of {min_cohort_size}",
                }
            else:
                safe[key] = value
        return safe


@dataclass
class ResearchReport:
    """Structured PII-free Phase 4 research query output."""

    pipeline_version: str
    pipeline_stage: str
    research_question: str
    clinical_codes: dict[str, Any]
    source_database_name: str
    executed_at_utc: str
    qualifying_patient_count: int
    primary_sql_count: int
    independent_verification_count: int
    verification_method: str
    verification_agreed: bool
    validation_status: str
    observational_disclaimer: str
    diagnostics_raw: ResearchDiagnostics

    def to_public_dict(self) -> dict[str, Any]:
        """Serialize report safely with small-cohort suppression applied to diagnostic sub-counts."""
        return {
            "pipeline_version": self.pipeline_version,
            "pipeline_stage": self.pipeline_stage,
            "research_question": self.research_question,
            "clinical_codes": self.clinical_codes,
            "source_database_name": self.source_database_name,
            "executed_at_utc": self.executed_at_utc,
            "qualifying_patient_count": self.qualifying_patient_count,
            "primary_sql_count": self.primary_sql_count,
            "independent_verification_count": self.independent_verification_count,
            "verification_method": self.verification_method,
            "verification_agreed": self.verification_agreed,
            "validation_status": self.validation_status,
            "observational_disclaimer": self.observational_disclaimer,
            "intermediate_diagnostics": self.diagnostics_raw.to_safe_dict(MIN_COHORT_SIZE),
        }


def _validate_clean_schema(con: duckdb.DuckDBPyConnection) -> None:
    """Ensure the connected database contains the required clean pseudonymized tables/columns."""
    tables = {
        r[0] for r in con.execute("SELECT table_name FROM information_schema.tables").fetchall()
    }
    for tbl, required_cols in REQUIRED_CLEAN_COLUMNS.items():
        if tbl not in tables:
            raise ValueError(f"Required clean table missing: {tbl}")
        actual_cols = {r[0] for r in con.execute(f'DESCRIBE "{tbl}"').fetchall()}
        missing = sorted(required_cols - actual_cols)
        if missing:
            raise ValueError(f"Clean table {tbl} is missing required columns: {missing}")


def _verify_independently_in_python(con: duckdb.DuckDBPyConnection) -> tuple[int, ResearchDiagnostics]:
    """Independently compute the exact cohort count & diagnostics in pure Python.

    Uses separate simple single-table SELECT statements (NO shared SQL CTEs) so any
    SQL join, inequality, NULL, or deduplication bug in RESEARCH_SQL will be caught.
    """
    # 1. Patient derived ages (kept strictly in transient local memory; never logged/returned).
    patient_ages: dict[str, int | None] = {
        pid: age
        for pid, age in con.execute(
            "SELECT patient_pseudo_id, age_at_first_metformin FROM clean_patients"
        ).fetchall()
    }

    # 2. Type 2 diabetes patients (any date).
    t2d_set: set[str] = {
        pid
        for (pid,) in con.execute(
            "SELECT patient_pseudo_id FROM clean_conditions WHERE diagnosis_code = ?",
            [T2D_SNOMED_CODE],
        ).fetchall()
    }

    # 3. Earliest valid metformin start date per patient.
    met_any_set: set[str] = set()
    first_met_date: dict[str, Any] = {}
    for pid, start_date in con.execute(
        "SELECT patient_pseudo_id, start_date FROM clean_medications WHERE medication_code = ?",
        [METFORMIN_RXNORM_CODE],
    ).fetchall():
        met_any_set.add(pid)
        if start_date is not None:
            if pid not in first_met_date or start_date < first_met_date[pid]:
                first_met_date[pid] = start_date

    # 4. Eligible adult T2D patients with valid first metformin date.
    t2d_and_met = t2d_set & set(first_met_date.keys())
    adult_t2d_met: set[str] = {
        pid
        for pid in t2d_and_met
        if pid in patient_ages
        and patient_ages[pid] is not None
        and patient_ages[pid] >= MIN_ADULT_AGE
    }

    # 5. Evaluate HbA1c observations strictly in Python.
    qualifying_patients: set[str] = set()
    same_day_gt_patients: set[str] = set()
    eq_5_7_after_patients: set[str] = set()
    qualifying_obs_count = 0

    hba1c_rows = con.execute(
        """
        SELECT patient_pseudo_id, obs_date, obs_type, numeric_value, normalized_unit
        FROM clean_observations
        WHERE observation_code = ?
        """,
        [HBA1C_LOINC_CODE],
    ).fetchall()

    for pid, obs_date, obs_type, num_val, unit in hba1c_rows:
        if pid not in adult_t2d_met:
            continue
        if obs_type != "numeric" or unit != HBA1C_UNIT:
            continue
        if obs_date is None or num_val is None or not math.isfinite(num_val):
            continue

        fm_date = first_met_date[pid]
        if obs_date > fm_date:
            if num_val > HBA1C_THRESHOLD:
                qualifying_patients.add(pid)
                qualifying_obs_count += 1
            elif num_val == HBA1C_THRESHOLD:
                eq_5_7_after_patients.add(pid)
        elif obs_date == fm_date and num_val > HBA1C_THRESHOLD:
            same_day_gt_patients.add(pid)

    same_day_only = same_day_gt_patients - qualifying_patients

    diagnostics = ResearchDiagnostics(
        distinct_t2d_patients=len(t2d_set),
        distinct_metformin_patients_any_row=len(met_any_set),
        distinct_patients_with_valid_first_metformin_date=len(first_met_date),
        distinct_t2d_and_metformin_patients=len(t2d_and_met),
        distinct_adult_t2d_metformin_patients=len(adult_t2d_met),
        distinct_patients_with_qualifying_hba1c_after_metformin=len(qualifying_patients),
        distinct_adult_t2d_metformin_with_same_day_hba1c_gt_5_7_only=len(same_day_only),
        distinct_adult_t2d_metformin_with_hba1c_eq_5_7_after_metformin=len(eq_5_7_after_patients),
        total_qualifying_hba1c_observations=qualifying_obs_count,
    )
    return len(qualifying_patients), diagnostics


def run_research_query(
    db_path: Path = DEFAULT_CLEAN_DB_PATH,
    report_path: Path | None = DEFAULT_RESEARCH_REPORT_PATH,
) -> ResearchReport:
    """Execute and independently verify the official research question on clean DuckDB."""
    db_path = Path(db_path)
    if not db_path.exists():
        raise FileNotFoundError(f"Clean DuckDB database not found: {db_path}")

    executed_at = datetime.now(timezone.utc)
    con = duckdb.connect(str(db_path), read_only=True)
    try:
        _validate_clean_schema(con)

        # Primary DuckDB 5-CTE SQL query.
        primary_sql_count = int(
            con.execute(
                RESEARCH_SQL,
                [
                    T2D_SNOMED_CODE,
                    METFORMIN_RXNORM_CODE,
                    MIN_ADULT_AGE,
                    HBA1C_LOINC_CODE,
                    HBA1C_UNIT,
                    HBA1C_THRESHOLD,
                ],
            ).fetchone()[0]
        )

        # Independent pure-Python verification over single-table extracts.
        independent_count, diagnostics = _verify_independently_in_python(con)
    finally:
        con.close()

    agreed = primary_sql_count == independent_count
    status = "PASSED" if agreed else "FAILED_DISAGREEMENT"

    report = ResearchReport(
        pipeline_version=__version__,
        pipeline_stage="phase_4_research_query",
        research_question=RESEARCH_QUESTION,
        clinical_codes={
            "type_2_diabetes_snomed": T2D_SNOMED_CODE,
            "metformin_rxnorm": METFORMIN_RXNORM_CODE,
            "hba1c_loinc": HBA1C_LOINC_CODE,
            "hba1c_unit": HBA1C_UNIT,
            "hba1c_strict_threshold": f"> {HBA1C_THRESHOLD}",
            "minimum_age_at_first_metformin": f">= {MIN_ADULT_AGE}",
            "temporal_rule": "obs_date > first_metformin_date (strict calendar day)",
            "diagnosis_temporal_rule": "any date",
        },
        source_database_name=db_path.name,
        executed_at_utc=executed_at.isoformat(),
        qualifying_patient_count=primary_sql_count,
        primary_sql_count=primary_sql_count,
        independent_verification_count=independent_count,
        verification_method="Independent pure-Python evaluator over separate single-table extracts",
        verification_agreed=agreed,
        validation_status=status,
        observational_disclaimer=(
            "This result is an observational cohort count derived from synthetic clinical data. "
            "It does NOT establish clinical efficacy or imply that metformin caused any HbA1c change."
        ),
        diagnostics_raw=diagnostics,
    )

    if report_path is not None:
        report_path = Path(report_path)
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(json.dumps(report.to_public_dict(), indent=2), encoding="utf-8")

    if not agreed:
        raise RuntimeError(
            f"Research verification mismatch: primary_sql={primary_sql_count}, "
            f"independent_python={independent_count}"
        )

    return report

