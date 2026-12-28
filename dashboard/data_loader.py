"""Pure-Python API client and validation layer for the CohortProof dashboard.

Strictly separates HTTP networking, URL configuration, timeout selection, and
public payload validation from Streamlit rendering so every failure mode is
deterministic and unit-testable without internet access.

Security and architecture guarantees:
- Communicates exclusively with the FastAPI backend (zero direct DuckDB access,
  zero local CSV/staging/clean DB/ledger file reads, zero secret-key access).
- Resolves API base URL in priority order:
    1. `CLINTRACE_API_URL` environment variable
    2. `st.secrets["CLINTRACE_API_URL"]` (gracefully ignored if absent)
    3. Local fallback `http://127.0.0.1:8000`
- Bypasses environment HTTP proxies for loopback URLs (`trust_env=False`) while
  preserving them for remote hosts (`trust_env=True`). Uses standard TLS
  verification for all HTTPS connections.
- Never hardcodes real-data metrics, never fabricates missing data, and never
  exposes secrets, tokens, raw error bodies, or local filesystem paths.
"""

from __future__ import annotations

import ipaddress
import math
import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping
from urllib.parse import urlparse

import httpx

API_URL_ENV_KEY = "CLINTRACE_API_URL"
FALLBACK_API_BASE_URL = "http://127.0.0.1:8000"
DEFAULT_API_BASE_URL = FALLBACK_API_BASE_URL

LOOPBACK_REQUEST_TIMEOUT = 8.0
REMOTE_REQUEST_TIMEOUT = 45.0
LOOPBACK_DEMO_TIMEOUT = 30.0
REMOTE_DEMO_TIMEOUT = 55.0

_VALID_OVERALL_STATUSES = frozenset({"SUCCESS", "PARTIAL", "FAILED"})
_VALID_STAGE_STATUSES = frozenset({"SUCCESS", "FAILED", "UNAVAILABLE", "MALFORMED"})
_VALID_VALIDATION_STATUSES = frozenset({"PASSED", "FAILED"})
_VALID_FAILED_STAGES = frozenset(
    {"source_dataset", "ingestion", "normalization", "privacy", "research", "output_artifact"}
)
_ALLOWED_SAFE_ERROR_CATEGORIES = frozenset(
    {
        "INVALID_SOURCE_DIR",
        "MISSING_SOURCE_FILE",
        "UNREADABLE_SOURCE_FILE",
        "MISSING_OUTPUT_ARTIFACT",
        "UNREADABLE_OUTPUT_ARTIFACT",
        "MISSING_STAGE_REPORT",
        "MALFORMED_STAGE_REPORT",
        "STAGE_FAILED",
        "SCHEMA_VALIDATION_FAILED",
        "RECONCILIATION_MISMATCH",
        "MISSING_REQUIRED_FINGERPRINT",
    }
)
_EXPECTED_TABLES = frozenset({"patients", "conditions", "medications", "observations"})
_EXPECTED_NORM_TABLES = frozenset(
    {"norm_patients", "norm_conditions", "norm_medications", "norm_observations"}
)
_ALLOWED_OUTPUT_ARTIFACT_LABELS = frozenset({"clean_database"})
_ALLOWED_SEMANTIC_DUP_KEYS = frozenset({"medications", "observations"})
_ALLOWED_INGESTION_REJECTION_CODES = frozenset(
    {
        "MALFORMED_ROW",
        "MISSING_PATIENT_ID",
        "DUPLICATE_PATIENT_ID",
        "UNKNOWN_PATIENT_REFERENCE",
        "EXACT_DUPLICATE_ROW",
    }
)
_ALLOWED_INGESTION_ANOMALY_CODES = frozenset(
    {
        "MED_STOP_BEFORE_START",
        "MED_SEMANTIC_DUPLICATE_VARIANT",
        "OBS_SEMANTIC_DUPLICATE_VARIANT",
        "COND_STOP_BEFORE_START",
        "DEATH_BEFORE_BIRTH",
    }
)
_ALLOWED_NORMALIZATION_REJECTION_CODES = frozenset(
    {
        "INVALID_DATE",
        "MISSING_REQUIRED_DATE",
        "MISSING_UNIT_NUMERIC",
        "NON_NUMERIC_LAB_VALUE",
        "UNEXPECTED_LAB_UNIT",
        "UNKNOWN_PATIENT_REFERENCE",
    }
)
_ALLOWED_NORMALIZATION_TRANSFORMATION_CODES = frozenset(
    {
        "MED_STOP_BEFORE_START_NULLED",
        "MED_INVALID_STOP_NULLED",
        "COND_STOP_BEFORE_START_NULLED",
        "COND_INVALID_STOP_NULLED",
        "PAT_INVALID_DEATHDATE_NULLED",
        "OBS_SYNONYM_UNIT_NORMALIZED",
    }
)
_CORE_STAGE_NAMES = frozenset({"ingestion", "normalization", "privacy", "research"})
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_CONTROL_OR_SPACE_RE = re.compile(r"[\s\x00-\x1f\x7f]")

