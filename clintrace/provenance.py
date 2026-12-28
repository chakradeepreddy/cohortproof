"""Phase 8: Data Provenance & Quality Ledger (hardened allowlist schema v1.3.0).

Consolidates safe aggregate evidence from the existing Phase 1-4 stage reports
(`ingestion_report.json`, `normalization_report.json`, `privacy_report.json`,
`research_report.json`) plus SHA-256 input/output fingerprints into a single
schema-versioned, privacy-safe JSON audit ledger (`outputs/provenance_ledger.json`).

IMPORTANT BOUNDARIES:
- Primary privacy control is a STRICT allowlist schema for every object, nested
  object, reason/anomaly/transformation/rule code, artifact label, algorithm label,
  version, and canonical disclaimer string — NOT reliance on a finite forbidden-key
  blacklist (no finite blacklist can guarantee detection of all possible PII).
- `validate_ledger()` independently enforces all config value invariants, config
  and dataset SHA-256 recomputation, per-table and cross-stage row conservation,
  privacy/research SUCCESS invariants, UTC-only timestamps, and logical artifact labels.
- Complete `SUCCESS` requires all four core stages to pass AND valid 64-hex
  SHA-256 fingerprints for both the source dataset and the clean DB artifact.
  When all core stages pass but either fingerprint input is omitted, the ledger
  explicitly reports `PARTIAL` (exit code 2 in CLI), never `SUCCESS`.
- Fingerprints prove byte-level identity/integrity of inputs, non-secret
  configuration, and output artifacts — they do NOT prove clinical or medical correctness.
- Pseudonymized data is NEVER classified as anonymized.
"""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from clintrace import __version__
from clintrace.config import DEFAULT_OUTPUT_DIR, MIN_COHORT_SIZE, TABLE_SCHEMAS
from clintrace.research import (
    HBA1C_LOINC_CODE,
    HBA1C_THRESHOLD,
    HBA1C_UNIT,
    METFORMIN_RXNORM_CODE,
    MIN_ADULT_AGE,
    T2D_SNOMED_CODE,
)

LEDGER_SCHEMA_VERSION = "1.3.0"
DEFAULT_PROVENANCE_LEDGER_PATH = DEFAULT_OUTPUT_DIR / "provenance_ledger.json"

CLEAN_DB_ARTIFACT_LABEL = "clean_database"
ALLOWED_OUTPUT_ARTIFACT_LABELS: frozenset[str] = frozenset({CLEAN_DB_ARTIFACT_LABEL})

RESEARCH_QUERY_ID = "metformin_t2d_hba1c_v1"
EXPECTED_PSEUDONYM_ALGORITHM = "HMAC-SHA256"
EXPECTED_AGE_POLICY = "calendar_birthday_exact_years"
EXPECTED_PSEUDONYM_REPRESENTATION = "prefixed 128-bit truncated HMAC hex token"
EXPECTED_FREE_TEXT_FIELDS_EXCLUDED: tuple[str, ...] = (
    "observations.value_raw",
    "observations.value_text",
    "observations.unit_original",
)
EXPECTED_FREE_TEXT_NOTE = (
    "unavailable (column dropped wholesale during privacy minimization)"
)
EXPECTED_UNAVAILABLE_METRICS: tuple[str, ...] = (
    "field_level_before_after_diff_counts",
    "external_rxnorm_authority_validation",
    "non_hba1c_physiological_range_corrections",
)
EXPECTED_OBSERVATIONAL_DISCLAIMER = (
    "This result is an observational cohort count derived from synthetic clinical data. "
    "It does NOT establish clinical efficacy or imply that metformin caused any HbA1c change."
)
EXPECTED_INTEGRITY_NOTE = (
    "SHA-256 fingerprints verify byte-level identity/integrity of inputs, "
    "non-secret configuration, and output artifacts. They do NOT prove clinical "
    "or medical correctness of the source data or findings."
)

REQUIRED_LEDGER_SECTIONS: tuple[str, ...] = (
    "run_metadata",
    "source_ingestion",
    "normalization",
    "privacy",
    "research_verification",
    "pipeline_integrity",
)

EXPECTED_TABLE_NAMES: tuple[str, ...] = tuple(s.table_name for s in TABLE_SCHEMAS)
EXPECTED_TABLE_SET: frozenset[str] = frozenset(EXPECTED_TABLE_NAMES)
EXPECTED_FILENAME_BY_TABLE: dict[str, str] = {s.table_name: s.filename for s in TABLE_SCHEMAS}
EXPECTED_NORM_TABLE_SET: frozenset[str] = frozenset(f"norm_{name}" for name in EXPECTED_TABLE_NAMES)

CORE_STAGE_NAMES: tuple[str, ...] = ("ingestion", "normalization", "privacy", "research")
CANONICAL_CHECK_ORDER: tuple[str, ...] = (
    "source_dataset",
    "ingestion",
    "normalization",
    "privacy",
    "research",
    "output_artifact",
)
VALID_FAILED_STAGES: frozenset[str] = frozenset(CANONICAL_CHECK_ORDER)
VALID_STAGE_STATUSES: frozenset[str] = frozenset({"SUCCESS", "FAILED", "UNAVAILABLE", "MALFORMED"})
VALID_OVERALL_STATUSES: frozenset[str] = frozenset({"SUCCESS", "PARTIAL", "FAILED"})
VALID_VALIDATION_STATUSES: frozenset[str] = frozenset({"PASSED", "FAILED"})

