"""Phase 5 + Phase 10.2c Privacy-Preserving Aggregate Query API (FastAPI).

Security & privacy design:
- Uses ONLY the configured clean DuckDB database (env `CLINTRACE_CLEAN_DB_PATH`, default
  `outputs/clintrace_clean.duckdb`) opened strictly READ-ONLY per request.
- Validates clean schema at app startup (refuses staging DBs, symlinks, or missing tables).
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
- Phase 10.2c public hardening:
    * Bounded, thread-safe, in-memory rate limiting with hashed client keys and
      non-evicting active buckets (new clients beyond capacity share a restrictive
      `"__overflow__"` bucket; full expired-bucket pruning).
      `X-Forwarded-For` is ignored unless BOTH `CLINTRACE_TRUST_PROXY_HEADERS=1` AND
      the direct socket peer is inside explicitly configured `CLINTRACE_TRUSTED_PROXY_CIDRS`
      (single header, rightmost entry only; malformed rightmost entries fall back to
      `"__unknown__"`). Unknown client identities share one conservative bucket.
    * Race-free DuckDB query timeouts using `con.interrupt()` + memory/thread bounds on
      aggregate and health queries.
    * Process-isolated research query deadline (`spawn` child process around untouched
      `clintrace.research.run_research_query()`) on `GET /research/metformin-hba1c`.
    * `GET /provenance` validates the configured provenance ledger (`CLINTRACE_PROVENANCE_PATH`,
      default `outputs/provenance_ledger.json`) via `validate_ledger()` and returns only an
      explicit public allowlist.
    * `POST /demo/run-sample-pipeline` rejects query params, uploads, and non-empty
      bodies (bounded streaming check — never buffers unbounded bodies) and offloads
      the isolated Phase 10.2a synthetic runner via `run_in_threadpool()`.
- All SQL predicates use bound parameters; safe exception handlers prevent leaking
  stack traces, filesystem paths, or internal SQL.
"""

from __future__ import annotations

import json
import math
import os
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

import duckdb
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from starlette.concurrency import run_in_threadpool

from clintrace import __version__
from clintrace.api_security import (
    DEFAULT_QUERY_TIMEOUT_SECONDS,
    MAX_PROVENANCE_BYTES,
    BoundedRateLimiter,
    IPNetwork,
    PublicSerializationError,
    QueryTimeoutError,
    ResearchExecutionError,
    ResearchTerminationError,
    execute_duckdb_with_timeout,
    parse_bool_env,
    parse_timeout_env,
    parse_trusted_proxy_cidrs,
    resolve_client_ip,
    run_research_with_timeout,
    serialize_public_provenance,
    serialize_public_sample_result,
)
from clintrace.config import MIN_COHORT_SIZE
from clintrace.privacy import DEFAULT_CLEAN_DB_PATH
from clintrace.provenance import DEFAULT_PROVENANCE_LEDGER_PATH
from clintrace.research import REQUIRED_CLEAN_COLUMNS, ResearchReport
from clintrace.sample_demo import (
    DEFAULT_SAMPLE_TIMEOUT_SECONDS,
    SamplePipelineBusyError,
    SamplePipelineExecutionError,
    SamplePipelineTerminationError,
    SamplePipelineTimeoutError,
    run_sample_pipeline,
)

ENV_CLEAN_DB_PATH = "CLINTRACE_CLEAN_DB_PATH"
ENV_PROVENANCE_PATH = "CLINTRACE_PROVENANCE_PATH"
ENV_TRUST_PROXY_HEADERS = "CLINTRACE_TRUST_PROXY_HEADERS"
ENV_TRUSTED_PROXY_CIDRS = "CLINTRACE_TRUSTED_PROXY_CIDRS"
ENV_QUERY_TIMEOUT_SECONDS = "CLINTRACE_QUERY_TIMEOUT_SECONDS"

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


def _resolve_configured_path(env_name: str, default_path: Path) -> Path:
    raw = os.environ.get(env_name)
    if raw is None or not raw.strip():
        return default_path
    if "\x00" in raw or raw != raw.strip():
        raise ValueError(f"Invalid path configuration for {env_name}.")
    candidate = Path(raw)
    if ".." in candidate.parts:
        raise ValueError(f"Path configuration for {env_name} must not contain parent traversal.")
    return candidate


def _validate_api_db(db_path: Path) -> None:
    """Validate that `db_path` exists, is not a symlink, and exposes the clean DuckDB schema."""
    if db_path.is_symlink():
        raise ValueError("Clean analytical database path must not be a symlink.")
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