# Exact allowlists mirroring `serialize_public_provenance()` in `clintrace/api_security.py`.
_PUBLIC_PROV_TOP_KEYS = frozenset(
    {
        "schema_version",
        "overall_status",
        "pipeline_version",
        "generated_at_utc",
        "completed_stages",
        "failed_stage",
        "safe_error_category",
        "fingerprints",
        "non_secret_config",
        "ingestion_summary",
        "normalization_summary",
        "privacy_summary",
        "research_verification",
        "integrity_note",
    }
)
_PUBLIC_PROV_FINGERPRINT_KEYS = frozenset(
    {"config_sha256", "source_dataset_sha256", "output_artifacts_sha256"}
)
_PUBLIC_PROV_CONFIG_KEYS = frozenset(
    {
        "pipeline_version",
        "min_cohort_size",
        "research_query_id",
        "type_2_diabetes_snomed",
        "metformin_rxnorm",
        "hba1c_loinc",
        "hba1c_unit",
        "hba1c_strict_threshold",
        "min_adult_age",
        "pseudonym_algorithm",
        "age_calculation_policy",
    }
)
_PUBLIC_PROV_INGESTION_KEYS = frozenset(
    {
        "stage_status",
        "conservation_checks_passed",
        "total_rows_read",
        "total_rows_accepted",
        "total_rows_rejected",
        "files",
    }
)
_PUBLIC_PROV_INGESTION_FILE_KEYS = frozenset(
    {
        "table_name",
        "schema_valid",
        "rows_read",
        "rows_accepted",
        "rows_rejected",
        "conservation_check_passed",
        "rejection_counts_by_reason",
        "anomaly_counts_by_type",
    }
)
_PUBLIC_PROV_NORMALIZATION_KEYS = frozenset(
    {
        "stage_status",
        "conservation_checks_passed",
        "total_rows_in",
        "total_rows_out",
        "total_rows_rejected",
        "tables",
        "metrics",
    }
)
_PUBLIC_PROV_NORM_TABLE_KEYS = frozenset(
    {
        "table_name",
        "rows_in",
        "rows_out",
        "rows_rejected",
        "conservation_check_passed",
        "rejection_counts",
        "transformation_counts",
    }
)
_PUBLIC_PROV_NORM_METRICS_KEYS = frozenset(
    {
        "date_normalization_rows_by_table",
        "medication_exact_code_mapped_rows",
        "medication_rule_cleaned_rows",
        "medication_ambiguous_brand_only_rows",
        "unit_synonym_normalized_rows",
        "globulin_ambiguous_unit_flagged_rows",
        "egfr_distinct_definition_flagged_rows",
        "invalid_medication_stop_nulled_rows",
        "invalid_condition_stop_nulled_rows",
        "invalid_patient_deathdate_nulled_rows",
        "literal_null_unit_coerced_rows",
        "semantic_duplicate_variants_preserved",
        "exact_duplicates_removed",
    }
)
_PUBLIC_PROV_PRIVACY_KEYS = frozenset(
    {
        "stage_status",
        "classification",
        "is_anonymized",
        "pseudonym_algorithm",
        "patients_pseudonymized",
        "duplicate_pseudonyms_found",
        "direct_identifier_columns_excluded_count",
        "total_columns_excluded_across_tables_count",
        "referential_integrity_passed",
        "schema_leakage_passed",
        "value_leakage_passed",
        "secret_leakage_passed",
        "reproducibility_check_passed",
        "min_cohort_size_policy",
        "table_reconciliation",
    }
)
_PUBLIC_PROV_PRIVACY_RECONC_KEYS = frozenset(
    {"norm_table", "norm_rows", "clean_rows", "matched"}
)
_PUBLIC_PROV_RESEARCH_KEYS = frozenset(
    {
        "stage_status",
        "query_id",
        "pipeline_version",
        "sql_validation_status",
        "independent_python_verification_status",
        "methods_agreed",
        "final_result_available",
        "suppressed",
        "qualifying_patient_count",
        "min_cohort_size",
        "observational_disclaimer",
    }
)

# Exact allowlists mirroring `serialize_public_sample_result()` in `clintrace/api_security.py`.
_PUBLIC_SAMPLE_TOP_KEYS = frozenset(
    {
        "run_mode",
        "is_reference_dataset",
        "status",
        "duration_seconds",
        "privacy_key_source",
        "research_result",
        "ingestion_summary",
        "normalization_summary",
        "privacy_summary",
        "provenance_summary",
    }
)
_PUBLIC_SAMPLE_RESEARCH_KEYS = frozenset(
    {
        "qualifying_patient_count",
        "min_cohort_size",
        "suppressed",
        "methods_agreed",
        "sql_validation_status",
        "independent_python_verification_status",
    }
)
_PUBLIC_SAMPLE_INGESTION_KEYS = frozenset(
    {
        "total_rows_read",
        "total_rows_accepted",
        "total_rows_rejected",
        "conservation_checks_passed",
    }
)
_PUBLIC_SAMPLE_NORMALIZATION_KEYS = frozenset(
    {
        "total_rows_in",
        "total_rows_out",
        "total_rows_rejected",
        "conservation_checks_passed",
        "invalid_medication_stop_nulled_rows",
        "globulin_ambiguous_unit_flagged_rows",
        "literal_null_unit_coerced_rows",
    }
)
_PUBLIC_SAMPLE_PRIVACY_KEYS = frozenset(
    {
        "classification",
        "is_anonymized",
        "pseudonym_algorithm",
        "patients_pseudonymized",
        "duplicate_pseudonyms_found",
        "table_reconciliation",
    }
)


@dataclass(frozen=True)
class ApiUrlResolution:
    """Resolved backend URL metadata without ever leaking secret values."""

    url: str | None
    source: str  # "env" | "secrets" | "default" | "custom"
    is_valid: bool
    error_message: str | None = None


@dataclass(frozen=True)
class ApiResult:
    """Normalized outcome of a FastAPI call."""

    status: str  # "OK" | "SUPPRESSED" | "INVALID_PARAMS" | "RATE_LIMITED" | "BUSY" | "TIMEOUT" | "UNAVAILABLE" | "INVALID_CONFIG" | "ERROR"
    data: dict[str, Any] | None = None
    http_status: int | None = None
    error_code: str | None = None
    error_message: str | None = None
    min_cohort_size: int | None = None
    retry_after_seconds: int | None = None
    is_cold_start_hint: bool = False


@dataclass(frozen=True)
class DashboardSnapshot:
    """Safe snapshot combining live backend health, policy, research, and provenance."""

    health: ApiResult
    privacy_policy: ApiResult
    research: ApiResult
    provenance: ApiResult
    api_base_url: str
    api_source: str
    backend_mode: str
    fetched_at_utc: str
    is_cached: bool = False
    warnings: list[str] = field(default_factory=list)


def normalize_api_base_url(raw: Any) -> tuple[str | None, str | None]:
    """Validate and normalize an API base URL.

    Returns `(normalized_url, None)` on success or `(None, safe_error_message)`.
    Never echoes the rejected input value so accidental secrets cannot leak.
    """
    if not isinstance(raw, str):
        return None, "Configured API URL must be a text string."
    candidate = raw.strip()
    if not candidate:
        return None, "Configured API URL is empty."
    if _CONTROL_OR_SPACE_RE.search(candidate):
        return None, "Configured API URL must not contain whitespace or control characters."

    try:
        parsed = urlparse(candidate)
    except ValueError:
        return None, "Configured API URL could not be parsed."

    scheme = parsed.scheme.lower()
    if scheme not in {"http", "https"}:
        return None, "Configured API URL must use http:// or https://."
    if not parsed.hostname:
        return None, "Configured API URL must include a valid hostname."
    if parsed.username is not None or parsed.password is not None:
        return None, "Configured API URL must not include embedded credentials."
    if parsed.query or parsed.fragment:
        return None, "Configured API URL must not include query strings or fragments."

    # Validate explicit port when supplied.
    try:
        _ = parsed.port
    except ValueError:
        return None, "Configured API URL contains an invalid port."

    normalized_path = parsed.path.rstrip("/")
    normalized = f"{scheme}://{parsed.netloc}{normalized_path}"
    return normalized.rstrip("/"), None