ALLOWED_SAFE_ERROR_CATEGORIES: frozenset[str] = frozenset(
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

# Strict key allowlists for every object and nested object in the ledger.
ALLOWED_RUN_METADATA_KEYS: frozenset[str] = frozenset(
    {
        "run_id",
        "pipeline_version",
        "generated_at_utc",
        "overall_status",
        "config_fingerprint_sha256",
        "source_dataset_fingerprint_sha256",
        "non_secret_config",
    }
)
ALLOWED_NON_SECRET_CONFIG_KEYS: frozenset[str] = frozenset(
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
ALLOWED_INGESTION_SUMMARY_KEYS: frozenset[str] = frozenset(
    {
        "stage_status",
        "conservation_checks_passed",
        "total_rows_read",
        "total_rows_accepted",
        "total_rows_rejected",
        "files",
    }
)
ALLOWED_INGESTION_MINIMAL_KEYS: frozenset[str] = frozenset({"stage_status", "files"})
ALLOWED_INGESTION_FILE_KEYS: frozenset[str] = frozenset(
    {
        "table_name",
        "filename",
        "sha256_fingerprint",
        "schema_valid",
        "rows_read",
        "rows_accepted",
        "rows_rejected",
        "rejection_counts_by_reason",
        "anomaly_counts_by_type",
        "conservation_check_passed",
    }
)
ALLOWED_NORMALIZATION_SUMMARY_KEYS: frozenset[str] = frozenset(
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
ALLOWED_NORMALIZATION_MINIMAL_KEYS: frozenset[str] = frozenset({"stage_status", "tables"})
ALLOWED_NORMALIZATION_TABLE_KEYS: frozenset[str] = frozenset(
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
ALLOWED_NORMALIZATION_METRICS_KEYS: frozenset[str] = frozenset(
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
        "unavailable_metrics",
    }
)
ALLOWED_SEMANTIC_DUP_KEYS: frozenset[str] = frozenset({"medications", "observations"})
ALLOWED_PRIVACY_MINIMAL_KEYS: frozenset[str] = frozenset({"stage_status"})
ALLOWED_PRIVACY_FULL_KEYS: frozenset[str] = frozenset(
    {
        "stage_status",
        "classification",
        "is_anonymized",
        "pseudonym_algorithm",
        "pseudonym_representation",
        "patients_pseudonymized",
        "duplicate_pseudonyms_found",
        "direct_identifier_columns_excluded_count",
        "total_columns_excluded_across_tables_count",
        "free_text_fields_excluded",
        "free_text_values_removed_row_count",
        "free_text_values_removed_note",
        "referential_integrity_passed",
        "schema_leakage_passed",
        "value_leakage_passed",
        "secret_leakage_passed",
        "reproducibility_check_passed",
        "min_cohort_size_policy",
        "table_reconciliation",
    }
)
ALLOWED_LEDGER_PRIVACY_RECONCILIATION_KEYS: frozenset[str] = frozenset(
    {
        "norm_table",
        "norm_rows",
        "clean_rows",
        "matched",
    }
)
ALLOWED_RESEARCH_MINIMAL_KEYS: frozenset[str] = frozenset({"stage_status"})
ALLOWED_RESEARCH_KEYS: frozenset[str] = frozenset(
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
ALLOWED_PIPELINE_INTEGRITY_KEYS: frozenset[str] = frozenset(
    {
        "ledger_schema_version",
        "overall_status",
        "completed_stages",
        "failed_stage",
        "safe_error_category",
        "input_dataset_fingerprint_sha256",
        "output_artifact_fingerprints_sha256",
        "integrity_note",
    }
)

# Strict allowlists for copied code identifiers from Phase 1-2 stage reports.
ALLOWED_INGESTION_REJECTION_CODES: frozenset[str] = frozenset(
    {
        "MALFORMED_ROW",
        "MISSING_PATIENT_ID",
        "DUPLICATE_PATIENT_ID",
        "UNKNOWN_PATIENT_REFERENCE",
        "EXACT_DUPLICATE_ROW",
    }
)
ALLOWED_INGESTION_ANOMALY_CODES: frozenset[str] = frozenset(
    {
        "MED_STOP_BEFORE_START",
        "MED_SEMANTIC_DUPLICATE_VARIANT",
        "OBS_SEMANTIC_DUPLICATE_VARIANT",
        "COND_STOP_BEFORE_START",
        "DEATH_BEFORE_BIRTH",
    }
)
ALLOWED_NORMALIZATION_REJECTION_CODES: frozenset[str] = frozenset(
    {
        "INVALID_DATE",
        "MISSING_REQUIRED_DATE",
        "MISSING_UNIT_NUMERIC",
        "NON_NUMERIC_LAB_VALUE",
        "UNEXPECTED_LAB_UNIT",
        "UNKNOWN_PATIENT_REFERENCE",
    }
)
ALLOWED_NORMALIZATION_TRANSFORMATION_CODES: frozenset[str] = frozenset(
    {
        "MED_STOP_BEFORE_START_NULLED",
        "MED_INVALID_STOP_NULLED",
        "COND_STOP_BEFORE_START_NULLED",
        "COND_INVALID_STOP_NULLED",
        "PAT_INVALID_DEATHDATE_NULLED",
        "OBS_SYNONYM_UNIT_NORMALIZED",
    }
)
# Exact 19 rules_audit rule IDs defined in clintrace/normalization.py.
ALLOWED_NORMALIZATION_RULE_IDS: frozenset[str] = frozenset(
    {
        "PAT_DATE_STANDARDIZE",
        "PAT_INVALID_DEATHDATE_NULLED",
        "PAT_LITERAL_NULL_COERCED",
        "COND_DATE_STANDARDIZE",
        "COND_INVALID_STOP_NULLED",
        "MED_DATE_STANDARDIZE",
        "MED_STOP_BEFORE_START_NULLED",
        "MED_INVALID_STOP_NULLED",
        "MED_GENERIC_EXACT_CODE_MAP",
        "MED_GENERIC_RULE_CLEANED",
        "MED_AMBIGUOUS_BRAND_ONLY",
        "MED_SEMANTIC_DUP_PRESERVED",
        "OBS_DATE_STANDARDIZE",
        "OBS_LITERAL_NULL_UNIT_COERCED",
        "OBS_SYNONYM_UNIT_NORMALIZED",
        "OBS_GLOBULIN_AMBIGUOUS_FLAGGED",
        "OBS_EGFR_DISTINCT_DEF_FLAGGED",
        "OBS_HBA1C_VALIDATED",
        "OBS_SEMANTIC_DUP_PRESERVED",
    }
)

ALLOWED_PRIVACY_RECONCILIATION_KEYS: frozenset[str] = frozenset(
    {
        "norm_table",
        "clean_table",
        "norm_rows",
        "clean_rows",
        "matched",
        "columns_removed",
        "columns_retained",
    }
)
ALLOWED_PRIVACY_ID_CATEGORIES: frozenset[str] = frozenset(
    {
        "direct_patient_identifiers",
        "restricted_dates",
        "clinical_system_identifiers",
        "quasi_identifiers_and_financials_removed",
        "free_text_and_raw_value_fields_removed",
        "internal_lineage_columns_removed",
    }
)

_HASH_CHUNK_BYTES = 1024 * 1024  # 1 MiB streaming chunks
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


class ProvenanceValidationError(ValueError):
    """Raised when a generated provenance ledger fails structural or allowlist validation."""


def _is_strict_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_non_negative_int(value: Any) -> bool:
    return _is_strict_int(value) and value >= 0


def _is_non_negative_int_or_none(value: Any) -> bool:
    return value is None or _is_non_negative_int(value)


def _is_sha256_hex(value: Any) -> bool:
    return isinstance(value, str) and bool(_SHA256_RE.fullmatch(value))


def _is_valid_uuid(value: Any) -> bool:
    if not isinstance(value, str) or not value:
        return False
    try:
        uuid.UUID(value)
    except ValueError:
        return False
    return True


def _is_valid_utc_iso(value: Any) -> bool:
    """Require a timezone-aware ISO-8601 timestamp whose UTC offset is strictly zero."""
    if not isinstance(value, str) or not value:
        return False
    try:
        dt = datetime.fromisoformat(value)
    except ValueError:
        return False
    return dt.tzinfo is not None and dt.utcoffset() == timedelta(0)


def _require_exact_keys(obj: Any, expected: frozenset[str], label: str) -> None:
    if not isinstance(obj, dict):
        raise ProvenanceValidationError(f"{label} must be an object.")
    actual = set(obj.keys())
    if actual != expected:
        extra = sorted(actual - expected)
        missing = sorted(expected - actual)
        raise ProvenanceValidationError(
            f"{label} keys mismatch (unexpected={extra}, missing={missing})."
        )


def _is_string_list(value: Any) -> bool:
    return isinstance(value, list) and all(isinstance(item, str) for item in value)


def _validate_safe_count_map(
    obj: Any,
    allowed_keys: frozenset[str],
    label: str,
) -> None:
    if not isinstance(obj, dict):
        raise ProvenanceValidationError(f"{label} must be an object.")
    for key, value in obj.items():
        if not isinstance(key, str) or key not in allowed_keys:
            raise ProvenanceValidationError(f"Unexpected code '{key}' in {label}.")
        if not _is_non_negative_int(value):
            raise ProvenanceValidationError(f"{label}.{key} must be a non-negative integer.")


def compute_file_sha256(file_path: Path) -> str:
    """Compute SHA-256 hex digest of a file using constant-memory streaming reads."""
    digest = hashlib.sha256()
    with Path(file_path).open("rb") as handle:
        while True:
            chunk = handle.read(_HASH_CHUNK_BYTES)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def compute_dataset_fingerprint(file_hashes: dict[str, str]) -> str:
    """Deterministically hash the four source CSV SHA-256 digests in canonical table order."""
    ordered_parts = []
    for schema in TABLE_SCHEMAS:
        digest = file_hashes.get(schema.filename)
        if not _is_sha256_hex(digest):
            raise ValueError(f"Missing or invalid SHA-256 digest for {schema.filename}")
        ordered_parts.append(f"{schema.filename}:{digest}")
    return hashlib.sha256("\n".join(ordered_parts).encode("utf-8")).hexdigest()


def build_non_secret_config(
    *,
    min_cohort_size: int = MIN_COHORT_SIZE,
    pipeline_version: str = __version__,
) -> dict[str, Any]:
    """Return a strict allowlist of non-secret scalar configuration parameters."""
    if not _is_strict_int(min_cohort_size) or min_cohort_size < MIN_COHORT_SIZE:
        raise ValueError(f"min_cohort_size must be an integer >= {MIN_COHORT_SIZE}.")
    if not isinstance(pipeline_version, str) or pipeline_version != __version__:
        raise ValueError(f"pipeline_version must match package version '{__version__}'.")

    return {
        "pipeline_version": pipeline_version,
        "min_cohort_size": min_cohort_size,
        "research_query_id": RESEARCH_QUERY_ID,
        "type_2_diabetes_snomed": T2D_SNOMED_CODE,
        "metformin_rxnorm": METFORMIN_RXNORM_CODE,
        "hba1c_loinc": HBA1C_LOINC_CODE,
        "hba1c_unit": HBA1C_UNIT,
        "hba1c_strict_threshold": HBA1C_THRESHOLD,
        "min_adult_age": MIN_ADULT_AGE,
        "pseudonym_algorithm": EXPECTED_PSEUDONYM_ALGORITHM,
        "age_calculation_policy": EXPECTED_AGE_POLICY,
    }


def compute_config_fingerprint(config: dict[str, Any]) -> str:
    """Deterministically SHA-256 hash canonical JSON of allowlisted scalar config values."""
    if not isinstance(config, dict) or set(config.keys()) != ALLOWED_NON_SECRET_CONFIG_KEYS:
        raise ValueError("Configuration must contain exactly the allowlisted non-secret keys.")
    for key, value in config.items():
        if not isinstance(value, (str, int, float)) or isinstance(value, bool):
            raise ValueError(f"Configuration value for '{key}' must be a non-bool scalar.")
    canonical = json.dumps(config, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _load_json_report(path: Path) -> tuple[dict[str, Any] | None, str | None]:
    """Load a stage JSON report safely. Returns `(data, safe_error_category)`."""
    if not path.exists() or not path.is_file():
        return None, "MISSING_STAGE_REPORT"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None, "MALFORMED_STAGE_REPORT"
    if not isinstance(data, dict):
        return None, "MALFORMED_STAGE_REPORT"
    return data, None


def _rule_count(rules_by_id: dict[str, int], rule_id: str) -> int | None:
    val = rules_by_id.get(rule_id)
    return val if _is_non_negative_int(val) else None


def _summarize_ingestion(
    data: dict[str, Any] | None,
    file_hashes: dict[str, str],
) -> tuple[dict[str, Any], bool, str | None]:
    if data is None:
        return {"stage_status": "UNAVAILABLE", "files": []}, False, "MISSING_STAGE_REPORT"

    try:
        raw_tables = data["tables"]
        if not isinstance(raw_tables, list):
            return {"stage_status": "MALFORMED", "files": []}, False, "MALFORMED_STAGE_REPORT"

        seen_names: list[str] = []
        by_name: dict[str, dict[str, Any]] = {}
        for entry in raw_tables:
            if not isinstance(entry, dict) or not isinstance(entry.get("table_name"), str):
                return {"stage_status": "MALFORMED", "files": []}, False, "MALFORMED_STAGE_REPORT"
            tname = entry["table_name"]
            seen_names.append(tname)
            by_name[tname] = entry

        if (
            len(seen_names) != len(TABLE_SCHEMAS)
            or len(set(seen_names)) != len(seen_names)
            or set(seen_names) != EXPECTED_TABLE_SET
        ):
            return {"stage_status": "FAILED", "files": []}, False, "RECONCILIATION_MISMATCH"

        files_summary: list[dict[str, Any]] = []
        total_read = 0
        total_accepted = 0
        total_rejected = 0
        all_reconciled = True
        all_schemas_valid = True

        for schema in TABLE_SCHEMAS:
            t = by_name[schema.table_name]
            if (
                not _is_non_negative_int(t.get("rows_read"))
                or not _is_non_negative_int(t.get("rows_accepted"))
                or not _is_non_negative_int(t.get("rows_rejected"))
                or not isinstance(t.get("schema_valid"), bool)
                or not isinstance(t.get("conservation_check_passed"), bool)
            ):
                return {"stage_status": "MALFORMED", "files": []}, False, "MALFORMED_STAGE_REPORT"

            r_read = t["rows_read"]
            r_acc = t["rows_accepted"]
            r_rej = t["rows_rejected"]
            schema_valid = t["schema_valid"]
            if not schema_valid:
                all_schemas_valid = False

            rejection_reasons: dict[str, int] = {}
            for src_key, reason_code in (
                ("malformed_rows", "MALFORMED_ROW"),
                ("missing_patient_id_rows", "MISSING_PATIENT_ID"),
                ("duplicate_patient_id_rows", "DUPLICATE_PATIENT_ID"),
                ("unknown_patient_rows", "UNKNOWN_PATIENT_REFERENCE"),
                ("exact_duplicates_removed", "EXACT_DUPLICATE_ROW"),
            ):
                raw_cnt = t.get(src_key, 0)
                if not _is_non_negative_int(raw_cnt):
                    return {"stage_status": "MALFORMED", "files": []}, False, "MALFORMED_STAGE_REPORT"
                if raw_cnt > 0:
                    rejection_reasons[reason_code] = raw_cnt

            reconciled = (
                (r_read == (r_acc + r_rej))
                and (sum(rejection_reasons.values()) == r_rej)
                and t["conservation_check_passed"]
            )
            if not reconciled:
                all_reconciled = False

            raw_anomalies = t.get("anomaly_counts", {})
            if raw_anomalies is None:
                raw_anomalies = {}
            if not isinstance(raw_anomalies, dict):
                return {"stage_status": "MALFORMED", "files": []}, False, "MALFORMED_STAGE_REPORT"

            anomaly_counts: dict[str, int] = {}
            for k, v in raw_anomalies.items():
                if not isinstance(k, str) or k not in ALLOWED_INGESTION_ANOMALY_CODES:
                    return {"stage_status": "MALFORMED", "files": []}, False, "MALFORMED_STAGE_REPORT"
                if not _is_non_negative_int(v):
                    return {"stage_status": "MALFORMED", "files": []}, False, "MALFORMED_STAGE_REPORT"
                anomaly_counts[k] = v

            files_summary.append(
                {
                    "table_name": schema.table_name,
                    "filename": schema.filename,
                    "sha256_fingerprint": file_hashes.get(schema.filename),
                    "schema_valid": schema_valid,
                    "rows_read": r_read,
                    "rows_accepted": r_acc,
                    "rows_rejected": r_rej,
                    "rejection_counts_by_reason": rejection_reasons,
                    "anomaly_counts_by_type": anomaly_counts,
                    "conservation_check_passed": reconciled,
                }
            )
            total_read += r_read
            total_accepted += r_acc
            total_rejected += r_rej

        totals_ok = (
            _is_non_negative_int(data.get("total_rows_read"))
            and _is_non_negative_int(data.get("total_rows_accepted"))
            and _is_non_negative_int(data.get("total_rows_rejected"))
            and total_read == data["total_rows_read"]
            and total_accepted == data["total_rows_accepted"]
            and total_rejected == data["total_rows_rejected"]
            and data.get("all_conservation_checks_passed") is True
        )

        stage_ok = (
            data.get("status") == "SUCCESS"
            and all_schemas_valid
            and all_reconciled
            and totals_ok
        )
        err: str | None = None
        if data.get("status") != "SUCCESS":
            err = "STAGE_FAILED"
        elif not all_schemas_valid:
            err = "SCHEMA_VALIDATION_FAILED"
        elif not (all_reconciled and totals_ok):
            err = "RECONCILIATION_MISMATCH"

        summary = {
            "stage_status": "SUCCESS" if stage_ok else "FAILED",
            "conservation_checks_passed": all_reconciled and totals_ok,
            "total_rows_read": total_read,
            "total_rows_accepted": total_accepted,
            "total_rows_rejected": total_rejected,
            "files": files_summary,
        }
        return summary, stage_ok, err
    except (KeyError, TypeError, ValueError):
        return {"stage_status": "MALFORMED", "files": []}, False, "MALFORMED_STAGE_REPORT"


def _summarize_normalization(
    data: dict[str, Any] | None,
    ingestion_summary: dict[str, Any],
    ingestion_ok: bool,
) -> tuple[dict[str, Any], bool, str | None]:
    if data is None:
        return {"stage_status": "UNAVAILABLE", "tables": []}, False, "MISSING_STAGE_REPORT"

    try:
        raw_tables = data["tables"]
        raw_audit = data.get("rules_audit", [])
        if not isinstance(raw_tables, list) or not isinstance(raw_audit, list):
            return {"stage_status": "MALFORMED", "tables": []}, False, "MALFORMED_STAGE_REPORT"

        seen_names: list[str] = []
        by_name: dict[str, dict[str, Any]] = {}
        for entry in raw_tables:
            if not isinstance(entry, dict) or not isinstance(entry.get("table_name"), str):
                return {"stage_status": "MALFORMED", "tables": []}, False, "MALFORMED_STAGE_REPORT"
            tname = entry["table_name"]
            seen_names.append(tname)
            by_name[tname] = entry

        if (
            len(seen_names) != len(TABLE_SCHEMAS)
            or len(set(seen_names)) != len(seen_names)
            or set(seen_names) != EXPECTED_TABLE_SET
        ):
            return {"stage_status": "FAILED", "tables": []}, False, "RECONCILIATION_MISMATCH"

        # Strict rules_audit validation: allowlisted IDs, no duplicates, strict non-neg ints.
        rules_by_id: dict[str, int] = {}
        for item in raw_audit:
            if not isinstance(item, dict) or not isinstance(item.get("rule_id"), str):
                return {"stage_status": "MALFORMED", "tables": []}, False, "MALFORMED_STAGE_REPORT"
            rule_id = item["rule_id"]
            if rule_id not in ALLOWED_NORMALIZATION_RULE_IDS or rule_id in rules_by_id:
                return {"stage_status": "MALFORMED", "tables": []}, False, "MALFORMED_STAGE_REPORT"
            affected = item.get("affected_rows")
            if not _is_non_negative_int(affected):
                return {"stage_status": "MALFORMED", "tables": []}, False, "MALFORMED_STAGE_REPORT"
            rules_by_id[rule_id] = affected

        ing_acc_by_table = {
            f["table_name"]: f["rows_accepted"] for f in ingestion_summary.get("files", [])
        }
        tables_summary: list[dict[str, Any]] = []
        all_reconciled = True
        total_in = 0
        total_out = 0
        total_rej = 0

        for schema in TABLE_SCHEMAS:
            tname = schema.table_name
            t = by_name[tname]
            if (
                not _is_non_negative_int(t.get("rows_in"))
                or not _is_non_negative_int(t.get("rows_out"))
                or not _is_non_negative_int(t.get("rows_rejected"))
                or not isinstance(t.get("conservation_check_passed"), bool)
            ):
                return {"stage_status": "MALFORMED", "tables": []}, False, "MALFORMED_STAGE_REPORT"

            r_in = t["rows_in"]
            r_out = t["rows_out"]
            r_rej = t["rows_rejected"]

            raw_rejs = t.get("rejection_counts", {})
            raw_txs = t.get("transformation_counts", {})
            if raw_rejs is None:
                raw_rejs = {}
            if raw_txs is None:
                raw_txs = {}
            if not isinstance(raw_rejs, dict) or not isinstance(raw_txs, dict):
                return {"stage_status": "MALFORMED", "tables": []}, False, "MALFORMED_STAGE_REPORT"

            rej_counts: dict[str, int] = {}
            for k, v in raw_rejs.items():
                if not isinstance(k, str) or k not in ALLOWED_NORMALIZATION_REJECTION_CODES:
                    return {"stage_status": "MALFORMED", "tables": []}, False, "MALFORMED_STAGE_REPORT"
                if not _is_non_negative_int(v):
                    return {"stage_status": "MALFORMED", "tables": []}, False, "MALFORMED_STAGE_REPORT"
                rej_counts[k] = v

            tx_counts: dict[str, int] = {}
            for k, v in raw_txs.items():
                if not isinstance(k, str) or k not in ALLOWED_NORMALIZATION_TRANSFORMATION_CODES:
                    return {"stage_status": "MALFORMED", "tables": []}, False, "MALFORMED_STAGE_REPORT"
                if not _is_non_negative_int(v):
                    return {"stage_status": "MALFORMED", "tables": []}, False, "MALFORMED_STAGE_REPORT"
                tx_counts[k] = v

            reconciled = (
                (r_in == (r_out + r_rej))
                and (sum(rej_counts.values()) == r_rej)
                and t["conservation_check_passed"]
                and ingestion_ok
                and (tname in ing_acc_by_table)
                and (ing_acc_by_table[tname] == r_in)
            )
            if not reconciled:
                all_reconciled = False

            total_in += r_in
            total_out += r_out
            total_rej += r_rej
            tables_summary.append(
                {
                    "table_name": tname,
                    "rows_in": r_in,
                    "rows_out": r_out,
                    "rows_rejected": r_rej,
                    "conservation_check_passed": reconciled,
                    "rejection_counts": rej_counts,
                    "transformation_counts": tx_counts,
                }
            )

        metrics = {
            "date_normalization_rows_by_table": {
                "patients": _rule_count(rules_by_id, "PAT_DATE_STANDARDIZE"),
                "conditions": _rule_count(rules_by_id, "COND_DATE_STANDARDIZE"),
                "medications": _rule_count(rules_by_id, "MED_DATE_STANDARDIZE"),
                "observations": _rule_count(rules_by_id, "OBS_DATE_STANDARDIZE"),
            },
            "medication_exact_code_mapped_rows": _rule_count(rules_by_id, "MED_GENERIC_EXACT_CODE_MAP"),
            "medication_rule_cleaned_rows": _rule_count(rules_by_id, "MED_GENERIC_RULE_CLEANED"),
            "medication_ambiguous_brand_only_rows": _rule_count(rules_by_id, "MED_AMBIGUOUS_BRAND_ONLY"),
            "unit_synonym_normalized_rows": _rule_count(rules_by_id, "OBS_SYNONYM_UNIT_NORMALIZED"),
            "globulin_ambiguous_unit_flagged_rows": _rule_count(rules_by_id, "OBS_GLOBULIN_AMBIGUOUS_FLAGGED"),
            "egfr_distinct_definition_flagged_rows": _rule_count(rules_by_id, "OBS_EGFR_DISTINCT_DEF_FLAGGED"),
            "invalid_medication_stop_nulled_rows": _rule_count(rules_by_id, "MED_STOP_BEFORE_START_NULLED"),
            "invalid_condition_stop_nulled_rows": _rule_count(rules_by_id, "COND_INVALID_STOP_NULLED"),
            "invalid_patient_deathdate_nulled_rows": _rule_count(rules_by_id, "PAT_INVALID_DEATHDATE_NULLED"),
            "literal_null_unit_coerced_rows": _rule_count(rules_by_id, "OBS_LITERAL_NULL_UNIT_COERCED"),
            "semantic_duplicate_variants_preserved": {
                "medications": _rule_count(rules_by_id, "MED_SEMANTIC_DUP_PRESERVED"),
                "observations": _rule_count(rules_by_id, "OBS_SEMANTIC_DUP_PRESERVED"),
            },
            "exact_duplicates_removed": (
                sum(
                    f["rejection_counts_by_reason"].get("EXACT_DUPLICATE_ROW", 0)
                    for f in ingestion_summary.get("files", [])
                )
                if ingestion_summary.get("files")
                else None
            ),
            "unavailable_metrics": list(EXPECTED_UNAVAILABLE_METRICS),
        }

        totals_ok = (
            _is_non_negative_int(data.get("total_rows_in"))
            and _is_non_negative_int(data.get("total_rows_out"))
            and _is_non_negative_int(data.get("total_rows_rejected"))
            and total_in == data["total_rows_in"]
            and total_out == data["total_rows_out"]
            and total_rej == data["total_rows_rejected"]
            and data.get("all_conservation_checks_passed") is True
        )

        stage_ok = data.get("status") == "SUCCESS" and all_reconciled and totals_ok
        err: str | None = None
        if data.get("status") != "SUCCESS":
            err = "STAGE_FAILED"
        elif not (all_reconciled and totals_ok):
            err = "RECONCILIATION_MISMATCH"

        summary = {
            "stage_status": "SUCCESS" if stage_ok else "FAILED",
            "conservation_checks_passed": all_reconciled and totals_ok,
            "total_rows_in": total_in,
            "total_rows_out": total_out,
            "total_rows_rejected": total_rej,
            "tables": tables_summary,
            "metrics": metrics,
        }
        return summary, stage_ok, err
    except (KeyError, TypeError, ValueError):
        return {"stage_status": "MALFORMED", "tables": []}, False, "MALFORMED_STAGE_REPORT"


def _summarize_privacy(data: dict[str, Any] | None) -> tuple[dict[str, Any], bool, str | None]:
    if data is None:
        return {"stage_status": "UNAVAILABLE"}, False, "MISSING_STAGE_REPORT"

    try:
        removed_by_cat = data.get("identifiers_removed_by_category")
        if not isinstance(removed_by_cat, dict) or not removed_by_cat:
            return {"stage_status": "MALFORMED"}, False, "MALFORMED_STAGE_REPORT"
        for cat_key, cat_val in removed_by_cat.items():
            if not isinstance(cat_key, str) or cat_key not in ALLOWED_PRIVACY_ID_CATEGORIES:
                return {"stage_status": "MALFORMED"}, False, "MALFORMED_STAGE_REPORT"
            if not _is_string_list(cat_val):
                return {"stage_status": "MALFORMED"}, False, "MALFORMED_STAGE_REPORT"

        reconciliation = data.get("table_reconciliation")
        if not isinstance(reconciliation, list) or len(reconciliation) != len(TABLE_SCHEMAS):
            return {"stage_status": "MALFORMED"}, False, "MALFORMED_STAGE_REPORT"
        reconciliation_by_table: dict[str, dict[str, Any]] = {}
        for item in reconciliation:
            if not isinstance(item, dict) or set(item.keys()) != ALLOWED_PRIVACY_RECONCILIATION_KEYS:
                return {"stage_status": "MALFORMED"}, False, "MALFORMED_STAGE_REPORT"
            if (
                not isinstance(item["norm_table"], str)
                or item["norm_table"] not in EXPECTED_NORM_TABLE_SET
                or item["norm_table"] in reconciliation_by_table
                or not isinstance(item["clean_table"], str)
                or not _is_non_negative_int(item["norm_rows"])
                or not _is_non_negative_int(item["clean_rows"])
                or not isinstance(item["matched"], bool)
                or not _is_string_list(item["columns_removed"])
                or not _is_string_list(item["columns_retained"])
            ):
                return {"stage_status": "MALFORMED"}, False, "MALFORMED_STAGE_REPORT"
            reconciliation_by_table[item["norm_table"]] = item

        # Preserve only the four minimal safe fields in canonical table order.
        safe_table_reconciliation = [
            {
                "norm_table": f"norm_{schema.table_name}",
                "norm_rows": reconciliation_by_table[f"norm_{schema.table_name}"]["norm_rows"],
                "clean_rows": reconciliation_by_table[f"norm_{schema.table_name}"]["clean_rows"],
                "matched": reconciliation_by_table[f"norm_{schema.table_name}"]["matched"],
            }
            for schema in TABLE_SCHEMAS
        ]

        if data.get("pseudonym_algorithm") != EXPECTED_PSEUDONYM_ALGORITHM:
            return {"stage_status": "MALFORMED"}, False, "MALFORMED_STAGE_REPORT"

        min_policy = data.get("min_cohort_size_policy")
        if not _is_strict_int(min_policy) or min_policy < MIN_COHORT_SIZE:
            return {"stage_status": "MALFORMED"}, False, "MALFORMED_STAGE_REPORT"

        if not _is_non_negative_int(data.get("patients_pseudonymized")):
            return {"stage_status": "MALFORMED"}, False, "MALFORMED_STAGE_REPORT"
        if not _is_non_negative_int(data.get("duplicate_pseudonyms_found")):
            return {"stage_status": "MALFORMED"}, False, "MALFORMED_STAGE_REPORT"
        if not isinstance(data.get("is_anonymized"), bool):
            return {"stage_status": "MALFORMED"}, False, "MALFORMED_STAGE_REPORT"

        for flag in (
            "referential_integrity_passed",
            "schema_leakage_passed",
            "value_leakage_passed",
            "secret_leakage_passed",
            "reproducibility_check_passed",
        ):
            if not isinstance(data.get(flag), bool):
                return {"stage_status": "MALFORMED"}, False, "MALFORMED_STAGE_REPORT"

        status_raw = data.get("status")
        if not isinstance(status_raw, str):
            return {"stage_status": "MALFORMED"}, False, "MALFORMED_STAGE_REPORT"

        direct_removed_count = len(removed_by_cat.get("direct_patient_identifiers", []))
        total_columns_excluded = sum(len(item["columns_removed"]) for item in reconciliation)

        is_anonymized = data["is_anonymized"]
        classification = "anonymized" if is_anonymized else "pseudonymized"

        ref_ok = data["referential_integrity_passed"]
        schema_ok = data["schema_leakage_passed"]
        value_ok = data["value_leakage_passed"]
        secret_ok = data["secret_leakage_passed"]
        repro_ok = data["reproducibility_check_passed"]
        dup_cnt = data["duplicate_pseudonyms_found"]
        all_tables_matched = all(
            item["matched"] and item["norm_rows"] == item["clean_rows"]
            for item in reconciliation
        )

        stage_ok = (
            status_raw == "SUCCESS"
            and ref_ok
            and schema_ok
            and value_ok
            and secret_ok
            and repro_ok
            and all_tables_matched
            and dup_cnt == 0
            and not is_anonymized
        )
        err = None if stage_ok else "STAGE_FAILED"

        summary = {
            "stage_status": "SUCCESS" if stage_ok else "FAILED",
            "classification": classification,
            "is_anonymized": is_anonymized,
            "pseudonym_algorithm": EXPECTED_PSEUDONYM_ALGORITHM,
            "pseudonym_representation": EXPECTED_PSEUDONYM_REPRESENTATION,
            "patients_pseudonymized": data["patients_pseudonymized"],
            "duplicate_pseudonyms_found": dup_cnt,
            "direct_identifier_columns_excluded_count": direct_removed_count,
            "total_columns_excluded_across_tables_count": total_columns_excluded,
            "free_text_fields_excluded": list(EXPECTED_FREE_TEXT_FIELDS_EXCLUDED),
            "free_text_values_removed_row_count": None,
            "free_text_values_removed_note": EXPECTED_FREE_TEXT_NOTE,
            "referential_integrity_passed": ref_ok,
            "schema_leakage_passed": schema_ok,
            "value_leakage_passed": value_ok,
            "secret_leakage_passed": secret_ok,
            "reproducibility_check_passed": repro_ok,
            "min_cohort_size_policy": min_policy,
            "table_reconciliation": safe_table_reconciliation,
        }
        return summary, stage_ok, err
    except (KeyError, TypeError, ValueError):
        return {"stage_status": "MALFORMED"}, False, "MALFORMED_STAGE_REPORT"


def _summarize_research(
    data: dict[str, Any] | None,
    min_cohort_size: int,
) -> tuple[dict[str, Any], bool, str | None]:
    if data is None:
        return {"stage_status": "UNAVAILABLE"}, False, "MISSING_STAGE_REPORT"

    try:
        raw_agreed = data.get("verification_agreed")
        if not isinstance(raw_agreed, bool):
            return {"stage_status": "MALFORMED"}, False, "MALFORMED_STAGE_REPORT"

        raw_count = data.get("qualifying_patient_count")
        if not _is_non_negative_int(raw_count):
            return {"stage_status": "MALFORMED"}, False, "MALFORMED_STAGE_REPORT"

        status_raw = data.get("validation_status")
        if not isinstance(status_raw, str):
            return {"stage_status": "MALFORMED"}, False, "MALFORMED_STAGE_REPORT"

        if data.get("pipeline_version") != __version__:
            return {"stage_status": "MALFORMED"}, False, "MALFORMED_STAGE_REPORT"
        if data.get("observational_disclaimer") != EXPECTED_OBSERVATIONAL_DISCLAIMER:
            return {"stage_status": "MALFORMED"}, False, "MALFORMED_STAGE_REPORT"

        sql_status = "PASSED" if status_raw == "PASSED" else "FAILED"
        py_status = "PASSED" if raw_agreed and status_raw == "PASSED" else "FAILED"

        suppressed = raw_count < min_cohort_size
        stage_ok = status_raw == "PASSED" and raw_agreed
        err = None if stage_ok else "STAGE_FAILED"

        summary = {
            "stage_status": "SUCCESS" if stage_ok else "FAILED",
            "query_id": RESEARCH_QUERY_ID,
            "pipeline_version": __version__,
            "sql_validation_status": sql_status,
            "independent_python_verification_status": py_status,
            "methods_agreed": raw_agreed,
            "final_result_available": not suppressed,
            "suppressed": suppressed,
            "qualifying_patient_count": None if suppressed else raw_count,
            "min_cohort_size": min_cohort_size,
            "observational_disclaimer": EXPECTED_OBSERVATIONAL_DISCLAIMER,
        }
        return summary, stage_ok, err
    except (KeyError, TypeError, ValueError):
        return {"stage_status": "MALFORMED"}, False, "MALFORMED_STAGE_REPORT"


def _validate_run_metadata(meta: Any) -> tuple[str, str | None, int]:
    _require_exact_keys(meta, ALLOWED_RUN_METADATA_KEYS, "run_metadata")
    if not _is_valid_uuid(meta["run_id"]):
        raise ProvenanceValidationError("run_metadata.run_id must be a valid UUID string.")
    if meta["pipeline_version"] != __version__:
        raise ProvenanceValidationError("run_metadata.pipeline_version mismatch.")
    if not _is_valid_utc_iso(meta["generated_at_utc"]):
        raise ProvenanceValidationError("run_metadata.generated_at_utc must be a UTC ISO-8601 timestamp.")
    overall = meta["overall_status"]
    if overall not in VALID_OVERALL_STATUSES:
        raise ProvenanceValidationError("Invalid run_metadata.overall_status.")
    if not _is_sha256_hex(meta["config_fingerprint_sha256"]):
        raise ProvenanceValidationError("Invalid config_fingerprint_sha256 (expected 64-hex).")

    src_fp = meta["source_dataset_fingerprint_sha256"]
    if src_fp is not None and not _is_sha256_hex(src_fp):
        raise ProvenanceValidationError("Invalid source_dataset_fingerprint_sha256 (expected 64-hex).")

    cfg = meta["non_secret_config"]
    _require_exact_keys(cfg, ALLOWED_NON_SECRET_CONFIG_KEYS, "run_metadata.non_secret_config")
    for k, v in cfg.items():
        if not isinstance(v, (str, int, float)) or isinstance(v, bool):
            raise ProvenanceValidationError(f"non_secret_config.{k} must be a non-bool scalar.")

    if cfg["pipeline_version"] != __version__:
        raise ProvenanceValidationError("non_secret_config.pipeline_version mismatch.")
    if not _is_strict_int(cfg["min_cohort_size"]) or cfg["min_cohort_size"] < MIN_COHORT_SIZE:
        raise ProvenanceValidationError("Invalid non_secret_config.min_cohort_size.")
    if cfg["research_query_id"] != RESEARCH_QUERY_ID:
        raise ProvenanceValidationError("Invalid non_secret_config.research_query_id.")
    if cfg["type_2_diabetes_snomed"] != T2D_SNOMED_CODE:
        raise ProvenanceValidationError("Invalid non_secret_config.type_2_diabetes_snomed.")
    if cfg["metformin_rxnorm"] != METFORMIN_RXNORM_CODE:
        raise ProvenanceValidationError("Invalid non_secret_config.metformin_rxnorm.")
    if cfg["hba1c_loinc"] != HBA1C_LOINC_CODE:
        raise ProvenanceValidationError("Invalid non_secret_config.hba1c_loinc.")
    if cfg["hba1c_unit"] != HBA1C_UNIT:
        raise ProvenanceValidationError("Invalid non_secret_config.hba1c_unit.")
    if not isinstance(cfg["hba1c_strict_threshold"], float) or cfg["hba1c_strict_threshold"] != HBA1C_THRESHOLD:
        raise ProvenanceValidationError("Invalid non_secret_config.hba1c_strict_threshold.")
    if not _is_strict_int(cfg["min_adult_age"]) or cfg["min_adult_age"] != MIN_ADULT_AGE:
        raise ProvenanceValidationError("Invalid non_secret_config.min_adult_age.")
    if cfg["pseudonym_algorithm"] != EXPECTED_PSEUDONYM_ALGORITHM:
        raise ProvenanceValidationError("Invalid non_secret_config.pseudonym_algorithm.")
    if cfg["age_calculation_policy"] != EXPECTED_AGE_POLICY:
        raise ProvenanceValidationError("Invalid non_secret_config.age_calculation_policy.")

    expected_cfg_fp = compute_config_fingerprint(cfg)
    if meta["config_fingerprint_sha256"] != expected_cfg_fp:
        raise ProvenanceValidationError("config_fingerprint_sha256 does not match non_secret_config.")

    return overall, src_fp, cfg["min_cohort_size"]


def _validate_ingestion_section(
    ing: Any,
    *,
    overall_status: str,
    src_fp: str | None,
) -> tuple[str, dict[str, int] | None]:
    if not isinstance(ing, dict):
        raise ProvenanceValidationError("source_ingestion must be an object.")
    st = ing.get("stage_status")
    if st not in VALID_STAGE_STATUSES:
        raise ProvenanceValidationError("Invalid source_ingestion.stage_status.")

    if set(ing.keys()) == ALLOWED_INGESTION_MINIMAL_KEYS:
        if st == "SUCCESS" or ing["files"] != []:
            raise ProvenanceValidationError("Minimal source_ingestion section must be non-SUCCESS with empty files.")
        return st, None

    _require_exact_keys(ing, ALLOWED_INGESTION_SUMMARY_KEYS, "source_ingestion")
    if not isinstance(ing["conservation_checks_passed"], bool):
        raise ProvenanceValidationError("source_ingestion.conservation_checks_passed must be boolean.")
    for field in ("total_rows_read", "total_rows_accepted", "total_rows_rejected"):
        if not _is_non_negative_int(ing[field]):
            raise ProvenanceValidationError(f"source_ingestion.{field} must be a non-negative integer.")
    files = ing["files"]
    if not isinstance(files, list) or len(files) != len(TABLE_SCHEMAS):
        raise ProvenanceValidationError("source_ingestion.files must contain exactly 4 table entries.")

    seen_tables: set[str] = set()
    acc_by_table: dict[str, int] = {}
    file_hashes: dict[str, str] = {}
    sum_read = 0
    sum_acc = 0
    sum_rej = 0
    all_files_conserved = True
    all_schemas_valid = True

    for entry in files:
        _require_exact_keys(entry, ALLOWED_INGESTION_FILE_KEYS, "source_ingestion.files[]")
        tname = entry["table_name"]
        if not isinstance(tname, str) or tname not in EXPECTED_TABLE_SET or tname in seen_tables:
            raise ProvenanceValidationError("Invalid or duplicate table_name in source_ingestion.files.")
        seen_tables.add(tname)
        if entry["filename"] != EXPECTED_FILENAME_BY_TABLE[tname]:
            raise ProvenanceValidationError("Filename mismatch in source_ingestion.files.")
        f_sha = entry["sha256_fingerprint"]
        if f_sha is not None and not _is_sha256_hex(f_sha):
            raise ProvenanceValidationError("Invalid file sha256_fingerprint (expected 64-hex).")
        if f_sha is not None:
            file_hashes[entry["filename"]] = f_sha
        if not isinstance(entry["schema_valid"], bool) or not isinstance(entry["conservation_check_passed"], bool):
            raise ProvenanceValidationError("Boolean flags invalid in source_ingestion.files.")
        for field in ("rows_read", "rows_accepted", "rows_rejected"):
            if not _is_non_negative_int(entry[field]):
                raise ProvenanceValidationError(f"source_ingestion.files.{field} must be non-negative int.")
        _validate_safe_count_map(
            entry["rejection_counts_by_reason"],
            ALLOWED_INGESTION_REJECTION_CODES,
            "rejection_counts_by_reason",
        )
        _validate_safe_count_map(
            entry["anomaly_counts_by_type"],
            ALLOWED_INGESTION_ANOMALY_CODES,
            "anomaly_counts_by_type",
        )

        r_read = entry["rows_read"]
        r_acc = entry["rows_accepted"]
        r_rej = entry["rows_rejected"]
        arith_ok = (r_read == r_acc + r_rej) and (sum(entry["rejection_counts_by_reason"].values()) == r_rej)
        if entry["conservation_check_passed"] is True and not arith_ok:
            raise ProvenanceValidationError("Ingestion conservation flag contradicts row arithmetic.")
        if not entry["conservation_check_passed"] or not arith_ok:
            all_files_conserved = False
        if not entry["schema_valid"]:
            all_schemas_valid = False

        acc_by_table[tname] = r_acc
        sum_read += r_read
        sum_acc += r_acc
        sum_rej += r_rej

    totals_match = (
        ing["total_rows_read"] == sum_read
        and ing["total_rows_accepted"] == sum_acc
        and ing["total_rows_rejected"] == sum_rej
        and sum_read == sum_acc + sum_rej
    )
    if not totals_match:
        raise ProvenanceValidationError("Ingestion aggregate totals do not equal the sum of files.")
    if ing["conservation_checks_passed"] is True and not (all_files_conserved and totals_match):
        raise ProvenanceValidationError("Ingestion conservation_checks_passed contradicts file checks.")

    if st == "SUCCESS":
        if not ing["conservation_checks_passed"] or not all_files_conserved or not all_schemas_valid:
            raise ProvenanceValidationError("SUCCESS ingestion stage requires valid schemas and conservation.")

    if overall_status == "SUCCESS":
        if len(file_hashes) != len(TABLE_SCHEMAS):
            raise ProvenanceValidationError("SUCCESS ledger requires SHA-256 fingerprint for every source file.")
        if compute_dataset_fingerprint(file_hashes) != src_fp:
            raise ProvenanceValidationError("source_dataset_fingerprint_sha256 does not match per-file hashes.")

    return st, acc_by_table


def _validate_normalization_section(
    norm: Any,
    *,
    ing_status: str,
    ing_acc_by_table: dict[str, int] | None,
) -> tuple[str, dict[str, int] | None]:
    if not isinstance(norm, dict):
        raise ProvenanceValidationError("normalization must be an object.")
    st = norm.get("stage_status")
    if st not in VALID_STAGE_STATUSES:
        raise ProvenanceValidationError("Invalid normalization.stage_status.")

    if set(norm.keys()) == ALLOWED_NORMALIZATION_MINIMAL_KEYS:
        if st == "SUCCESS" or norm["tables"] != []:
            raise ProvenanceValidationError("Minimal normalization section must be non-SUCCESS with empty tables.")
        return st, None

    _require_exact_keys(norm, ALLOWED_NORMALIZATION_SUMMARY_KEYS, "normalization")
    if not isinstance(norm["conservation_checks_passed"], bool):
        raise ProvenanceValidationError("normalization.conservation_checks_passed must be boolean.")
    for field in ("total_rows_in", "total_rows_out", "total_rows_rejected"):
        if not _is_non_negative_int(norm[field]):
            raise ProvenanceValidationError(f"normalization.{field} must be a non-negative integer.")
    tables = norm["tables"]
    if not isinstance(tables, list) or len(tables) != len(TABLE_SCHEMAS):
        raise ProvenanceValidationError("normalization.tables must contain exactly 4 table entries.")

    seen_tables: set[str] = set()
    norm_out_by_table: dict[str, int] = {}
    sum_in = 0
    sum_out = 0
    sum_rej = 0
    all_tables_conserved = True

    for entry in tables:
        _require_exact_keys(entry, ALLOWED_NORMALIZATION_TABLE_KEYS, "normalization.tables[]")
        tname = entry["table_name"]
        if not isinstance(tname, str) or tname not in EXPECTED_TABLE_SET or tname in seen_tables:
            raise ProvenanceValidationError("Invalid or duplicate table_name in normalization.tables.")
        seen_tables.add(tname)
        for field in ("rows_in", "rows_out", "rows_rejected"):
            if not _is_non_negative_int(entry[field]):
                raise ProvenanceValidationError(f"normalization.tables.{field} must be non-negative int.")
        if not isinstance(entry["conservation_check_passed"], bool):
            raise ProvenanceValidationError("normalization.tables.conservation_check_passed must be boolean.")
        _validate_safe_count_map(
            entry["rejection_counts"],
            ALLOWED_NORMALIZATION_REJECTION_CODES,
            "rejection_counts",
        )
        _validate_safe_count_map(
            entry["transformation_counts"],
            ALLOWED_NORMALIZATION_TRANSFORMATION_CODES,
            "transformation_counts",
        )

        r_in = entry["rows_in"]
        r_out = entry["rows_out"]
        r_rej = entry["rows_rejected"]
        arith_ok = (r_in == r_out + r_rej) and (sum(entry["rejection_counts"].values()) == r_rej)
        cross_ok = (ing_acc_by_table is not None) and (ing_acc_by_table.get(tname) == r_in)
        if entry["conservation_check_passed"] is True and not (arith_ok and cross_ok and ing_status == "SUCCESS"):
            raise ProvenanceValidationError("Normalization conservation flag contradicts arithmetic or ingestion.")
        if not entry["conservation_check_passed"] or not arith_ok or not cross_ok:
            all_tables_conserved = False

        norm_out_by_table[f"norm_{tname}"] = r_out
        sum_in += r_in
        sum_out += r_out
        sum_rej += r_rej

    totals_match = (
        norm["total_rows_in"] == sum_in
        and norm["total_rows_out"] == sum_out
        and norm["total_rows_rejected"] == sum_rej
        and sum_in == sum_out + sum_rej
    )
    if not totals_match:
        raise ProvenanceValidationError("Normalization aggregate totals do not equal the sum of tables.")
    if norm["conservation_checks_passed"] is True and not (all_tables_conserved and totals_match):
        raise ProvenanceValidationError("Normalization conservation_checks_passed contradicts table checks.")
    if st == "SUCCESS":
        if ing_status != "SUCCESS" or not norm["conservation_checks_passed"] or not all_tables_conserved:
            raise ProvenanceValidationError("SUCCESS normalization stage requires passing ingestion and conservation.")

    metrics = norm["metrics"]
    _require_exact_keys(metrics, ALLOWED_NORMALIZATION_METRICS_KEYS, "normalization.metrics")
    date_rows = metrics["date_normalization_rows_by_table"]
    _require_exact_keys(date_rows, EXPECTED_TABLE_SET, "normalization.metrics.date_normalization_rows_by_table")
    for k, v in date_rows.items():
        if not _is_non_negative_int_or_none(v):
            raise ProvenanceValidationError(f"date_normalization_rows_by_table.{k} must be non-negative int or null.")
    sem_dups = metrics["semantic_duplicate_variants_preserved"]
    _require_exact_keys(sem_dups, ALLOWED_SEMANTIC_DUP_KEYS, "normalization.metrics.semantic_duplicate_variants_preserved")
    for k, v in sem_dups.items():
        if not _is_non_negative_int_or_none(v):
            raise ProvenanceValidationError(f"semantic_duplicate_variants_preserved.{k} must be non-negative int or null.")
    for field in (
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
        "exact_duplicates_removed",
    ):
        if not _is_non_negative_int_or_none(metrics[field]):
            raise ProvenanceValidationError(f"normalization.metrics.{field} must be non-negative int or null.")
    if metrics["unavailable_metrics"] != list(EXPECTED_UNAVAILABLE_METRICS):
        raise ProvenanceValidationError("Unexpected normalization.metrics.unavailable_metrics value.")
    return st, norm_out_by_table


def _validate_privacy_section(
    priv: Any,
    *,
    expected_min_cohort_size: int,
    ing_status: str,
    ing_acc_by_table: dict[str, int] | None,
    norm_status: str,
    norm_out_by_table: dict[str, int] | None,
) -> str:
    if not isinstance(priv, dict):
        raise ProvenanceValidationError("privacy must be an object.")
    st = priv.get("stage_status")
    if st not in VALID_STAGE_STATUSES:
        raise ProvenanceValidationError("Invalid privacy.stage_status.")

    if set(priv.keys()) == ALLOWED_PRIVACY_MINIMAL_KEYS:
        if st not in ("UNAVAILABLE", "MALFORMED"):
            raise ProvenanceValidationError("Minimal privacy section must have UNAVAILABLE or MALFORMED status.")
        return st

    _require_exact_keys(priv, ALLOWED_PRIVACY_FULL_KEYS, "privacy")
    if priv["is_anonymized"] is not False or priv["classification"] != "pseudonymized":
        raise ProvenanceValidationError("Pseudonymized data must not be marked as anonymized.")
    if priv["pseudonym_algorithm"] != EXPECTED_PSEUDONYM_ALGORITHM:
        raise ProvenanceValidationError("Unexpected privacy.pseudonym_algorithm.")
    if priv["pseudonym_representation"] != EXPECTED_PSEUDONYM_REPRESENTATION:
        raise ProvenanceValidationError("Unexpected privacy.pseudonym_representation.")
    if priv["free_text_fields_excluded"] != list(EXPECTED_FREE_TEXT_FIELDS_EXCLUDED):
        raise ProvenanceValidationError("Unexpected privacy.free_text_fields_excluded.")
    if priv["free_text_values_removed_row_count"] is not None:
        raise ProvenanceValidationError("free_text_values_removed_row_count must be null.")
    if priv["free_text_values_removed_note"] != EXPECTED_FREE_TEXT_NOTE:
        raise ProvenanceValidationError("Unexpected privacy.free_text_values_removed_note.")
    for field in (
        "patients_pseudonymized",
        "duplicate_pseudonyms_found",
        "direct_identifier_columns_excluded_count",
        "total_columns_excluded_across_tables_count",
    ):
        if not _is_non_negative_int(priv[field]):
            raise ProvenanceValidationError(f"privacy.{field} must be a non-negative integer.")
    if (
        not _is_strict_int(priv["min_cohort_size_policy"])
        or priv["min_cohort_size_policy"] < MIN_COHORT_SIZE
        or priv["min_cohort_size_policy"] != expected_min_cohort_size
    ):
        raise ProvenanceValidationError("privacy.min_cohort_size_policy must match non_secret_config.min_cohort_size.")
    for flag in (
        "referential_integrity_passed",
        "schema_leakage_passed",
        "value_leakage_passed",
        "secret_leakage_passed",
        "reproducibility_check_passed",
    ):
        if not isinstance(priv[flag], bool):
            raise ProvenanceValidationError(f"privacy.{flag} must be boolean.")

    rec = priv["table_reconciliation"]
    if not isinstance(rec, list) or len(rec) != len(TABLE_SCHEMAS):
        raise ProvenanceValidationError("privacy.table_reconciliation must contain exactly 4 records.")
    rec_by_table: dict[str, dict[str, Any]] = {}
    for entry in rec:
        _require_exact_keys(entry, ALLOWED_LEDGER_PRIVACY_RECONCILIATION_KEYS, "privacy.table_reconciliation[]")
        nt = entry["norm_table"]
        if not isinstance(nt, str) or nt not in EXPECTED_NORM_TABLE_SET or nt in rec_by_table:
            raise ProvenanceValidationError(
                "Invalid or duplicate norm_table in privacy.table_reconciliation."
            )
        if not _is_non_negative_int(entry["norm_rows"]) or not _is_non_negative_int(entry["clean_rows"]):
            raise ProvenanceValidationError(
                "privacy.table_reconciliation row counts must be non-negative integers."
            )
        if not isinstance(entry["matched"], bool):
            raise ProvenanceValidationError("privacy.table_reconciliation.matched must be boolean.")
        if entry["matched"] is True and entry["norm_rows"] != entry["clean_rows"]:
            raise ProvenanceValidationError(
                f"privacy.table_reconciliation.{nt} matched=True contradicts row counts."
            )
        rec_by_table[nt] = entry

    if st == "SUCCESS":
        if priv["duplicate_pseudonyms_found"] != 0:
            raise ProvenanceValidationError("SUCCESS privacy stage requires duplicate_pseudonyms_found == 0.")
        for flag in (
            "referential_integrity_passed",
            "schema_leakage_passed",
            "value_leakage_passed",
            "secret_leakage_passed",
            "reproducibility_check_passed",
        ):
            if priv[flag] is not True:
                raise ProvenanceValidationError(f"SUCCESS privacy stage requires {flag} == True.")
        for nt, entry in rec_by_table.items():
            if entry["matched"] is not True or entry["norm_rows"] != entry["clean_rows"]:
                raise ProvenanceValidationError(
                    f"SUCCESS privacy stage requires {nt} matched=True and norm_rows == clean_rows."
                )
            if (
                norm_status == "SUCCESS"
                and norm_out_by_table is not None
                and entry["norm_rows"] != norm_out_by_table.get(nt)
            ):
                raise ProvenanceValidationError(
                    f"SUCCESS privacy stage {nt}.norm_rows must match normalization rows_out."
                )
        pat_rec = rec_by_table["norm_patients"]
        if pat_rec["clean_rows"] != priv["patients_pseudonymized"]:
            raise ProvenanceValidationError(
                "SUCCESS privacy stage norm_patients.clean_rows must match patients_pseudonymized."
            )
        if (
            ing_status == "SUCCESS"
            and ing_acc_by_table is not None
            and priv["patients_pseudonymized"] != ing_acc_by_table["patients"]
        ):
            raise ProvenanceValidationError(
                "SUCCESS privacy stage patients_pseudonymized must match ingested patients accepted count."
            )
    return st


def _validate_research_section(
    rv: Any,
    *,
    expected_min_cohort_size: int,
) -> str:
    if not isinstance(rv, dict):
        raise ProvenanceValidationError("research_verification must be an object.")
    st = rv.get("stage_status")
    if st not in VALID_STAGE_STATUSES:
        raise ProvenanceValidationError("Invalid research_verification.stage_status.")

    if set(rv.keys()) == ALLOWED_RESEARCH_MINIMAL_KEYS:
        if st not in ("UNAVAILABLE", "MALFORMED"):
            raise ProvenanceValidationError("Minimal research_verification section must be UNAVAILABLE or MALFORMED.")
        return st

    _require_exact_keys(rv, ALLOWED_RESEARCH_KEYS, "research_verification")
    if rv["query_id"] != RESEARCH_QUERY_ID:
        raise ProvenanceValidationError("Unexpected research_verification.query_id.")
    if rv["pipeline_version"] != __version__:
        raise ProvenanceValidationError("Unexpected research_verification.pipeline_version.")
    if rv["sql_validation_status"] not in VALID_VALIDATION_STATUSES:
        raise ProvenanceValidationError("Invalid sql_validation_status.")
    if rv["independent_python_verification_status"] not in VALID_VALIDATION_STATUSES:
        raise ProvenanceValidationError("Invalid independent_python_verification_status.")
    if rv["observational_disclaimer"] != EXPECTED_OBSERVATIONAL_DISCLAIMER:
        raise ProvenanceValidationError("Unexpected observational_disclaimer.")
    for flag in ("methods_agreed", "suppressed", "final_result_available"):
        if not isinstance(rv[flag], bool):
            raise ProvenanceValidationError(f"research_verification.{flag} must be boolean.")
    min_cs = rv["min_cohort_size"]
    if not _is_strict_int(min_cs) or min_cs < MIN_COHORT_SIZE or min_cs != expected_min_cohort_size:
        raise ProvenanceValidationError(
            "research_verification.min_cohort_size must match non_secret_config.min_cohort_size."
        )
    q_cnt = rv["qualifying_patient_count"]
    if rv["suppressed"]:
        if q_cnt is not None or rv["final_result_available"] is not False:
            raise ProvenanceValidationError("Suppressed research result must omit count.")
    else:
        if not _is_non_negative_int(q_cnt) or q_cnt < min_cs or rv["final_result_available"] is not True:
            raise ProvenanceValidationError("Disclosed research count violates suppression or type rules.")

    if st == "SUCCESS":
        if rv["sql_validation_status"] != "PASSED":
            raise ProvenanceValidationError("SUCCESS research stage requires sql_validation_status == 'PASSED'.")
        if rv["independent_python_verification_status"] != "PASSED":
            raise ProvenanceValidationError(
                "SUCCESS research stage requires independent_python_verification_status == 'PASSED'."
            )
        if rv["methods_agreed"] is not True:
            raise ProvenanceValidationError("SUCCESS research stage requires methods_agreed == True.")
    return st


def validate_ledger(ledger: dict[str, Any]) -> None:
    """Strictly validate full allowlist schema, types, digests, reconciliation, and invariants."""
    _require_exact_keys(ledger, frozenset(REQUIRED_LEDGER_SECTIONS), "ledger")

    meta_overall, src_fp, expected_min_cohort_size = _validate_run_metadata(ledger["run_metadata"])
    ing_status, ing_acc_by_table = _validate_ingestion_section(
        ledger["source_ingestion"],
        overall_status=meta_overall,
        src_fp=src_fp,
    )
    norm_status, norm_out_by_table = _validate_normalization_section(
        ledger["normalization"],
        ing_status=ing_status,
        ing_acc_by_table=ing_acc_by_table,
    )
    priv_status = _validate_privacy_section(
        ledger["privacy"],
        expected_min_cohort_size=expected_min_cohort_size,
        ing_status=ing_status,
        ing_acc_by_table=ing_acc_by_table,
        norm_status=norm_status,
        norm_out_by_table=norm_out_by_table,
    )
    res_status = _validate_research_section(
        ledger["research_verification"],
        expected_min_cohort_size=expected_min_cohort_size,
    )
    stage_statuses = {
        "ingestion": ing_status,
        "normalization": norm_status,
        "privacy": priv_status,
        "research": res_status,
    }

    integrity = ledger["pipeline_integrity"]
    _require_exact_keys(integrity, ALLOWED_PIPELINE_INTEGRITY_KEYS, "pipeline_integrity")
    if integrity["ledger_schema_version"] != LEDGER_SCHEMA_VERSION:
        raise ProvenanceValidationError("Unexpected ledger_schema_version.")
    if integrity["integrity_note"] != EXPECTED_INTEGRITY_NOTE:
        raise ProvenanceValidationError("Unexpected pipeline_integrity.integrity_note.")

    overall = integrity["overall_status"]
    if overall not in VALID_OVERALL_STATUSES or overall != meta_overall:
        raise ProvenanceValidationError("Inconsistent overall_status across ledger sections.")
    if integrity["input_dataset_fingerprint_sha256"] != src_fp:
        raise ProvenanceValidationError("Inconsistent input_dataset_fingerprint_sha256.")

    out_fps = integrity["output_artifact_fingerprints_sha256"]
    if not isinstance(out_fps, dict):
        raise ProvenanceValidationError("output_artifact_fingerprints_sha256 must be an object.")
    for name, digest in out_fps.items():
        if not isinstance(name, str) or name not in ALLOWED_OUTPUT_ARTIFACT_LABELS:
            raise ProvenanceValidationError(f"Unexpected output artifact label '{name}'.")
        if not _is_sha256_hex(digest):
            raise ProvenanceValidationError("Invalid output artifact SHA-256 digest (expected 64-hex).")

    completed = integrity["completed_stages"]
    if not isinstance(completed, list) or not all(isinstance(s, str) for s in completed):
        raise ProvenanceValidationError("completed_stages must be a list of strings.")
    expected_completed = [s for s in CORE_STAGE_NAMES if stage_statuses[s] == "SUCCESS"]
    if len(set(completed)) != len(completed) or completed != expected_completed:
        raise ProvenanceValidationError(
            "completed_stages must be a unique, canonically ordered list matching SUCCESS stages."
        )

    failed_stage = integrity["failed_stage"]
    err_cat = integrity["safe_error_category"]
    if err_cat is not None and err_cat not in ALLOWED_SAFE_ERROR_CATEGORIES:
        raise ProvenanceValidationError("Invalid safe_error_category.")

    if overall == "SUCCESS":
        if completed != list(CORE_STAGE_NAMES):
            raise ProvenanceValidationError("overall_status cannot be SUCCESS when a core stage did not succeed.")
        if not _is_sha256_hex(src_fp) or CLEAN_DB_ARTIFACT_LABEL not in out_fps:
            raise ProvenanceValidationError("SUCCESS ledger requires both source dataset and clean DB fingerprints.")
        if failed_stage is not None or err_cat is not None:
            raise ProvenanceValidationError("SUCCESS ledger cannot specify failed_stage or safe_error_category.")
    elif overall == "PARTIAL":
        if completed != list(CORE_STAGE_NAMES):
            raise ProvenanceValidationError("PARTIAL ledger requires all core stages to have succeeded.")
        if _is_sha256_hex(src_fp) and CLEAN_DB_ARTIFACT_LABEL in out_fps:
            raise ProvenanceValidationError("PARTIAL ledger must be missing at least one required fingerprint.")
        if failed_stage is not None or err_cat != "MISSING_REQUIRED_FINGERPRINT":
            raise ProvenanceValidationError(
                "PARTIAL ledger must have failed_stage=null and safe_error_category='MISSING_REQUIRED_FINGERPRINT'."
            )
    else:
        if failed_stage not in VALID_FAILED_STAGES or err_cat is None or err_cat == "MISSING_REQUIRED_FINGERPRINT":
            raise ProvenanceValidationError("FAILED ledger must specify valid failed_stage and failure error category.")
        failed_idx = CANONICAL_CHECK_ORDER.index(failed_stage)
        for earlier in CANONICAL_CHECK_ORDER[:failed_idx]:
            if earlier in CORE_STAGE_NAMES and stage_statuses[earlier] != "SUCCESS":
                raise ProvenanceValidationError(
                    f"failed_stage '{failed_stage}' is inconsistent with earlier failed stage '{earlier}'."
                )
        if failed_stage in CORE_STAGE_NAMES and stage_statuses[failed_stage] == "SUCCESS":
            raise ProvenanceValidationError(
                f"failed_stage '{failed_stage}' cannot report stage_status='SUCCESS'."
            )
        if failed_stage == "source_dataset" and src_fp is not None:
            raise ProvenanceValidationError("source_dataset failure cannot include a dataset fingerprint.")
        if failed_stage == "output_artifact" and out_fps:
            raise ProvenanceValidationError("output_artifact failure cannot include output artifact fingerprints.")


def build_provenance_ledger(
    *,
    outputs_dir: Path = DEFAULT_OUTPUT_DIR,
    input_dir: Path | None = None,
    clean_db_path: Path | None = None,
    min_cohort_size: int = MIN_COHORT_SIZE,
    ledger_path: Path | None = None,
) -> dict[str, Any]:
    """Consolidate stage reports and SHA-256 fingerprints into a validated JSON provenance ledger."""
    outputs_dir = Path(outputs_dir)
    non_secret_config = build_non_secret_config(min_cohort_size=min_cohort_size)
    config_fp = compute_config_fingerprint(non_secret_config)

    # 1. Source dataset integrity & fingerprint.
    file_hashes: dict[str, str] = {}
    dataset_fp: str | None = None
    source_failed = False
    source_err: str | None = None
    if input_dir is not None:
        in_dir = Path(input_dir)
        if not in_dir.exists() or not in_dir.is_dir():
            source_failed = True
            source_err = "INVALID_SOURCE_DIR"
        else:
            for schema in TABLE_SCHEMAS:
                csv_path = in_dir / schema.filename
                if not csv_path.exists() or not csv_path.is_file():
                    source_failed = True
                    source_err = "MISSING_SOURCE_FILE"
                    break
                try:
                    file_hashes[schema.filename] = compute_file_sha256(csv_path)
                except OSError:
                    source_failed = True
                    source_err = "UNREADABLE_SOURCE_FILE"
                    break
            if not source_failed:
                dataset_fp = compute_dataset_fingerprint(file_hashes)

    # 2. Output artifact integrity & fingerprint using a fixed safe logical label.
    output_fingerprints: dict[str, str] = {}
    output_failed = False
    output_err: str | None = None
    if clean_db_path is not None:
        cdb = Path(clean_db_path)
        if not cdb.exists() or not cdb.is_file():
            output_failed = True
            output_err = "MISSING_OUTPUT_ARTIFACT"
        else:
            try:
                output_fingerprints[CLEAN_DB_ARTIFACT_LABEL] = compute_file_sha256(cdb)
            except OSError:
                output_failed = True
                output_err = "UNREADABLE_OUTPUT_ARTIFACT"

    # 3. Load and strictly validate stage JSON reports.
    ing_raw, ing_load_err = _load_json_report(outputs_dir / "ingestion_report.json")
    norm_raw, norm_load_err = _load_json_report(outputs_dir / "normalization_report.json")
    priv_raw, priv_load_err = _load_json_report(outputs_dir / "privacy_report.json")
    res_raw, res_load_err = _load_json_report(outputs_dir / "research_report.json")

    ing_summary, ing_ok, ing_err = _summarize_ingestion(ing_raw, file_hashes)
    norm_summary, norm_ok, norm_err = _summarize_normalization(norm_raw, ing_summary, ing_ok)
    priv_summary, priv_ok, priv_err = _summarize_privacy(priv_raw)
    res_summary, res_ok, res_err = _summarize_research(res_raw, min_cohort_size)

    # Cross-check privacy & research cohort policy and patient counts against config/ingestion.
    if priv_ok and priv_summary["min_cohort_size_policy"] != min_cohort_size:
        priv_summary["stage_status"] = "FAILED"
        priv_ok = False
        priv_err = "RECONCILIATION_MISMATCH"
    if priv_ok and ing_ok:
        ing_patients_acc = next(
            (f["rows_accepted"] for f in ing_summary["files"] if f["table_name"] == "patients"),
            None,
        )
        if priv_summary["patients_pseudonymized"] != ing_patients_acc:
            priv_summary["stage_status"] = "FAILED"
            priv_ok = False
            priv_err = "RECONCILIATION_MISMATCH"
    if priv_ok and norm_ok:
        norm_out_map = {f"norm_{t['table_name']}": t["rows_out"] for t in norm_summary["tables"]}
        if any(
            entry["norm_rows"] != norm_out_map.get(entry["norm_table"])
            for entry in priv_summary["table_reconciliation"]
        ):
            priv_summary["stage_status"] = "FAILED"
            priv_ok = False
            priv_err = "RECONCILIATION_MISMATCH"

    checks: list[tuple[str, bool, str | None]] = [
        ("source_dataset", not source_failed, source_err),
        ("ingestion", ing_ok, ing_load_err or ing_err),
        ("normalization", norm_ok, norm_load_err or norm_err),
        ("privacy", priv_ok, priv_load_err or priv_err),
        ("research", res_ok, res_load_err or res_err),
        ("output_artifact", not output_failed, output_err),
    ]
    completed_stages = [name for name, ok, _ in checks if ok and name in CORE_STAGE_NAMES]
    failed_entry = next(((name, err) for name, ok, err in checks if not ok), None)

    if failed_entry is not None:
        overall_status = "FAILED"
        failed_stage = failed_entry[0]
        safe_error_category = failed_entry[1]
    elif dataset_fp is not None and CLEAN_DB_ARTIFACT_LABEL in output_fingerprints:
        overall_status = "SUCCESS"
        failed_stage = None
        safe_error_category = None
    else:
        overall_status = "PARTIAL"
        failed_stage = None
        safe_error_category = "MISSING_REQUIRED_FINGERPRINT"

    ledger: dict[str, Any] = {
        "run_metadata": {
            "run_id": str(uuid.uuid4()),
            "pipeline_version": __version__,
            "generated_at_utc": datetime.now(timezone.utc).isoformat(),
            "overall_status": overall_status,
            "config_fingerprint_sha256": config_fp,
            "source_dataset_fingerprint_sha256": dataset_fp,
            "non_secret_config": non_secret_config,
        },
        "source_ingestion": ing_summary,
        "normalization": norm_summary,
        "privacy": priv_summary,
        "research_verification": res_summary,
        "pipeline_integrity": {
            "ledger_schema_version": LEDGER_SCHEMA_VERSION,
            "overall_status": overall_status,
            "completed_stages": completed_stages,
            "failed_stage": failed_stage,
            "safe_error_category": safe_error_category,
            "input_dataset_fingerprint_sha256": dataset_fp,
            "output_artifact_fingerprints_sha256": output_fingerprints,
            "integrity_note": EXPECTED_INTEGRITY_NOTE,
        },
    }

    validate_ledger(ledger)

    if ledger_path is not None:
        lp = Path(ledger_path)
        lp.parent.mkdir(parents=True, exist_ok=True)
        lp.write_text(json.dumps(ledger, indent=2), encoding="utf-8")

    return ledger