def _sanitize_research_report(
    report: ResearchReport | dict[str, Any],
    min_cohort_size: int,
) -> dict[str, Any]:
    """Serialize the public research endpoint payload without intermediate or duplicate counts."""
    if isinstance(report, dict):
        return {
            "research_question": report["research_question"],
            "clinical_codes": report["clinical_codes"],
            "qualifying_patient_count": int(report["qualifying_patient_count"]),
            "verification_agreed": bool(report["verification_agreed"]),
            "verification_method": report["verification_method"],
            "observational_disclaimer": report["observational_disclaimer"],
            "pipeline_version": report["pipeline_version"],
            "min_cohort_size": min_cohort_size,
        }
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


async def _has_non_empty_body_bounded(request: Request) -> JSONResponse | None:
    """Reject non-empty or malformed request bodies without unbounded buffering."""
    content_type = (request.headers.get("content-type") or "").lower()
    if "multipart/form-data" in content_type:
        return JSONResponse(
            status_code=422,
            content={
                "error": "REQUEST_BODY_NOT_ALLOWED",
                "message": "File uploads and request bodies are not accepted.",
            },
        )
    content_length_raw = request.headers.get("content-length")
    if content_length_raw is not None:
        try:
            content_length = int(content_length_raw.strip())
        except ValueError:
            return JSONResponse(
                status_code=422,
                content={
                    "error": "REQUEST_BODY_NOT_ALLOWED",
                    "message": "Malformed Content-Length header; request bodies are not accepted.",
                },
            )
        if content_length != 0:
            return JSONResponse(
                status_code=422,
                content={
                    "error": "REQUEST_BODY_NOT_ALLOWED",
                    "message": "This endpoint uses a fixed synthetic dataset and rejects request bodies.",
                },
            )
    # Inspect streamed chunks without calling request.body() so chunked bodies are never buffered.
    async for chunk in request.stream():
        if chunk:
            return JSONResponse(
                status_code=422,
                content={
                    "error": "REQUEST_BODY_NOT_ALLOWED",
                    "message": "This endpoint uses a fixed synthetic dataset and rejects request bodies.",
                },
            )
    return None


def _rate_limit_response(retry_after: int) -> JSONResponse:
    return JSONResponse(
        status_code=429,
        headers={"Retry-After": str(retry_after)},
        content={
            "error": "RATE_LIMITED",
            "retry_after_seconds": retry_after,
            "message": "Too many requests. Please wait before retrying.",
        },
    )


def _timeout_response() -> JSONResponse:
    return JSONResponse(
        status_code=504,
        content={
            "error": "QUERY_TIMEOUT",
            "message": "The query exceeded the allowed execution time and was interrupted.",
        },
    )