def _read_streamlit_secret_api_url() -> Any:
    """Safely read `st.secrets["CLINTRACE_API_URL"]` if available."""
    try:
        import streamlit as st

        secrets = st.secrets
        if API_URL_ENV_KEY in secrets:
            return secrets[API_URL_ENV_KEY]
    except Exception:
        # Missing secrets.toml, running outside Streamlit runtime, or inaccessible secrets.
        return None
    return None


def resolve_api_base_url(
    *,
    env: Mapping[str, str] | None = None,
    secrets: Mapping[str, Any] | None = None,
    read_runtime_secrets: bool = True,
) -> ApiUrlResolution:
    """Resolve backend API URL by strict priority: env -> st.secrets -> localhost default."""
    env_map = os.environ if env is None else env
    raw_env = env_map.get(API_URL_ENV_KEY)
    if isinstance(raw_env, str) and raw_env.strip() != "":
        url, err = normalize_api_base_url(raw_env)
        return ApiUrlResolution(
            url=url,
            source="env",
            is_valid=(err is None),
            error_message=err,
        )

    raw_secret: Any = None
    if secrets is not None:
        try:
            if API_URL_ENV_KEY in secrets:
                raw_secret = secrets[API_URL_ENV_KEY]
        except Exception:
            raw_secret = None
    elif read_runtime_secrets:
        raw_secret = _read_streamlit_secret_api_url()

    if raw_secret is not None:
        if isinstance(raw_secret, str) and raw_secret.strip() == "":
            pass
        else:
            url, err = normalize_api_base_url(raw_secret)
            return ApiUrlResolution(
                url=url,
                source="secrets",
                is_valid=(err is None),
                error_message=err,
            )

    return ApiUrlResolution(
        url=FALLBACK_API_BASE_URL,
        source="default",
        is_valid=True,
        error_message=None,
    )


def is_loopback_url(url: str) -> bool:
    """Return True when `url` targets a loopback host (`localhost`, `127.0.0.0/8`, `::1`).

    Loopback requests bypass external environment HTTP proxies (`trust_env=False`)
    so local FastAPI calls are never intercepted with proxy HTTP 400 errors, while
    remote API hosts keep `trust_env=True` for legitimate proxy configurations.
    """
    try:
        hostname = urlparse(url).hostname
    except ValueError:
        return False
    if not hostname:
        return False
    normalized = hostname.strip().lower().rstrip(".")
    if normalized == "localhost":
        return True
    try:
        return ipaddress.ip_address(normalized).is_loopback
    except ValueError:
        return False


def request_timeout_for_url(url: str) -> float:
    """Choose sensible read timeout: 8s local, 45s remote (Render cold-starts)."""
    normalized, err = normalize_api_base_url(url)
    if err is not None or normalized is None:
        return LOOPBACK_REQUEST_TIMEOUT
    return LOOPBACK_REQUEST_TIMEOUT if is_loopback_url(normalized) else REMOTE_REQUEST_TIMEOUT


def demo_timeout_for_url(url: str) -> float:
    """Timeout for `POST /demo/run-sample-pipeline` exceeding the 20s server child limit."""
    normalized, err = normalize_api_base_url(url)
    if err is not None or normalized is None:
        return LOOPBACK_DEMO_TIMEOUT
    return LOOPBACK_DEMO_TIMEOUT if is_loopback_url(normalized) else REMOTE_DEMO_TIMEOUT


def friendly_backend_mode(url: str | None) -> str:
    """Return a privacy-safe mode label without leaking local paths or credentials."""
    if not url:
        return "Invalid configuration"
    normalized, err = normalize_api_base_url(url)
    if err is not None or normalized is None:
        return "Invalid configuration"
    return "Local backend" if is_loopback_url(normalized) else "Remote backend"


def friendly_config_source_label(source: str) -> str:
    """Human-readable label for how the active backend URL was resolved."""
    return {
        "env": "Environment variable",
        "secrets": "Streamlit secret",
        "default": "Local default",
        "custom": "Custom session URL",
    }.get(source, "Configured backend")


def _is_non_negative_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _is_non_negative_int_or_none(value: Any) -> bool:
    return value is None or _is_non_negative_int(value)


def _is_finite_float_scalar(value: Any) -> bool:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return False
    try:
        numeric = float(value)
    except (OverflowError, TypeError, ValueError):
        return False
    return math.isfinite(numeric)


def _is_sha256_hex(value: Any) -> bool:
    return isinstance(value, str) and bool(_SHA256_RE.fullmatch(value))


def _is_allowed_str(value: Any, allowed: frozenset[str]) -> bool:
    return isinstance(value, str) and value in allowed


def _is_valid_utc_iso(value: Any) -> bool:
    if not isinstance(value, str) or not value:
        return False
    try:
        dt = datetime.fromisoformat(value)
    except ValueError:
        return False
    return dt.tzinfo is not None and dt.utcoffset() == timedelta(0)


def _check_exact_keys(obj: Any, expected: frozenset[str], label: str) -> str | None:
    if not isinstance(obj, dict):
        return f"{label} must be an object."
    actual = set(obj.keys())
    if actual != expected:
        extra = sorted(actual - expected)
        missing = sorted(expected - actual)
        if extra:
            return f"{label} contains unexpected keys."
        if missing:
            return f"{label} is missing required keys."
    return None


def _check_count_map(obj: Any, allowed_keys: frozenset[str], label: str) -> str | None:
    if not isinstance(obj, dict):
        return f"{label} must be an object."
    for key, val in obj.items():
        if not _is_allowed_str(key, allowed_keys):
            return f"{label} contains an unexpected key."
        if not _is_non_negative_int(val):
            return f"{label} values must be non-negative integers."
    return None


