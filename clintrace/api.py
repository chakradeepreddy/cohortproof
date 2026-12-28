"""Phase 5 Privacy-Preserving Aggregate Query API (FastAPI).

Security & privacy design:
- Uses ONLY `outputs/clintrace_clean.duckdb` opened strictly READ-ONLY per request.
- Validates clean schema at app startup (refuses staging DBs or missing tables).
- Enforces an immutable minimum privacy threshold (`min_cohort_size >= MIN_COHORT_SIZE`, i.e. 10).
- Returns aggregate statistics ONLY — zero individual patient rows, zero patient IDs
  (neither original nor pseudonymous), and zero raw SQL access.
- Zero suppressed-group metadata leakage:
    * Breakdown/list endpoints filter strictly with `HAVING COUNT(DISTINCT patient_pseudo_id) >= ?`
      so suppressed groups' codes, descriptions, generic names, units, quality flags,
      and total suppressed-group counts are NEVER exposed.
    * Targeted/filtered queries matching `0 < distinct_patients < min_cohort_size` return
      a generic HTTP 403 `COHORT_SUPPRESSED` payload with no group details or counts.
- Research endpoint suppresses every final result `< min_cohort_size` (including 0)
  with HTTP 403 `COHORT_SUPPRESSED`, and returns only the final qualifying count
  plus verification metadata (omitting `intermediate_diagnostics`, `primary_sql_count`,
  and `independent_verification_count`).
- Lab summaries report coarse robust statistics (p25, median, p75, mean) and
  intentionally omit raw `min`/`max` to avoid exposing extreme individual readings.
- Respects Phase 2 unit-safety flags: Globulin (`10834-0`) and eGFR (`33914-3`)
  are NEVER pooled across incompatible units/definitions.
- All SQL predicates use bound parameters; safe exception handlers prevent leaking
  stack traces, filesystem paths, or internal SQL.
"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

import duckdb
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from clintrace import __version__
from clintrace.config import MIN_COHORT_SIZE
from clintrace.privacy import DEFAULT_CLEAN_DB_PATH
from clintrace.research import REQUIRED_CLEAN_COLUMNS, ResearchReport, run_research_query

# Additional columns used by aggregate API endpoints (verified against Phase 3 schema).
API_REQUIRED_COLUMNS: dict[str, set[str]] = {
    "clean_patients": REQUIRED_CLEAN_COLUMNS["clean_patients"],
    "clean_conditions": REQUIRED_CLEAN_COLUMNS["clean_conditions"] | {"diagnosis_description"},
    "clean_medications": REQUIRED_CLEAN_COLUMNS["clean_medications"] | {
        "generic_name",
        "mapping_method",
    },
    "clean_observations": REQUIRED_CLEAN_COLUMNS["clean_observations"] | {
        "description",
        "unit_quality_flag",
        "include_in_combined_unit_agg",
    },
}

UNIT_SAFETY_WARNINGS: dict[str, str] = {
    "AMBIGUOUS_UNIT_LABEL": (
        "Ambiguous source unit labeling detected for this laboratory code. "
        "Measurements are kept strictly separated by unit and excluded from combined-unit aggregations."
    ),
    "DISTINCT_CLINICAL_DEFINITION": (
        "Clinically distinct measurement definitions share this laboratory code. "
        "Measurements are kept strictly separated by unit and never combined."
    ),
}


class SuppressionError(HTTPException):
    """Generic HTTP 403 error raised when a targeted query hits a cohort below threshold."""

    def __init__(self, min_cohort_size: int = MIN_COHORT_SIZE) -> None:
        super().__init__(
            status_code=403,
            detail={
                "error": "COHORT_SUPPRESSED",
                "min_cohort_size": min_cohort_size,
                "message": (
                    f"Query refused: matching cohort contains fewer than {min_cohort_size} "
                    "distinct patients and cannot be disclosed under the privacy policy."
                ),
            },
        )


class HealthResponse(BaseModel):
    status: str
    pipeline_version: str
    database_mode: str
    is_anonymized: bool
    min_cohort_size: int


class DiagnosisGroupItem(BaseModel):
    diagnosis_code: str
    diagnosis_description: str
    distinct_patient_count: int
    record_count: int


class MedicationGroupItem(BaseModel):
    medication_code: str
    generic_name: str | None
    mapping_method: str
    distinct_patient_count: int
    record_count: int


class LabSummaryItem(BaseModel):
    observation_code: str
    description: str
    normalized_unit: str | None
    unit_quality_flag: str
    include_in_combined_unit_agg: bool
    distinct_patient_count: int
    observation_count: int
    mean_value: float | None = None
    p25_value: float | None = None
    median_value: float | None = None
    p75_value: float | None = None
    unit_safety_warning: str | None = None


def _validate_api_db(db_path: Path) -> None:
    """Validate that `db_path` exists and exposes the minimized clean DuckDB schema."""
    if not db_path.exists() or not db_path.is_file():
        raise FileNotFoundError("Clean analytical database is not available.")

    con = duckdb.connect(str(db_path), read_only=True)
    try:
        tables = {
            r[0] for r in con.execute("SELECT table_name FROM information_schema.tables").fetchall()
        }
        for tbl, required_cols in API_REQUIRED_COLUMNS.items():
            if tbl not in tables:
                raise ValueError(f"Required clean table missing: {tbl}")
            actual_cols = {r[0] for r in con.execute(f'DESCRIBE "{tbl}"').fetchall()}
            missing = sorted(required_cols - actual_cols)
            if missing:
                raise ValueError(f"Clean table {tbl} missing required columns: {missing}")
    finally:
        con.close()


def _round_stat(value: float | None) -> float | None:
    if value is None or not math.isfinite(value):
        return None
    return round(float(value), 4)


def _open_ro(db_path: Path) -> duckdb.DuckDBPyConnection:
    return duckdb.connect(str(db_path), read_only=True)


def _sanitize_research_report(report: ResearchReport, min_cohort_size: int) -> dict[str, Any]:
    """Serialize the public research endpoint payload without intermediate or duplicate counts."""
    return {
        "research_question": report.research_question,
        "clinical_codes": report.clinical_codes,
        "qualifying_patient_count": report.qualifying_patient_count,
        "verification_agreed": report.verification_agreed,
        "verification_method": report.verification_method,
        "observational_disclaimer": report.observational_disclaimer,
        "pipeline_version": report.pipeline_version,
        "min_cohort_size": min_cohort_size,
    }


def create_app(
    db_path: Path = DEFAULT_CLEAN_DB_PATH,
    min_cohort_size: int = MIN_COHORT_SIZE,
) -> FastAPI:
    """Application factory for the CohortProof aggregate-only FastAPI service."""
    resolved_db = Path(db_path)
    if min_cohort_size < MIN_COHORT_SIZE:
        raise ValueError(
            f"min_cohort_size cannot be less than {MIN_COHORT_SIZE} (got {min_cohort_size})."
        )

    # Fail fast if pointed at a missing DB or restricted staging database.
    _validate_api_db(resolved_db)

    app = FastAPI(
        title="CohortProof Aggregate Query API",
        version=__version__,
        description=(
            "Privacy-preserving, aggregate-only query API backed by the minimized "
            "pseudonymized DuckDB analytical store. Individual patient records are never returned, "
            f"and cohorts smaller than {min_cohort_size} distinct patients are omitted or refused."
        ),
    )

    @app.exception_handler(RequestValidationError)
    async def validation_exception_handler(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        # Return concise parameter errors without echoing internal tracebacks or paths.
        safe_errors = [
            {
                "field": ".".join(str(p) for p in err.get("loc", []) if p != "query"),
                "message": err.get("msg", "Invalid parameter value."),
            }
            for err in exc.errors()
        ]
        return JSONResponse(
            status_code=422,
            content={
                "error": "INVALID_QUERY_PARAMETERS",
                "message": "One or more query parameters are invalid.",
                "details": safe_errors,
            },
        )

    @app.exception_handler(Exception)
    async def generic_exception_handler(request: Request, exc: Exception) -> JSONResponse:
        # Never leak stack traces, SQL queries, or server file paths to callers.
        return JSONResponse(
            status_code=500,
            content={
                "error": "INTERNAL_QUERY_ERROR",
                "message": "The aggregate query could not be completed safely.",
            },
        )

    @app.get("/health", response_model=HealthResponse, tags=["system"])
    def health() -> HealthResponse:
        con = _open_ro(resolved_db)
        try:
            con.execute("SELECT 1 FROM clean_patients LIMIT 1").fetchall()
        finally:
            con.close()
        return HealthResponse(
            status="ok",
            pipeline_version=__version__,
            database_mode="read_only",
            is_anonymized=False,
            min_cohort_size=min_cohort_size,
        )

    @app.get("/privacy/policy", tags=["privacy"])
    def privacy_policy() -> dict[str, Any]:
        return {
            "pseudonymization_is_anonymization": False,
            "min_cohort_size": min_cohort_size,
            "individual_records_exposed": False,
            "raw_min_max_suppressed": True,
            "unit_safety_enforced": True,
            "suppressed_group_metadata_disclosed": False,
            "cumulative_query_risk_summary": (
                "Even when every single query enforces a minimum cohort threshold of 10, "
                "overlapping queries (differencing attacks) or repeated numeric threshold sweeps "
                "can isolate individuals. Production deployments must add complementary "
                "(secondary) suppression, per-user query auditing/budgeting, coarse binning/rounding, "
                "and optionally calibrated differential privacy noise."
            ),
            "omitted_sensitive_fields": [
                "Original patient/encounter/payer IDs",
                "Names, SSN, driver licences, passports, addresses, geo-coordinates",
                "Birthdates, death dates, demographics, financial costs",
                "Free-text clinical notes and cause-of-death text",
            ],
        }

    @app.get("/research/metformin-hba1c", tags=["research"])
    def research_metformin_hba1c() -> dict[str, Any]:
        report = run_research_query(db_path=resolved_db, report_path=None)
        # Suppress EVERY final result below threshold, including 0.
        if report.qualifying_patient_count < min_cohort_size:
            raise SuppressionError(min_cohort_size)
        return _sanitize_research_report(report, min_cohort_size)

    @app.get("/aggregate/diagnoses", tags=["aggregate"])
    def aggregate_diagnoses(
        code: str | None = Query(default=None, max_length=64, description="Exact SNOMED diagnosis code."),
        search: str | None = Query(default=None, max_length=100, description="Case-insensitive description substring."),
        limit: int = Query(default=50, ge=1, le=200),
    ) -> dict[str, Any]:
        is_targeted = (code is not None and code.strip() != "") or (search is not None and search.strip() != "")
        clauses: list[str] = []
        params: list[Any] = []

        if code is not None and code.strip() != "":
            clauses.append("diagnosis_code = ?")
            params.append(code.strip())
        if search is not None and search.strip() != "":
            clauses.append("LOWER(diagnosis_description) LIKE ?")
            params.append(f"%{search.strip().lower()}%")

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""

        con = _open_ro(resolved_db)
        try:
            if is_targeted:
                total_patients = int(
                    con.execute(
                        f"SELECT COUNT(DISTINCT patient_pseudo_id) FROM clean_conditions {where_sql}",
                        params,
                    ).fetchone()[0]
                )
                if 0 < total_patients < min_cohort_size:
                    raise SuppressionError(min_cohort_size)

            # Filter HAVING COUNT(DISTINCT patient_pseudo_id) >= min_cohort_size so suppressed
            # groups' codes, descriptions, and counts never leave the database query.
            rows = con.execute(
                f"""
                SELECT
                    diagnosis_code,
                    diagnosis_description,
                    COUNT(DISTINCT patient_pseudo_id) AS patient_count,
                    COUNT(*) AS record_count
                FROM clean_conditions
                {where_sql}
                GROUP BY diagnosis_code, diagnosis_description
                HAVING COUNT(DISTINCT patient_pseudo_id) >= ?
                ORDER BY patient_count DESC, diagnosis_code ASC
                LIMIT ?
                """,
                [*params, min_cohort_size, limit],
            ).fetchall()
        finally:
            con.close()

        items = [
            DiagnosisGroupItem(
                diagnosis_code=str(diag_code),
                diagnosis_description=str(diag_desc),
                distinct_patient_count=int(p_cnt),
                record_count=int(r_cnt),
            ).model_dump()
            for diag_code, diag_desc, p_cnt, r_cnt in rows
        ]

        return {
            "query_type": "diagnosis_aggregate",
            "min_cohort_size": min_cohort_size,
            "returned_groups": len(items),
            "results": items,
        }

    @app.get("/aggregate/medications", tags=["aggregate"])
    def aggregate_medications(
        code: str | None = Query(default=None, max_length=64, description="Exact RxNorm medication code."),
        generic_name: str | None = Query(default=None, max_length=120, description="Exact normalized generic name."),
        search: str | None = Query(default=None, max_length=100, description="Case-insensitive generic name substring."),
        limit: int = Query(default=50, ge=1, le=200),
    ) -> dict[str, Any]:
        is_targeted = any(
            v is not None and v.strip() != "" for v in (code, generic_name, search)
        )
        clauses: list[str] = []
        params: list[Any] = []

        if code is not None and code.strip() != "":
            clauses.append("medication_code = ?")
            params.append(code.strip())
        if generic_name is not None and generic_name.strip() != "":
            clauses.append("LOWER(COALESCE(generic_name, '')) = ?")
            params.append(generic_name.strip().lower())
        if search is not None and search.strip() != "":
            clauses.append("LOWER(COALESCE(generic_name, '')) LIKE ?")
            params.append(f"%{search.strip().lower()}%")

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""

        con = _open_ro(resolved_db)
        try:
            if is_targeted:
                total_patients = int(
                    con.execute(
                        f"SELECT COUNT(DISTINCT patient_pseudo_id) FROM clean_medications {where_sql}",
                        params,
                    ).fetchone()[0]
                )
                if 0 < total_patients < min_cohort_size:
                    raise SuppressionError(min_cohort_size)

            rows = con.execute(
                f"""
                SELECT
                    medication_code,
                    generic_name,
                    mapping_method,
                    COUNT(DISTINCT patient_pseudo_id) AS patient_count,
                    COUNT(*) AS record_count
                FROM clean_medications
                {where_sql}
                GROUP BY medication_code, generic_name, mapping_method
                HAVING COUNT(DISTINCT patient_pseudo_id) >= ?
                ORDER BY patient_count DESC, medication_code ASC
                LIMIT ?
                """,
                [*params, min_cohort_size, limit],
            ).fetchall()
        finally:
            con.close()

        items = [
            MedicationGroupItem(
                medication_code=str(med_code),
                generic_name=gen_name,
                mapping_method=str(method),
                distinct_patient_count=int(p_cnt),
                record_count=int(r_cnt),
            ).model_dump()
            for med_code, gen_name, method, p_cnt, r_cnt in rows
        ]

        return {
            "query_type": "medication_aggregate",
            "min_cohort_size": min_cohort_size,
            "returned_groups": len(items),
            "results": items,
        }

    @app.get("/aggregate/labs", tags=["aggregate"])
    def aggregate_labs(
        code: str | None = Query(default=None, max_length=64, description="Exact LOINC observation code."),
        unit: str | None = Query(default=None, max_length=64, description="Exact normalized unit filter."),
        gt: float | None = Query(default=None, description="Require numeric_value > gt."),
        lt: float | None = Query(default=None, description="Require numeric_value < lt."),
        limit: int = Query(default=50, ge=1, le=200),
    ) -> dict[str, Any]:
        # Validate numeric bounds explicitly (reject NaN/Inf and contradictory ranges).
        for label, val in (("gt", gt), ("lt", lt)):
            if val is not None and not math.isfinite(val):
                raise HTTPException(
                    status_code=422,
                    detail={
                        "error": "INVALID_QUERY_PARAMETERS",
                        "message": f"Parameter '{label}' must be a finite number.",
                    },
                )
        if gt is not None and lt is not None and gt >= lt:
            raise HTTPException(
                status_code=422,
                detail={
                    "error": "INVALID_QUERY_PARAMETERS",
                    "message": "Parameter 'gt' must be strictly less than 'lt'.",
                },
            )

        is_targeted = any(v is not None for v in (code, unit, gt, lt))
        clauses: list[str] = ["obs_type = 'numeric'", "numeric_value IS NOT NULL", "isfinite(numeric_value)"]
        params: list[Any] = []

        if code is not None and code.strip() != "":
            clauses.append("observation_code = ?")
            params.append(code.strip())
        if unit is not None and unit.strip() != "":
            clauses.append("normalized_unit = ?")
            params.append(unit.strip())
        if gt is not None:
            clauses.append("numeric_value > ?")
            params.append(gt)
        if lt is not None:
            clauses.append("numeric_value < ?")
            params.append(lt)

        where_sql = f"WHERE {' AND '.join(clauses)}"

        con = _open_ro(resolved_db)
        try:
            if is_targeted:
                total_patients = int(
                    con.execute(
                        f"SELECT COUNT(DISTINCT patient_pseudo_id) FROM clean_observations {where_sql}",
                        params,
                    ).fetchone()[0]
                )
                if 0 < total_patients < min_cohort_size:
                    raise SuppressionError(min_cohort_size)

            # Always group by (observation_code, normalized_unit, unit_quality_flag, include_in_combined_unit_agg)
            # so Globulin (10834-0) and eGFR (33914-3) are NEVER pooled across incompatible units,
            # and filter HAVING COUNT(DISTINCT patient_pseudo_id) >= min_cohort_size so suppressed
            # groups reveal no metadata whatsoever.
            rows = con.execute(
                f"""
                SELECT
                    observation_code,
                    ANY_VALUE(description) AS description,
                    normalized_unit,
                    unit_quality_flag,
                    include_in_combined_unit_agg,
                    COUNT(DISTINCT patient_pseudo_id) AS patient_count,
                    COUNT(*) AS obs_count,
                    AVG(numeric_value) AS mean_val,
                    quantile_cont(numeric_value, 0.25) AS p25_val,
                    quantile_cont(numeric_value, 0.50) AS median_val,
                    quantile_cont(numeric_value, 0.75) AS p75_val
                FROM clean_observations
                {where_sql}
                GROUP BY
                    observation_code,
                    normalized_unit,
                    unit_quality_flag,
                    include_in_combined_unit_agg
                HAVING COUNT(DISTINCT patient_pseudo_id) >= ?
                ORDER BY patient_count DESC, observation_code ASC, normalized_unit ASC NULLS LAST
                LIMIT ?
                """,
                [*params, min_cohort_size, limit],
            ).fetchall()
        finally:
            con.close()

        items = [
            LabSummaryItem(
                observation_code=str(obs_code),
                description=str(desc),
                normalized_unit=norm_unit,
                unit_quality_flag=str(uflag),
                include_in_combined_unit_agg=bool(comb_ok),
                distinct_patient_count=int(p_cnt),
                observation_count=int(o_cnt),
                mean_value=_round_stat(mean_v),
                p25_value=_round_stat(p25_v),
                median_value=_round_stat(med_v),
                p75_value=_round_stat(p75_v),
                unit_safety_warning=UNIT_SAFETY_WARNINGS.get(str(uflag)),
            ).model_dump()
            for obs_code, desc, norm_unit, uflag, comb_ok, p_cnt, o_cnt, mean_v, p25_v, med_v, p75_v in rows
        ]

        return {
            "query_type": "lab_aggregate",
            "min_cohort_size": min_cohort_size,
            "raw_min_max_exposed": False,
            "returned_groups": len(items),
            "results": items,
        }

    return app


def get_default_app() -> FastAPI:
    """Convenience entrypoint for `uvicorn clintrace.api:get_default_app --factory`."""
    return create_app(DEFAULT_CLEAN_DB_PATH, MIN_COHORT_SIZE)