def create_app(
    db_path: Path = DEFAULT_CLEAN_DB_PATH,
    min_cohort_size: int = MIN_COHORT_SIZE,
    *,
    provenance_path: Path | None = None,
    query_timeout_seconds: float = DEFAULT_QUERY_TIMEOUT_SECONDS,
    trust_proxy_headers: bool = False,
    trusted_proxy_cidrs: Sequence[IPNetwork] = (),
    rate_limiter: BoundedRateLimiter | None = None,
    sample_runner: Callable[..., dict[str, Any]] | None = None,
    sample_timeout_seconds: float = DEFAULT_SAMPLE_TIMEOUT_SECONDS,
) -> FastAPI:
    """Application factory for the CohortProof aggregate-only FastAPI service."""
    resolved_db = Path(db_path)
    resolved_provenance = (
        Path(provenance_path) if provenance_path is not None else DEFAULT_PROVENANCE_LEDGER_PATH
    )
    proxy_cidrs = tuple(trusted_proxy_cidrs)
    if min_cohort_size < MIN_COHORT_SIZE:
        raise ValueError(
            f"min_cohort_size cannot be less than {MIN_COHORT_SIZE} (got {min_cohort_size})."
        )
    if not math.isfinite(query_timeout_seconds) or query_timeout_seconds <= 0.0:
        raise ValueError("query_timeout_seconds must be a positive finite number.")

    # Fail fast if pointed at a missing DB, symlink, or restricted staging database.
    _validate_api_db(resolved_db)

    limiter = rate_limiter if rate_limiter is not None else BoundedRateLimiter()
    run_sample = sample_runner if sample_runner is not None else run_sample_pipeline

    def _enforce_rate_limit(request: Request, scope: str) -> JSONResponse | None:
        client_id = resolve_client_ip(
            request,
            trust_proxy_headers=trust_proxy_headers,
            trusted_proxy_cidrs=proxy_cidrs,
        )
        allowed, retry_after = limiter.check(scope, client_id)
        if not allowed:
            return _rate_limit_response(retry_after)
        return None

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

    @app.exception_handler(QueryTimeoutError)
    async def timeout_exception_handler(request: Request, exc: QueryTimeoutError) -> JSONResponse:
        return _timeout_response()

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
    def health() -> Any:
        try:
            execute_duckdb_with_timeout(
                resolved_db,
                lambda con: con.execute("SELECT 1 FROM clean_patients LIMIT 1").fetchall(),
                timeout_seconds=query_timeout_seconds,
            )
        except QueryTimeoutError:
            return JSONResponse(
                status_code=503,
                content={"status": "unavailable", "error": "DATABASE_TIMEOUT"},
            )
        except Exception:
            return JSONResponse(
                status_code=503,
                content={"status": "unavailable", "error": "DATABASE_UNAVAILABLE"},
            )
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
            "rate_limiting_enabled": True,
            "cumulative_query_risk_summary": (
                "Even when every single query enforces a minimum cohort threshold of 10 and "
                "public endpoints are rate-limited, overlapping queries (differencing attacks) "
                "or repeated numeric threshold sweeps can isolate individuals. Rate limiting "
                "slows abuse but does not eliminate inference risk. Production deployments must "
                "add complementary (secondary) suppression, per-user query auditing/budgeting, "
                "coarse binning/rounding, and optionally calibrated differential privacy noise."
            ),
            "omitted_sensitive_fields": [
                "Original patient/encounter/payer IDs",
                "Names, SSN, driver licences, passports, addresses, geo-coordinates",
                "Birthdates, death dates, demographics, financial costs",
                "Free-text clinical notes and cause-of-death text",
            ],
        }

    @app.get("/provenance", tags=["provenance"])
    def provenance(request: Request) -> Any:
        limited = _enforce_rate_limit(request, "provenance")
        if limited is not None:
            return limited

        try:
            if (
                resolved_provenance.is_symlink()
                or not resolved_provenance.exists()
                or not resolved_provenance.is_file()
            ):
                return JSONResponse(
                    status_code=503,
                    content={
                        "error": "PROVENANCE_UNAVAILABLE",
                        "message": "Provenance ledger is currently unavailable.",
                    },
                )
            if resolved_provenance.stat().st_size > MAX_PROVENANCE_BYTES:
                return JSONResponse(
                    status_code=500,
                    content={
                        "error": "PROVENANCE_INVALID",
                        "message": "Provenance ledger could not be validated safely.",
                    },
                )
            raw_text = resolved_provenance.read_text(encoding="utf-8")
            ledger = json.loads(raw_text)
        except (OSError, UnicodeDecodeError):
            return JSONResponse(
                status_code=503,
                content={
                    "error": "PROVENANCE_UNAVAILABLE",
                    "message": "Provenance ledger is currently unavailable.",
                },
            )
        except json.JSONDecodeError:
            return JSONResponse(
                status_code=500,
                content={
                    "error": "PROVENANCE_INVALID",
                    "message": "Provenance ledger could not be validated safely.",
                },
            )

        try:
            return serialize_public_provenance(ledger)
        except PublicSerializationError:
            return JSONResponse(
                status_code=500,
                content={
                    "error": "PROVENANCE_INVALID",
                    "message": "Provenance ledger could not be validated safely.",
                },
            )

    @app.post("/demo/run-sample-pipeline", tags=["demo"])
    async def demo_run_sample_pipeline(request: Request) -> Any:
        limited = _enforce_rate_limit(request, "demo")
        if limited is not None:
            return limited

        # Strictly reject any query parameters, request body, or upload payload without buffering.
        if request.query_params:
            return JSONResponse(
                status_code=422,
                content={
                    "error": "INVALID_QUERY_PARAMETERS",
                    "message": "This endpoint does not accept query parameters.",
                },
            )
        body_err = await _has_non_empty_body_bounded(request)
        if body_err is not None:
            return body_err

        try:
            # Offload blocking child-process supervision so the event loop stays responsive.
            raw_result = await run_in_threadpool(
                run_sample,
                timeout_seconds=sample_timeout_seconds,
            )
            return serialize_public_sample_result(raw_result, min_cohort_size=min_cohort_size)
        except SamplePipelineBusyError:
            return JSONResponse(
                status_code=409,
                content={
                    "error": "SAMPLE_RUN_BUSY",
                    "message": "A synthetic sample pipeline run is already in progress. Please retry shortly.",
                },
            )
        except SamplePipelineTimeoutError:
            return JSONResponse(
                status_code=504,
                content={
                    "error": "SAMPLE_RUN_TIMEOUT",
                    "message": "The synthetic sample pipeline exceeded its execution deadline and was terminated.",
                },
            )
        except SamplePipelineTerminationError:
            return JSONResponse(
                status_code=503,
                content={
                    "error": "SAMPLE_RUN_UNAVAILABLE",
                    "message": "The sample pipeline runner failed to confirm clean shutdown and is temporarily unavailable.",
                },
            )
        except (SamplePipelineExecutionError, PublicSerializationError):
            return JSONResponse(
                status_code=500,
                content={
                    "error": "SAMPLE_RUN_FAILED",
                    "message": "The synthetic sample pipeline could not be completed safely.",
                },
            )

    @app.get("/research/metformin-hba1c", tags=["research"])
    def research_metformin_hba1c(request: Request) -> Any:
        limited = _enforce_rate_limit(request, "research")
        if limited is not None:
            return limited

        try:
            report = run_research_with_timeout(
                resolved_db,
                timeout_seconds=query_timeout_seconds,
            )
        except QueryTimeoutError:
            return _timeout_response()
        except ResearchTerminationError:
            return JSONResponse(
                status_code=503,
                content={
                    "error": "RESEARCH_UNAVAILABLE",
                    "message": "The research query worker failed to confirm clean shutdown.",
                },
            )
        except ResearchExecutionError:
            return JSONResponse(
                status_code=500,
                content={
                    "error": "INTERNAL_QUERY_ERROR",
                    "message": "The aggregate query could not be completed safely.",
                },
            )

        # Suppress EVERY final result below threshold, including 0.
        if int(report["qualifying_patient_count"]) < min_cohort_size:
            raise SuppressionError(min_cohort_size)
        return _sanitize_research_report(report, min_cohort_size)

    @app.get("/aggregate/diagnoses", tags=["aggregate"])
    def aggregate_diagnoses(
        request: Request,
        code: str | None = Query(default=None, max_length=64, description="Exact SNOMED diagnosis code."),
        search: str | None = Query(default=None, max_length=100, description="Case-insensitive description substring."),
        limit: int = Query(default=50, ge=1, le=200),
    ) -> Any:
        limited = _enforce_rate_limit(request, "aggregate")
        if limited is not None:
            return limited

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

        def _query(con: duckdb.DuckDBPyConnection) -> list[tuple[Any, ...]]:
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
            return con.execute(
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

        rows = execute_duckdb_with_timeout(resolved_db, _query, timeout_seconds=query_timeout_seconds)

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
        request: Request,
        code: str | None = Query(default=None, max_length=64, description="Exact RxNorm medication code."),
        generic_name: str | None = Query(default=None, max_length=120, description="Exact normalized generic name."),
        search: str | None = Query(default=None, max_length=100, description="Case-insensitive generic name substring."),
        limit: int = Query(default=50, ge=1, le=200),
    ) -> Any:
        limited = _enforce_rate_limit(request, "aggregate")
        if limited is not None:
            return limited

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

        def _query(con: duckdb.DuckDBPyConnection) -> list[tuple[Any, ...]]:
            if is_targeted:
                total_patients = int(
                    con.execute(
                        f"SELECT COUNT(DISTINCT patient_pseudo_id) FROM clean_medications {where_sql}",
                        params,
                    ).fetchone()[0]
                )
                if 0 < total_patients < min_cohort_size:
                    raise SuppressionError(min_cohort_size)

            return con.execute(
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

        rows = execute_duckdb_with_timeout(resolved_db, _query, timeout_seconds=query_timeout_seconds)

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
        request: Request,
        code: str | None = Query(default=None, max_length=64, description="Exact LOINC observation code."),
        unit: str | None = Query(default=None, max_length=64, description="Exact normalized unit filter."),
        gt: float | None = Query(default=None, description="Require numeric_value > gt."),
        lt: float | None = Query(default=None, description="Require numeric_value < lt."),
        limit: int = Query(default=50, ge=1, le=200),
    ) -> Any:
        limited = _enforce_rate_limit(request, "aggregate")
        if limited is not None:
            return limited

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

        def _query(con: duckdb.DuckDBPyConnection) -> list[tuple[Any, ...]]:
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
            return con.execute(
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

        rows = execute_duckdb_with_timeout(resolved_db, _query, timeout_seconds=query_timeout_seconds)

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
    db_path = _resolve_configured_path(ENV_CLEAN_DB_PATH, DEFAULT_CLEAN_DB_PATH)
    provenance_path = _resolve_configured_path(ENV_PROVENANCE_PATH, DEFAULT_PROVENANCE_LEDGER_PATH)
    trust_proxy_headers = parse_bool_env(ENV_TRUST_PROXY_HEADERS, default=False)
    trusted_proxy_cidrs = parse_trusted_proxy_cidrs(os.environ.get(ENV_TRUSTED_PROXY_CIDRS))
    query_timeout_seconds = parse_timeout_env(
        ENV_QUERY_TIMEOUT_SECONDS,
        default=DEFAULT_QUERY_TIMEOUT_SECONDS,
    )
    return create_app(
        db_path=db_path,
        min_cohort_size=MIN_COHORT_SIZE,
        provenance_path=provenance_path,
        query_timeout_seconds=query_timeout_seconds,
        trust_proxy_headers=trust_proxy_headers,
        trusted_proxy_cidrs=trusted_proxy_cidrs,
    )