def validate_public_provenance_payload(payload: Any) -> tuple[bool, str | None]:
    """Strictly validate the public `GET /provenance` payload against its exact allowlist.

    Rejects unexpected keys recursively, enforces strict primitive types (no bools as ints,
    no NaN/Inf floats, strict UTC timestamp, 64-hex digests), and preserves pseudonymization
    disclosure and suppressed-count invariants. Never discards unknown keys silently.
    """
    err = _check_exact_keys(payload, _PUBLIC_PROV_TOP_KEYS, "provenance")
    if err:
        return False, err

    for str_key in ("schema_version", "pipeline_version", "integrity_note"):
        if not isinstance(payload[str_key], str) or not payload[str_key].strip():
            return False, f"provenance.{str_key} must be a non-empty string."

    if not _is_allowed_str(payload["overall_status"], _VALID_OVERALL_STATUSES):
        return False, "provenance.overall_status is invalid."
    if not _is_valid_utc_iso(payload["generated_at_utc"]):
        return False, "provenance.generated_at_utc must be a valid UTC ISO-8601 timestamp."

    completed = payload["completed_stages"]
    if (
        not isinstance(completed, list)
        or not all(_is_allowed_str(s, _CORE_STAGE_NAMES) for s in completed)
        or len(completed) != len(set(completed))
    ):
        return False, "provenance.completed_stages is invalid."

    failed_stage = payload["failed_stage"]
    if failed_stage is not None and not _is_allowed_str(failed_stage, _VALID_FAILED_STAGES):
        return False, "provenance.failed_stage is invalid."

    err_cat = payload["safe_error_category"]
    if err_cat is not None and not _is_allowed_str(err_cat, _ALLOWED_SAFE_ERROR_CATEGORIES):
        return False, "provenance.safe_error_category is invalid."

    # 1. fingerprints
    fps = payload["fingerprints"]
    err = _check_exact_keys(fps, _PUBLIC_PROV_FINGERPRINT_KEYS, "fingerprints")
    if err:
        return False, err
    if not _is_sha256_hex(fps["config_sha256"]):
        return False, "fingerprints.config_sha256 must be a 64-char hex SHA-256."
    if fps["source_dataset_sha256"] is not None and not _is_sha256_hex(fps["source_dataset_sha256"]):
        return False, "fingerprints.source_dataset_sha256 must be null or a 64-char hex SHA-256."
    out_fps = fps["output_artifacts_sha256"]
    if not isinstance(out_fps, dict):
        return False, "fingerprints.output_artifacts_sha256 must be an object."
    for k, v in out_fps.items():
        if not _is_allowed_str(k, _ALLOWED_OUTPUT_ARTIFACT_LABELS):
            return False, "fingerprints.output_artifacts_sha256 contains an unexpected artifact label."
        if not _is_sha256_hex(v):
            return False, "fingerprints.output_artifacts_sha256 values must be 64-char hex SHA-256."

    # 2. non_secret_config
    cfg = payload["non_secret_config"]
    err = _check_exact_keys(cfg, _PUBLIC_PROV_CONFIG_KEYS, "non_secret_config")
    if err:
        return False, err
    for str_key in (
        "pipeline_version",
        "research_query_id",
        "type_2_diabetes_snomed",
        "metformin_rxnorm",
        "hba1c_loinc",
        "hba1c_unit",
        "pseudonym_algorithm",
        "age_calculation_policy",
    ):
        if not isinstance(cfg[str_key], str) or not cfg[str_key].strip():
            return False, f"non_secret_config.{str_key} must be a non-empty string."
    if not _is_non_negative_int(cfg["min_cohort_size"]) or cfg["min_cohort_size"] < 10:
        return False, "non_secret_config.min_cohort_size must be an integer >= 10."
    if not _is_non_negative_int(cfg["min_adult_age"]):
        return False, "non_secret_config.min_adult_age must be a non-negative integer."
    if not _is_finite_float_scalar(cfg["hba1c_strict_threshold"]):
        return False, "non_secret_config.hba1c_strict_threshold must be a finite number."

    # 3. ingestion_summary
    ing = payload["ingestion_summary"]
    err = _check_exact_keys(ing, _PUBLIC_PROV_INGESTION_KEYS, "ingestion_summary")
    if err:
        return False, err
    if not _is_allowed_str(ing["stage_status"], _VALID_STAGE_STATUSES):
        return False, "ingestion_summary.stage_status is invalid."
    if not isinstance(ing["conservation_checks_passed"], bool):
        return False, "ingestion_summary.conservation_checks_passed must be a boolean."
    for k in ("total_rows_read", "total_rows_accepted", "total_rows_rejected"):
        if not _is_non_negative_int_or_none(ing[k]):
            return False, f"ingestion_summary.{k} must be a non-negative integer or null."
    files = ing["files"]
    if not isinstance(files, list):
        return False, "ingestion_summary.files must be a list."
    for item in files:
        err = _check_exact_keys(item, _PUBLIC_PROV_INGESTION_FILE_KEYS, "ingestion_summary.files[]")
        if err:
            return False, err
        if not _is_allowed_str(item["table_name"], _EXPECTED_TABLES):
            return False, "ingestion_summary.files[] contains an unexpected table_name."
        if not isinstance(item["schema_valid"], bool) or not isinstance(item["conservation_check_passed"], bool):
            return False, "ingestion_summary.files[] boolean flag is invalid."
        for k in ("rows_read", "rows_accepted", "rows_rejected"):
            if not _is_non_negative_int(item[k]):
                return False, f"ingestion_summary.files[].{k} must be a non-negative integer."
        err = _check_count_map(item["rejection_counts_by_reason"], _ALLOWED_INGESTION_REJECTION_CODES, "rejection_counts_by_reason")
        if err:
            return False, err
        err = _check_count_map(item["anomaly_counts_by_type"], _ALLOWED_INGESTION_ANOMALY_CODES, "anomaly_counts_by_type")
        if err:
            return False, err

    # 4. normalization_summary
    norm = payload["normalization_summary"]
    err = _check_exact_keys(norm, _PUBLIC_PROV_NORMALIZATION_KEYS, "normalization_summary")
    if err:
        return False, err
    if not _is_allowed_str(norm["stage_status"], _VALID_STAGE_STATUSES):
        return False, "normalization_summary.stage_status is invalid."
    if not isinstance(norm["conservation_checks_passed"], bool):
        return False, "normalization_summary.conservation_checks_passed must be a boolean."
    for k in ("total_rows_in", "total_rows_out", "total_rows_rejected"):
        if not _is_non_negative_int_or_none(norm[k]):
            return False, f"normalization_summary.{k} must be a non-negative integer or null."
    tables = norm["tables"]
    if not isinstance(tables, list):
        return False, "normalization_summary.tables must be a list."
    for item in tables:
        err = _check_exact_keys(item, _PUBLIC_PROV_NORM_TABLE_KEYS, "normalization_summary.tables[]")
        if err:
            return False, err
        if not _is_allowed_str(item["table_name"], _EXPECTED_TABLES):
            return False, "normalization_summary.tables[] contains an unexpected table_name."
        if not isinstance(item["conservation_check_passed"], bool):
            return False, "normalization_summary.tables[].conservation_check_passed must be a boolean."
        for k in ("rows_in", "rows_out", "rows_rejected"):
            if not _is_non_negative_int(item[k]):
                return False, f"normalization_summary.tables[].{k} must be a non-negative integer."
        err = _check_count_map(item["rejection_counts"], _ALLOWED_NORMALIZATION_REJECTION_CODES, "rejection_counts")
        if err:
            return False, err
        err = _check_count_map(item["transformation_counts"], _ALLOWED_NORMALIZATION_TRANSFORMATION_CODES, "transformation_counts")
        if err:
            return False, err
    metrics = norm["metrics"]
    if not isinstance(metrics, dict):
        return False, "normalization_summary.metrics must be an object."
    if metrics:
        err = _check_exact_keys(metrics, _PUBLIC_PROV_NORM_METRICS_KEYS, "normalization_summary.metrics")
        if err:
            return False, err
        err = _check_count_map(
            metrics["date_normalization_rows_by_table"],
            _EXPECTED_TABLES,
            "date_normalization_rows_by_table",
        )
        if err:
            return False, err
        err = _check_count_map(
            metrics["semantic_duplicate_variants_preserved"],
            _ALLOWED_SEMANTIC_DUP_KEYS,
            "semantic_duplicate_variants_preserved",
        )
        if err:
            return False, err
        for k in _PUBLIC_PROV_NORM_METRICS_KEYS - {
            "date_normalization_rows_by_table",
            "semantic_duplicate_variants_preserved",
        }:
            if not _is_non_negative_int(metrics[k]):
                return False, f"normalization_summary.metrics.{k} must be a non-negative integer."

    # 5. privacy_summary
    priv = payload["privacy_summary"]
    err = _check_exact_keys(priv, _PUBLIC_PROV_PRIVACY_KEYS, "privacy_summary")
    if err:
        return False, err
    if not _is_allowed_str(priv["stage_status"], _VALID_STAGE_STATUSES):
        return False, "privacy_summary.stage_status is invalid."
    if priv["classification"] != "pseudonymized":
        return False, "privacy_summary.classification must be 'pseudonymized'."
    if priv["is_anonymized"] is not False:
        return False, "privacy_summary violated pseudonymization disclosure invariant."
    if priv["pseudonym_algorithm"] != "HMAC-SHA256":
        return False, "privacy_summary.pseudonym_algorithm is invalid."
    for k in (
        "patients_pseudonymized",
        "duplicate_pseudonyms_found",
        "direct_identifier_columns_excluded_count",
        "total_columns_excluded_across_tables_count",
    ):
        if not _is_non_negative_int(priv[k]):
            return False, f"privacy_summary.{k} must be a non-negative integer."
    if not _is_non_negative_int(priv["min_cohort_size_policy"]) or priv["min_cohort_size_policy"] < 10:
        return False, "privacy_summary.min_cohort_size_policy must be an integer >= 10."
    for k in (
        "referential_integrity_passed",
        "schema_leakage_passed",
        "value_leakage_passed",
        "secret_leakage_passed",
        "reproducibility_check_passed",
    ):
        if not isinstance(priv[k], bool):
            return False, f"privacy_summary.{k} must be a boolean."
    recon = priv["table_reconciliation"]
    if not isinstance(recon, list):
        return False, "privacy_summary.table_reconciliation must be a list."
    for item in recon:
        err = _check_exact_keys(item, _PUBLIC_PROV_PRIVACY_RECONC_KEYS, "privacy_summary.table_reconciliation[]")
        if err:
            return False, err
        if not _is_allowed_str(item["norm_table"], _EXPECTED_NORM_TABLES):
            return False, "privacy_summary.table_reconciliation[] contains an unexpected table name."
        if not _is_non_negative_int(item["norm_rows"]) or not _is_non_negative_int(item["clean_rows"]):
            return False, "privacy_summary.table_reconciliation[] row counts must be non-negative integers."
        if not isinstance(item["matched"], bool):
            return False, "privacy_summary.table_reconciliation[].matched must be a boolean."

    # 6. research_verification
    rv = payload["research_verification"]
    err = _check_exact_keys(rv, _PUBLIC_PROV_RESEARCH_KEYS, "research_verification")
    if err:
        return False, err
    if not _is_allowed_str(rv["stage_status"], _VALID_STAGE_STATUSES):
        return False, "research_verification.stage_status is invalid."
    for str_key in ("query_id", "pipeline_version", "observational_disclaimer"):
        if not isinstance(rv[str_key], str) or not rv[str_key].strip():
            return False, f"research_verification.{str_key} must be a non-empty string."
    if not _is_allowed_str(rv["sql_validation_status"], _VALID_VALIDATION_STATUSES):
        return False, "research_verification.sql_validation_status is invalid."
    if not _is_allowed_str(rv["independent_python_verification_status"], _VALID_VALIDATION_STATUSES):
        return False, "research_verification.independent_python_verification_status is invalid."
    for k in ("methods_agreed", "final_result_available", "suppressed"):
        if not isinstance(rv[k], bool):
            return False, f"research_verification.{k} must be a boolean."
    min_cs = rv["min_cohort_size"]
    if not _is_non_negative_int(min_cs) or min_cs < 10:
        return False, "research_verification.min_cohort_size must be an integer >= 10."
    q_cnt = rv["qualifying_patient_count"]
    if rv["suppressed"] is True and q_cnt is not None:
        return False, "research_verification exposed a count for a suppressed research result."
    if q_cnt is not None and (not _is_non_negative_int(q_cnt) or q_cnt < min_cs):
        return False, "research_verification.qualifying_patient_count violates minimum cohort threshold."

    return True, None


def validate_public_sample_payload(payload: Any) -> tuple[bool, str | None]:
    """Strictly validate the public `POST /demo/run-sample-pipeline` response contract.

    Mirrors `serialize_public_sample_result()` in `clintrace/api_security.py`,
    rejecting unexpected keys at every nested level without silently discarding them.
    """
    err = _check_exact_keys(payload, _PUBLIC_SAMPLE_TOP_KEYS, "sample")
    if err:
        return False, err

    if payload["run_mode"] != "SYNTHETIC_SAMPLE":
        return False, "sample.run_mode must be 'SYNTHETIC_SAMPLE'."
    if payload["is_reference_dataset"] is not False:
        return False, "sample.is_reference_dataset must be false."
    if not _is_allowed_str(payload["status"], _VALID_OVERALL_STATUSES):
        return False, "sample.status is invalid."
    if not _is_finite_float_scalar(payload["duration_seconds"]) or float(payload["duration_seconds"]) < 0.0:
        return False, "sample.duration_seconds must be a finite non-negative number."
    if payload["privacy_key_source"] != "ephemeral_memory":
        return False, "sample.privacy_key_source must be 'ephemeral_memory'."

    # 1. research_result
    rr = payload["research_result"]
    err = _check_exact_keys(rr, _PUBLIC_SAMPLE_RESEARCH_KEYS, "sample.research_result")
    if err:
        return False, err
    if not isinstance(rr["suppressed"], bool) or not isinstance(rr["methods_agreed"], bool):
        return False, "sample.research_result boolean flags are invalid."
    if not _is_allowed_str(rr["sql_validation_status"], _VALID_VALIDATION_STATUSES):
        return False, "sample.research_result.sql_validation_status is invalid."
    if not _is_allowed_str(rr["independent_python_verification_status"], _VALID_VALIDATION_STATUSES):
        return False, "sample.research_result.independent_python_verification_status is invalid."
    min_cs = rr["min_cohort_size"]
    if not _is_non_negative_int(min_cs) or min_cs < 10:
        return False, "sample.research_result.min_cohort_size must be an integer >= 10."
    q_cnt = rr["qualifying_patient_count"]
    if rr["suppressed"] is True and q_cnt is not None:
        return False, "sample.research_result exposed a count for a suppressed research result."
    if q_cnt is not None and (not _is_non_negative_int(q_cnt) or q_cnt < min_cs):
        return False, "sample.research_result.qualifying_patient_count violates minimum cohort threshold."

    # 2. ingestion_summary
    ing = payload["ingestion_summary"]
    err = _check_exact_keys(ing, _PUBLIC_SAMPLE_INGESTION_KEYS, "sample.ingestion_summary")
    if err:
        return False, err
    for k in ("total_rows_read", "total_rows_accepted", "total_rows_rejected"):
        if not _is_non_negative_int(ing[k]):
            return False, f"sample.ingestion_summary.{k} must be a non-negative integer."
    if not isinstance(ing["conservation_checks_passed"], bool):
        return False, "sample.ingestion_summary.conservation_checks_passed must be a boolean."

    # 3. normalization_summary
    norm = payload["normalization_summary"]
    err = _check_exact_keys(norm, _PUBLIC_SAMPLE_NORMALIZATION_KEYS, "sample.normalization_summary")
    if err:
        return False, err
    for k in ("total_rows_in", "total_rows_out", "total_rows_rejected"):
        if not _is_non_negative_int(norm[k]):
            return False, f"sample.normalization_summary.{k} must be a non-negative integer."
    if not isinstance(norm["conservation_checks_passed"], bool):
        return False, "sample.normalization_summary.conservation_checks_passed must be a boolean."
    for k in (
        "invalid_medication_stop_nulled_rows",
        "globulin_ambiguous_unit_flagged_rows",
        "literal_null_unit_coerced_rows",
    ):
        if not _is_non_negative_int_or_none(norm[k]):
            return False, f"sample.normalization_summary.{k} must be a non-negative integer or null."

    # 4. privacy_summary
    priv = payload["privacy_summary"]
    err = _check_exact_keys(priv, _PUBLIC_SAMPLE_PRIVACY_KEYS, "sample.privacy_summary")
    if err:
        return False, err
    if priv["classification"] != "pseudonymized":
        return False, "sample.privacy_summary.classification must be 'pseudonymized'."
    if priv["is_anonymized"] is not False:
        return False, "sample.privacy_summary violated pseudonymization disclosure invariant."
    if priv["pseudonym_algorithm"] != "HMAC-SHA256":
        return False, "sample.privacy_summary.pseudonym_algorithm must be 'HMAC-SHA256'."
    for k in ("patients_pseudonymized", "duplicate_pseudonyms_found"):
        if not _is_non_negative_int(priv[k]):
            return False, f"sample.privacy_summary.{k} must be a non-negative integer."
    recon = priv["table_reconciliation"]
    if not isinstance(recon, list):
        return False, "sample.privacy_summary.table_reconciliation must be a list."
    for item in recon:
        err = _check_exact_keys(item, _PUBLIC_PROV_PRIVACY_RECONC_KEYS, "sample.privacy_summary.table_reconciliation[]")
        if err:
            return False, err
        if not _is_allowed_str(item["norm_table"], _EXPECTED_NORM_TABLES):
            return False, "sample.privacy_summary.table_reconciliation[] contains an unexpected table name."
        if not _is_non_negative_int(item["norm_rows"]) or not _is_non_negative_int(item["clean_rows"]):
            return False, "sample.privacy_summary.table_reconciliation[] row counts must be non-negative integers."
        if not isinstance(item["matched"], bool):
            return False, "sample.privacy_summary.table_reconciliation[].matched must be a boolean."

    # 5. provenance_summary (strict public provenance schema)
    ok, prov_err = validate_public_provenance_payload(payload["provenance_summary"])
    if not ok:
        return False, f"sample.provenance_summary invalid: {prov_err}"

    return True, None


def provenance_overall_status(result: ApiResult) -> str:
    """Return safe overall status label from a provenance `ApiResult`."""
    if result.status == "OK" and isinstance(result.data, dict):
        return str(result.data.get("overall_status", "UNKNOWN"))
    return "UNAVAILABLE"


def _parse_retry_after(response: httpx.Response) -> int | None:
    raw = response.headers.get("retry-after")
    if not raw:
        return None
    try:
        parsed = int(raw.strip())
    except ValueError:
        return None
    return parsed if parsed > 0 else None


def _safe_error_detail(response: httpx.Response) -> tuple[str | None, str | None, int | None]:
    """Extract only structured safe JSON error fields; never echo raw HTML/text bodies."""
    try:
        body = response.json()
    except ValueError:
        return None, None, None
    if not isinstance(body, dict):
        return None, None, None
    detail = body.get("detail") if isinstance(body.get("detail"), dict) else body
    raw_code = detail.get("error")
    raw_msg = detail.get("message")
    raw_min = detail.get("min_cohort_size")
    code = raw_code[:80] if isinstance(raw_code, str) and raw_code.strip() else None
    msg = raw_msg[:400] if isinstance(raw_msg, str) and raw_msg.strip() else None
    min_cs = raw_min if isinstance(raw_min, int) and not isinstance(raw_min, bool) else None
    return code, msg, min_cs


class CohortProofApiClient:
    """Thin, safe HTTP client for the CohortProof aggregate-only FastAPI service."""

    def __init__(
        self,
        base_url: str = FALLBACK_API_BASE_URL,
        *,
        timeout: float | None = None,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        normalized, err = normalize_api_base_url(base_url)
        self._config_error = err
        self.base_url = normalized or ""
        self._is_loopback = bool(normalized) and is_loopback_url(normalized)
        self.timeout = (
            float(timeout)
            if timeout is not None
            else (LOOPBACK_REQUEST_TIMEOUT if self._is_loopback else REMOTE_REQUEST_TIMEOUT)
        )
        self._transport = transport

    @property
    def is_configured(self) -> bool:
        return self._config_error is None and bool(self.base_url)

    @property
    def is_remote(self) -> bool:
        return self.is_configured and not self._is_loopback

    @property
    def trust_env(self) -> bool:
        """Bypass env proxies for loopback hosts; preserve them for remote API hosts."""
        return not self._is_loopback

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        timeout: float | None = None,
    ) -> ApiResult:
        if not self.is_configured:
            return ApiResult(
                status="INVALID_CONFIG",
                error_code="INVALID_API_URL",
                error_message=self._config_error or "Backend API URL is not configured validly.",
            )

        clean_params = (
            {k: v for k, v in params.items() if v is not None and v != ""}
            if params
            else None
        )
        url = f"{self.base_url}{path}"
        effective_timeout = self.timeout if timeout is None else float(timeout)

        try:
            with httpx.Client(
                timeout=effective_timeout,
                transport=self._transport,
                trust_env=self.trust_env,
            ) as client:
                if method.upper() == "POST":
                    # Intentionally sends an empty body with zero upload or query payload.
                    response = client.post(url)
                else:
                    response = client.get(url, params=clean_params)
        except httpx.TimeoutException:
            msg = (
                "The remote backend took longer than expected to respond. "
                "Free-tier hosts may take up to a minute to wake from idle — please retry shortly."
                if self.is_remote
                else "The local CohortProof API timed out while handling the request. Please retry."
            )
            return ApiResult(
                status="TIMEOUT",
                error_code="API_TIMEOUT",
                error_message=msg,
                is_cold_start_hint=self.is_remote,
            )
        except httpx.RequestError:
            msg = (
                "Unable to reach the remote CohortProof API. "
                "If the service was idle, it may be waking up — wait a few seconds and retry."
                if self.is_remote
                else "Unable to reach the local CohortProof Query API. Start the backend service and click Retry Connection."
            )
            return ApiResult(
                status="UNAVAILABLE",
                error_code="API_UNREACHABLE",
                error_message=msg,
                is_cold_start_hint=self.is_remote,
            )

        if response.status_code == 200:
            try:
                data = response.json()
            except ValueError:
                return ApiResult(
                    status="ERROR",
                    http_status=200,
                    error_code="INVALID_API_JSON",
                    error_message="Backend returned non-JSON content.",
                )
            if not isinstance(data, dict):
                return ApiResult(
                    status="ERROR",
                    http_status=200,
                    error_code="INVALID_API_PAYLOAD",
                    error_message="Backend returned an unexpected payload structure.",
                )
            return ApiResult(status="OK", data=data, http_status=200)

        err_code, err_msg, min_cs = _safe_error_detail(response)
        status_code = response.status_code

        if status_code == 403 and err_code == "COHORT_SUPPRESSED":
            return ApiResult(
                status="SUPPRESSED",
                http_status=403,
                error_code="COHORT_SUPPRESSED",
                error_message=err_msg or "Cohort refused under minimum privacy threshold policy.",
                min_cohort_size=min_cs,
            )
        if status_code == 409:
            return ApiResult(
                status="BUSY",
                http_status=409,
                error_code=err_code or "SAMPLE_RUN_BUSY",
                error_message=err_msg or "A synthetic sample pipeline run is already in progress. Please retry shortly.",
            )
        if status_code == 422:
            return ApiResult(
                status="INVALID_PARAMS",
                http_status=422,
                error_code=err_code or "INVALID_QUERY_PARAMETERS",
                error_message=err_msg or "One or more query parameters were rejected.",
            )
        if status_code == 429:
            retry_after = _parse_retry_after(response)
            wait_hint = (
                f" Please wait about {retry_after} seconds before retrying."
                if retry_after is not None
                else " Please wait briefly before retrying."
            )
            return ApiResult(
                status="RATE_LIMITED",
                http_status=429,
                error_code=err_code or "RATE_LIMITED",
                error_message=(err_msg or "Too many requests sent to the backend.") + wait_hint,
                retry_after_seconds=retry_after,
            )
        if status_code in {502, 503}:
            app_specific_503 = err_code in {
                "PROVENANCE_UNAVAILABLE",
                "SAMPLE_RUN_UNAVAILABLE",
                "RESEARCH_UNAVAILABLE",
                "DATABASE_UNAVAILABLE",
                "DATABASE_TIMEOUT",
            }
            cold_hint = self.is_remote and not app_specific_503
            default_msg = (
                "The remote backend is currently waking up or temporarily unavailable. Please retry in a few seconds."
                if cold_hint
                else f"The backend reported the requested resource is temporarily unavailable (HTTP {status_code})."
            )
            return ApiResult(
                status="UNAVAILABLE",
                http_status=status_code,
                error_code=err_code or f"HTTP_{status_code}",
                error_message=err_msg or default_msg,
                is_cold_start_hint=cold_hint,
            )
        if status_code == 504:
            app_timeout = err_code in {"QUERY_TIMEOUT", "SAMPLE_RUN_TIMEOUT"}
            cold_hint = self.is_remote and not app_timeout
            default_msg = (
                "The remote backend timed out while starting or processing the request. Please retry shortly."
                if cold_hint
                else "The backend operation exceeded its execution deadline. Please retry."
            )
            return ApiResult(
                status="TIMEOUT",
                http_status=504,
                error_code=err_code or "HTTP_504",
                error_message=err_msg or default_msg,
                is_cold_start_hint=cold_hint,
            )

        return ApiResult(
            status="ERROR",
            http_status=status_code,
            error_code=err_code or f"HTTP_{status_code}",
            error_message=err_msg or f"API request failed with HTTP {status_code}.",
        )

    def get_health(self) -> ApiResult:
        return self._request("GET", "/health")

    def get_privacy_policy(self) -> ApiResult:
        return self._request("GET", "/privacy/policy")

    def get_research_result(self) -> ApiResult:
        return self._request("GET", "/research/metformin-hba1c")

    def get_provenance(self) -> ApiResult:
        res = self._request("GET", "/provenance")
        if res.status != "OK" or res.data is None:
            return res
        ok, err = validate_public_provenance_payload(res.data)
        if not ok:
            return ApiResult(
                status="ERROR",
                http_status=200,
                error_code="INVALID_PROVENANCE_PAYLOAD",
                error_message=err or "Public provenance payload failed validation.",
            )
        return res

    def run_sample_demo(self) -> ApiResult:
        """Trigger the controlled synthetic 4-CSV pipeline demo with an empty POST body."""
        effective_timeout = max(self.timeout, demo_timeout_for_url(self.base_url))
        res = self._request("POST", "/demo/run-sample-pipeline", timeout=effective_timeout)
        if res.status != "OK" or res.data is None:
            return res
        ok, err = validate_public_sample_payload(res.data)
        if not ok:
            return ApiResult(
                status="ERROR",
                http_status=200,
                error_code="INVALID_DEMO_PAYLOAD",
                error_message=err or "Synthetic sample pipeline response failed validation.",
            )
        return res

    def get_diagnoses(
        self,
        *,
        code: str | None = None,
        search: str | None = None,
        limit: int = 25,
    ) -> ApiResult:
        return self._request(
            "GET",
            "/aggregate/diagnoses",
            params={"code": code, "search": search, "limit": limit},
        )

    def get_medications(
        self,
        *,
        code: str | None = None,
        generic_name: str | None = None,
        search: str | None = None,
        limit: int = 25,
    ) -> ApiResult:
        return self._request(
            "GET",
            "/aggregate/medications",
            params={"code": code, "generic_name": generic_name, "search": search, "limit": limit},
        )

    def get_labs(
        self,
        *,
        code: str | None = None,
        unit: str | None = None,
        gt: float | None = None,
        lt: float | None = None,
        limit: int = 25,
    ) -> ApiResult:
        return self._request(
            "GET",
            "/aggregate/labs",
            params={"code": code, "unit": unit, "gt": gt, "lt": lt, "limit": limit},
        )


# Backward-compatible alias for any callers/tests using the original class name.
ClinTraceApiClient = CohortProofApiClient


def load_dashboard_snapshot(
    *,
    api_base_url: str = FALLBACK_API_BASE_URL,
    api_source: str = "default",
    transport: httpx.BaseTransport | None = None,
) -> DashboardSnapshot:
    """Collect a fresh snapshot exclusively from the FastAPI backend."""
    fetched_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    client = CohortProofApiClient(api_base_url, transport=transport)
    if not client.is_configured:
        cfg_err = ApiResult(
            status="INVALID_CONFIG",
            error_code="INVALID_API_URL",
            error_message=client._config_error or "Backend API URL is invalid.",
        )
        return DashboardSnapshot(
            health=cfg_err,
            privacy_policy=cfg_err,
            research=cfg_err,
            provenance=cfg_err,
            api_base_url="",
            api_source=api_source,
            backend_mode="Invalid configuration",
            fetched_at_utc=fetched_at,
            warnings=[cfg_err.error_message or "Backend API URL is invalid."],
        )

    health = client.get_health()
    if health.status == "OK":
        privacy_policy = client.get_privacy_policy()
        research = client.get_research_result()
        provenance = client.get_provenance()
    else:
        propagated = ApiResult(
            status=health.status,
            http_status=health.http_status,
            error_code=health.error_code,
            error_message=health.error_message,
            is_cold_start_hint=health.is_cold_start_hint,
        )
        privacy_policy = propagated
        research = propagated
        provenance = propagated

    warnings: list[str] = []
    if health.status != "OK":
        warnings.append(health.error_message or "Query API unavailable.")
    elif provenance.status != "OK":
        warnings.append(provenance.error_message or "Public provenance endpoint unavailable.")

    return DashboardSnapshot(
        health=health,
        privacy_policy=privacy_policy,
        research=research,
        provenance=provenance,
        api_base_url=client.base_url,
        api_source=api_source,
        backend_mode=friendly_backend_mode(client.base_url),
        fetched_at_utc=fetched_at,
        warnings=warnings,
    )


def format_int(value: Any) -> str:
    """Format strict non-bool integers with thousands separators, else em-dash."""
    if isinstance(value, int) and not isinstance(value, bool):
        return f"{value:,}"
    return "—"


def safe_get(mapping: dict[str, Any] | None, *keys: str, default: Any = None) -> Any:
    """Safely traverse nested dicts without raising on missing optional fields."""
    cur: Any = mapping
    for key in keys:
        if not isinstance(cur, dict) or key not in cur:
            return default
        cur = cur[key]
    return cur if cur is not None else default
