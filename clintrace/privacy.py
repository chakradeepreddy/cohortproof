"""Phase 3 Privacy Engine: HMAC-SHA256 pseudonymization, data minimization, and leak checks.

IMPORTANT PRIVACY SEMANTICS:
- Pseudonymization is NOT equivalent to complete anonymization.
- Stable HMAC-SHA256 pseudonyms remain linkable across all four clinical tables
  and across repeated pipeline runs using the same secret key.
- Therefore, downstream API/dashboard access MUST remain aggregate-only with
  minimum cohort suppression (`MIN_COHORT_SIZE = 10`).
- Rotating the local secret key changes all `patient_pseudo_id` values and requires
  a controlled full reprocessing of downstream artifacts.

Responsibilities (Phase 3 ONLY):
- Open the restricted staging DuckDB (`outputs/clintrace_staging.duckdb`) READ-ONLY.
- Generate or load a 256-bit local secret key (`secrets/pseudonym.key`, mode `0600`)
  or read `CLINTRACE_PSEUDO_KEY` env-var override for isolated automated tests.
- Never store the secret key or a reversible original-ID mapping table in DuckDB,
  reports, logs, or exceptions.
- Derive `age_at_first_metformin` inside restricted processing from `birth_date` and
  the earliest valid metformin (`code = '860975'`) `start_date`, then drop `birth_date`
  and `death_date`.
- Materialize minimized `clean_patients`, `clean_conditions`, `clean_medications`,
  and `clean_observations` into a separate DuckDB (`outputs/clintrace_clean.duckdb`)
  using an atomic temp-file swap.
- Run automated schema, value, and secret leakage scans and write a PII-free
  `outputs/privacy_report.json`.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import time
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

import duckdb

from clintrace import __version__
from clintrace.config import MIN_COHORT_SIZE, PROJECT_ROOT

PSEUDO_KEY_ENV_VAR = "CLINTRACE_PSEUDO_KEY"
DEFAULT_KEY_PATH = PROJECT_ROOT / "secrets" / "pseudonym.key"
DEFAULT_CLEAN_DB_PATH = PROJECT_ROOT / "outputs" / "clintrace_clean.duckdb"
DEFAULT_PRIVACY_REPORT_PATH = PROJECT_ROOT / "outputs" / "privacy_report.json"

PSEUDO_ID_PREFIX = "PT_"
PSEUDO_ID_HEX_LEN = 32  # 128-bit truncated HMAC-SHA256 output
METFORMIN_RXNORM_CODE = "860975"

# Exact approved minimized schemas for researcher-facing clean tables.
CLEAN_SCHEMAS: dict[str, tuple[str, ...]] = {
    "clean_patients": (
        "patient_pseudo_id",
        "age_at_first_metformin",
    ),
    "clean_conditions": (
        "patient_pseudo_id",
        "start_date",
        "stop_date",
        "stop_date_invalidated",
        "diagnosis_code",
        "diagnosis_description",
    ),
    "clean_medications": (
        "patient_pseudo_id",
        "start_date",
        "stop_date",
        "stop_date_invalidated",
        "duration_days",
        "medication_code",
        "generic_name",
        "mapping_method",
        "is_semantic_dup_variant",
    ),
    "clean_observations": (
        "patient_pseudo_id",
        "obs_date",
        "observation_code",
        "description",
        "obs_type",
        "numeric_value",
        "normalized_unit",
        "unit_quality_flag",
        "include_in_combined_unit_agg",
        "is_semantic_dup_variant",
    ),
}

# Column-name patterns that MUST NOT appear in any clean table.
FORBIDDEN_COLUMN_NAMES: frozenset[str] = frozenset(
    {
        "id",
        "patient_id",
        "encounter",
        "encounter_id",
        "payer",
        "payer_id",
        "ssn",
        "drivers",
        "passport",
        "prefix",
        "first",
        "first_name",
        "last",
        "last_name",
        "suffix",
        "maiden",
        "maiden_name",
        "birth",
        "birthdate",
        "birth_date",
        "death",
        "deathdate",
        "death_date",
        "is_deceased",
        "death_date_invalidated",
        "address",
        "city",
        "zip",
        "lat",
        "lon",
        "birthplace",
        "county",
        "state",
        "race",
        "ethnicity",
        "gender",
        "marital",
        "healthcare_expenses",
        "healthcare_coverage",
        "base_cost",
        "payer_coverage",
        "total_cost",
        "dispenses",
        "reason_code",
        "reason_description",
        "value_raw",
        "value_text",
        "text_value",
        "unit_original",
        "_source_row_num",
    }
)


# Explicit rename mapping so privacy_report.json distinguishes renamed columns from dropped ones.
RENAMED_SOURCE_COLUMNS: dict[str, set[str]] = {
    "clean_patients": set(),
    "clean_conditions": {"code", "description"},
    "clean_medications": {"code"},
    "clean_observations": {"code", "value_numeric", "unit_normalized"},
}


@dataclass
class TableReconciliation:
    """Record count reconciliation between normalized input and clean table."""

    norm_table: str
    clean_table: str
    norm_rows: int
    clean_rows: int
    matched: bool
    columns_removed: list[str]
    columns_retained: list[str]


@dataclass
class PrivacyReport:
    """Structured PII-free Phase 3 privacy transformation & leakage report."""

    pipeline_version: str
    pipeline_stage: str
    status: str
    pseudonym_algorithm: str
    pseudonym_format: str
    pseudonym_source_field: str
    key_source: str  # 'env_override' | 'local_key_file' | 'generated_local_key_file'
    is_anonymized: bool
    pseudonymization_note: str
    started_at_utc: str
    finished_at_utc: str
    duration_seconds: float
    patients_pseudonymized: int
    duplicate_pseudonyms_found: int
    patients_with_derived_metformin_age: int
    patients_without_metformin_age: int
    identifiers_removed_by_category: dict[str, list[str]]
    table_reconciliation: list[TableReconciliation]
    referential_integrity_passed: bool
    orphan_counts: dict[str, int]
    schema_leakage_passed: bool
    schema_leakage_findings: list[str]
    value_leakage_passed: bool
    value_leakage_findings: dict[str, int]
    secret_leakage_passed: bool
    secret_leakage_findings: list[str]
    reproducibility_check_passed: bool
    min_cohort_size_policy: int = MIN_COHORT_SIZE

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def load_or_create_secret_key(
    key_path: Path = DEFAULT_KEY_PATH,
    env_var: str = PSEUDO_KEY_ENV_VAR,
) -> tuple[bytes, str]:
    """Load HMAC secret key from env var or local file, generating a 256-bit key if absent.

    Returns `(key_bytes, key_source)`. Never prints, logs, or includes the key in exceptions.
    """
    env_val = os.environ.get(env_var)
    if env_val is not None and env_val.strip() != "":
        raw = env_val.strip()
        try:
            key_bytes = bytes.fromhex(raw)
        except ValueError:
            key_bytes = raw.encode("utf-8")
        if len(key_bytes) < 16:
            raise ValueError(f"Secret key supplied via {env_var} is too short (minimum 16 bytes).")
        return key_bytes, "env_override"

    key_path = Path(key_path)
    if key_path.exists():
        raw_hex = key_path.read_text(encoding="utf-8").strip()
        try:
            key_bytes = bytes.fromhex(raw_hex)
        except ValueError as exc:
            raise ValueError(f"Stored secret key file is not valid hexadecimal: {key_path.name}") from exc
        if len(key_bytes) < 32:
            raise ValueError(f"Stored secret key file must contain at least 32 bytes: {key_path.name}")
        return key_bytes, "local_key_file"

    key_path.parent.mkdir(parents=True, exist_ok=True)
    new_key = secrets.token_bytes(32)  # 256-bit cryptographically random secret
    hex_key = new_key.hex()

    fd = os.open(str(key_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(hex_key + "\n")
    except Exception:
        if key_path.exists():
            key_path.unlink()
        raise

    try:
        os.chmod(key_path, 0o600)
    except OSError:
        # Best-effort on filesystems that do not enforce POSIX permissions.
        pass

    return new_key, "generated_local_key_file"


def pseudonymize_patient_id(raw_patient_id: str, key: bytes) -> str:
    """Return stable HMAC-SHA256 pseudonymous identifier `PT_<32 hex chars>`."""
    if not raw_patient_id:
        raise ValueError("Cannot pseudonymize an empty patient identifier.")
    digest = hmac.new(key, raw_patient_id.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{PSEUDO_ID_PREFIX}{digest[:PSEUDO_ID_HEX_LEN]}"


def compute_age_years(birth_date: date, reference_date: date) -> int:
    """Compute exact completed calendar years between birth_date and reference_date.

    Leap-year handling: a person born 2000-02-29 is age 17 on 2018-02-28 and age 18 on 2018-03-01.
    """
    return (
        reference_date.year
        - birth_date.year
        - ((reference_date.month, reference_date.day) < (birth_date.month, birth_date.day))
    )


def _check_schema_leakage(clean_con: duckdb.DuckDBPyConnection) -> tuple[bool, list[str]]:
    """Inspect all tables and columns in the clean DB for forbidden identifiers."""
    findings: list[str] = []
    tables = [
        r[0]
        for r in clean_con.execute("SELECT table_name FROM information_schema.tables").fetchall()
    ]
    unexpected_tables = sorted(set(tables) - set(CLEAN_SCHEMAS.keys()) - {"privacy_metadata"})
    if unexpected_tables:
        findings.append(f"Unexpected tables present in clean DB: {unexpected_tables}")

    for table_name, expected_cols in CLEAN_SCHEMAS.items():
        if table_name not in tables:
            findings.append(f"Missing expected clean table: {table_name}")
            continue
        actual_cols = [r[0] for r in clean_con.execute(f'DESCRIBE "{table_name}"').fetchall()]
        if tuple(actual_cols) != expected_cols:
            findings.append(f"Schema mismatch on {table_name}: {actual_cols}")
        for col in actual_cols:
            col_low = col.lower()
            if col_low in FORBIDDEN_COLUMN_NAMES:
                findings.append(f"Forbidden column {table_name}.{col}")
            elif (
                col_low != "patient_pseudo_id"
                and ("pseudo" not in col_low)
                and (col_low.endswith("_id") or col_low == "id" or "ssn" in col_low or "birth" in col_low or "death" in col_low)
            ):
                findings.append(f"Potential identifier column {table_name}.{col}")

    return len(findings) == 0, findings


def _check_value_leakage(
    clean_con: duckdb.DuckDBPyConnection,
    staging_db_path: Path,
) -> tuple[bool, dict[str, int]]:
    """Scan clean string columns for exact matches against restricted staging identifiers.

    Returns counts only — NEVER prints, stores, or returns actual identifying values.
    """
    counts: dict[str, int] = {
        "patient_ids": 0,
        "encounter_ids": 0,
        "payer_ids": 0,
        "ssns": 0,
        "drivers_licences": 0,
        "passports": 0,
        "addresses": 0,
        "full_names": 0,
        "birth_dates": 0,
        "death_dates": 0,
    }

    # Attach staging READ-ONLY inside the verification scan and detach immediately after.
    escaped_stg = str(staging_db_path).replace("'", "''")
    clean_con.execute(f"ATTACH '{escaped_stg}' AS _stg_ro (READ_ONLY)")
    try:
        # Build deduplicated temp sets of restricted identifier strings inside memory.
        clean_con.execute(
            """
            CREATE OR REPLACE TEMP TABLE _scan_patient_ids AS
            SELECT DISTINCT patient_id AS val FROM _stg_ro.norm_patients WHERE patient_id IS NOT NULL;
            CREATE OR REPLACE TEMP TABLE _scan_encounter_ids AS
            SELECT DISTINCT encounter_id AS val FROM _stg_ro.norm_conditions WHERE encounter_id IS NOT NULL
            UNION
            SELECT DISTINCT encounter_id AS val FROM _stg_ro.norm_medications WHERE encounter_id IS NOT NULL
            UNION
            SELECT DISTINCT encounter_id AS val FROM _stg_ro.norm_observations WHERE encounter_id IS NOT NULL;
            CREATE OR REPLACE TEMP TABLE _scan_payer_ids AS
            SELECT DISTINCT payer_id AS val FROM _stg_ro.norm_medications WHERE payer_id IS NOT NULL;
            CREATE OR REPLACE TEMP TABLE _scan_ssns AS
            SELECT DISTINCT ssn AS val FROM _stg_ro.norm_patients WHERE ssn IS NOT NULL;
            CREATE OR REPLACE TEMP TABLE _scan_drivers AS
            SELECT DISTINCT drivers AS val FROM _stg_ro.norm_patients WHERE drivers IS NOT NULL;
            CREATE OR REPLACE TEMP TABLE _scan_passports AS
            SELECT DISTINCT passport AS val FROM _stg_ro.norm_patients WHERE passport IS NOT NULL;
            CREATE OR REPLACE TEMP TABLE _scan_addresses AS
            SELECT DISTINCT address AS val FROM _stg_ro.norm_patients WHERE address IS NOT NULL;
            CREATE OR REPLACE TEMP TABLE _scan_full_names AS
            SELECT DISTINCT TRIM(first_name || ' ' || last_name) AS val
            FROM _stg_ro.norm_patients
            WHERE first_name IS NOT NULL AND last_name IS NOT NULL;
            CREATE OR REPLACE TEMP TABLE _scan_birth_dates AS
            SELECT DISTINCT strftime(birth_date, '%Y-%m-%d') AS val
            FROM _stg_ro.norm_patients WHERE birth_date IS NOT NULL;
            CREATE OR REPLACE TEMP TABLE _scan_death_dates AS
            SELECT DISTINCT strftime(death_date, '%Y-%m-%d') AS val
            FROM _stg_ro.norm_patients WHERE death_date IS NOT NULL;
            """
        )

        # Distinct strings present across clean text columns (excluding DATE columns).
        # Note: birth/death date strings are checked explicitly against all clean varchar cols too.
        clean_con.execute(
            """
            CREATE OR REPLACE TEMP TABLE _clean_distinct_strings AS
            SELECT DISTINCT patient_pseudo_id AS val FROM clean_patients WHERE patient_pseudo_id IS NOT NULL
            UNION
            SELECT DISTINCT patient_pseudo_id FROM clean_conditions WHERE patient_pseudo_id IS NOT NULL
            UNION
            SELECT DISTINCT diagnosis_code FROM clean_conditions WHERE diagnosis_code IS NOT NULL
            UNION
            SELECT DISTINCT diagnosis_description FROM clean_conditions WHERE diagnosis_description IS NOT NULL
            UNION
            SELECT DISTINCT patient_pseudo_id FROM clean_medications WHERE patient_pseudo_id IS NOT NULL
            UNION
            SELECT DISTINCT medication_code FROM clean_medications WHERE medication_code IS NOT NULL
            UNION
            SELECT DISTINCT generic_name FROM clean_medications WHERE generic_name IS NOT NULL
            UNION
            SELECT DISTINCT patient_pseudo_id FROM clean_observations WHERE patient_pseudo_id IS NOT NULL
            UNION
            SELECT DISTINCT observation_code FROM clean_observations WHERE observation_code IS NOT NULL
            UNION
            SELECT DISTINCT description FROM clean_observations WHERE description IS NOT NULL
            UNION
            SELECT DISTINCT normalized_unit FROM clean_observations WHERE normalized_unit IS NOT NULL;
            """
        )

        scan_tables = {
            "patient_ids": "_scan_patient_ids",
            "encounter_ids": "_scan_encounter_ids",
            "payer_ids": "_scan_payer_ids",
            "ssns": "_scan_ssns",
            "drivers_licences": "_scan_drivers",
            "passports": "_scan_passports",
            "addresses": "_scan_addresses",
            "full_names": "_scan_full_names",
            "birth_dates": "_scan_birth_dates",
            "death_dates": "_scan_death_dates",
        }
        for label, tbl in scan_tables.items():
            hits = int(
                clean_con.execute(
                    f"SELECT COUNT(*) FROM _clean_distinct_strings c JOIN {tbl} s ON c.val = s.val"
                ).fetchone()[0]
            )
            counts[label] = hits
            clean_con.execute(f"DROP TABLE IF EXISTS {tbl}")

        clean_con.execute("DROP TABLE IF EXISTS _clean_distinct_strings")
    finally:
        clean_con.execute("DETACH _stg_ro")

    return all(v == 0 for v in counts.values()), counts


def _check_secret_leakage(
    clean_con: duckdb.DuckDBPyConnection,
    key_bytes: bytes,
    report_candidate_text: str,
) -> tuple[bool, list[str]]:
    """Ensure the secret key (hex and prefix) never appears in clean DB or report text."""
    findings: list[str] = []
    key_hex = key_bytes.hex().lower()
    key_prefix = key_hex[:16]

    if key_hex in report_candidate_text.lower() or key_prefix in report_candidate_text.lower():
        findings.append("Secret key material detected in privacy report payload.")

    # Scan distinct strings across clean DB tables and metadata table.
    meta_rows = clean_con.execute("SELECT * FROM privacy_metadata").fetchall()
    meta_blob = json.dumps(meta_rows, default=str).lower()
    if key_hex in meta_blob or key_prefix in meta_blob:
        findings.append("Secret key material detected in privacy_metadata table.")

    # Check clean VARCHAR columns for key hex substring.
    checks = [
        ("clean_patients", "patient_pseudo_id"),
        ("clean_conditions", "patient_pseudo_id"),
        ("clean_conditions", "diagnosis_description"),
        ("clean_medications", "patient_pseudo_id"),
        ("clean_medications", "generic_name"),
        ("clean_observations", "patient_pseudo_id"),
        ("clean_observations", "description"),
    ]
    for tbl, col in checks:
        hit = int(
            clean_con.execute(
                f"SELECT COUNT(*) FROM \"{tbl}\" WHERE LOWER(COALESCE(\"{col}\", '')) LIKE ?",
                [f"%{key_prefix}%"],
            ).fetchone()[0]
        )
        if hit > 0:
            findings.append(f"Secret key substring detected in {tbl}.{col}.")

    return len(findings) == 0, findings


def run_privacy_engine(
    staging_db_path: Path,
    clean_db_path: Path = DEFAULT_CLEAN_DB_PATH,
    key_path: Path = DEFAULT_KEY_PATH,
    report_path: Path | None = DEFAULT_PRIVACY_REPORT_PATH,
    *,
    secret_key: bytes | None = None,
) -> PrivacyReport:
    """Transform restricted `norm_*` tables into minimized pseudonymized `clean_*` tables.

    Opens `staging_db_path` strictly read-only and builds `clean_db_path` atomically.
    When `secret_key` is supplied directly (bytes, >= 32 bytes), both the
    `CLINTRACE_PSEUDO_KEY` environment variable and all key-file reads/writes are bypassed.
    """
    staging_db_path = Path(staging_db_path)
    clean_db_path = Path(clean_db_path)
    if not staging_db_path.exists():
        raise FileNotFoundError(f"Staging database not found: {staging_db_path}")

    started_at = datetime.now(timezone.utc)
    t0 = time.perf_counter()

    if secret_key is not None:
        if not isinstance(secret_key, (bytes, bytearray)):
            raise ValueError("secret_key must be bytes or bytearray.")
        if len(secret_key) < 32:
            raise ValueError("secret_key must contain at least 32 bytes.")
        key_bytes = bytes(secret_key)
        key_source = "ephemeral_memory"
    else:
        key_bytes, key_source = load_or_create_secret_key(key_path=key_path)

    # Read restricted normalized data strictly READ-ONLY.
    stg_con = duckdb.connect(str(staging_db_path), read_only=True)
    try:
        existing = {
            r[0] for r in stg_con.execute("SELECT table_name FROM information_schema.tables").fetchall()
        }
        required = {"norm_patients", "norm_conditions", "norm_medications", "norm_observations"}
        missing = sorted(required - existing)
        if missing:
            raise ValueError(f"Missing Phase 2 normalized tables in staging DB: {missing}")

        norm_col_map: dict[str, list[str]] = {
            tbl: [r[0] for r in stg_con.execute(f"DESCRIBE {tbl}").fetchall()]
            for tbl in sorted(required)
        }
        norm_counts: dict[str, int] = {
            tbl: int(stg_con.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0])
            for tbl in sorted(required)
        }

        # Pull ONLY (patient_id, birth_date) + earliest valid metformin start_date (code 860975).
        patient_age_rows = stg_con.execute(
            """
            WITH first_metformin AS (
                SELECT
                    patient_id,
                    MIN(start_date) AS first_metformin_date
                FROM norm_medications
                WHERE code = ?
                  AND start_date IS NOT NULL
                GROUP BY patient_id
            )
            SELECT
                p.patient_id,
                p.birth_date,
                fm.first_metformin_date
            FROM norm_patients p
            LEFT JOIN first_metformin fm
                ON p.patient_id = fm.patient_id
            ORDER BY p.patient_id
            """,
            [METFORMIN_RXNORM_CODE],
        ).fetchall()
    finally:
        stg_con.close()

    # Build ephemeral pseudonym map and derived age in memory (never written to clean DB).
    pseudo_map_rows: list[tuple[str, str, int | None]] = []
    seen_pseudos: set[str] = set()
    dup_pseudos = 0
    with_age = 0
    without_age = 0

    for raw_pid, birth_date, first_met_date in patient_age_rows:
        pseudo_id = pseudonymize_patient_id(raw_pid, key_bytes)
        if pseudo_id in seen_pseudos:
            dup_pseudos += 1
        seen_pseudos.add(pseudo_id)

        derived_age: int | None = None
        if birth_date is not None and first_met_date is not None:
            derived_age = compute_age_years(birth_date, first_met_date)
            with_age += 1
        else:
            without_age += 1

        pseudo_map_rows.append((raw_pid, pseudo_id, derived_age))

    if dup_pseudos > 0:
        raise RuntimeError(f"Pseudonym collision detected: {dup_pseudos} duplicate pseudonyms.")

    # Quick internal reproducibility check (without revealing any IDs or key material).
    repro_ok = True
    if pseudo_map_rows:
        sample_raw, sample_pseudo, _ = pseudo_map_rows[0]
        alt_key = bytes((b ^ 0xFF) for b in key_bytes)
        repro_ok = (
            pseudonymize_patient_id(sample_raw, key_bytes) == sample_pseudo
            and pseudonymize_patient_id(sample_raw, alt_key) != sample_pseudo
        )

    # Build clean DB into a temporary sibling file and swap atomically on success.
    clean_db_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_db_path = clean_db_path.with_suffix(clean_db_path.suffix + ".tmp")
    if tmp_db_path.exists():
        tmp_db_path.unlink()

    clean_con = duckdb.connect(str(tmp_db_path))
    try:
        # Ephemeral mapping exists ONLY in temp memory during build, dropped before commit.
        clean_con.execute(
            """
            CREATE TEMP TABLE _ephemeral_id_map (
                raw_patient_id VARCHAR PRIMARY KEY,
                patient_pseudo_id VARCHAR UNIQUE NOT NULL,
                age_at_first_metformin INTEGER
            )
            """
        )
        if pseudo_map_rows:
            clean_con.executemany(
                "INSERT INTO _ephemeral_id_map VALUES (?, ?, ?)",
                pseudo_map_rows,
            )

        clean_con.execute(
            """
            CREATE TABLE clean_patients AS
            SELECT
                patient_pseudo_id,
                age_at_first_metformin
            FROM _ephemeral_id_map
            ORDER BY patient_pseudo_id
            """
        )

        escaped_stg = str(staging_db_path).replace("'", "''")
        clean_con.execute(f"ATTACH '{escaped_stg}' AS _stg_ro (READ_ONLY)")
        try:
            clean_con.execute(
                """
                CREATE TABLE clean_conditions AS
                SELECT
                    m.patient_pseudo_id,
                    c.start_date,
                    c.stop_date,
                    c.stop_date_invalidated,
                    c.code AS diagnosis_code,
                    c.description AS diagnosis_description
                FROM _stg_ro.norm_conditions c
                INNER JOIN _ephemeral_id_map m
                    ON c.patient_id = m.raw_patient_id
                ORDER BY m.patient_pseudo_id, c.start_date, c.code
                """
            )

            clean_con.execute(
                """
                CREATE TABLE clean_medications AS
                SELECT
                    m.patient_pseudo_id,
                    med.start_date,
                    med.stop_date,
                    med.stop_date_invalidated,
                    med.duration_days,
                    med.code AS medication_code,
                    med.generic_name,
                    med.mapping_method,
                    med.is_semantic_dup_variant
                FROM _stg_ro.norm_medications med
                INNER JOIN _ephemeral_id_map m
                    ON med.patient_id = m.raw_patient_id
                ORDER BY m.patient_pseudo_id, med.start_date, med.code
                """
            )

            clean_con.execute(
                """
                CREATE TABLE clean_observations AS
                SELECT
                    m.patient_pseudo_id,
                    o.obs_date,
                    o.code AS observation_code,
                    o.description,
                    o.obs_type,
                    o.value_numeric AS numeric_value,
                    o.unit_normalized AS normalized_unit,
                    o.unit_quality_flag,
                    o.include_in_combined_unit_agg,
                    o.is_semantic_dup_variant
                FROM _stg_ro.norm_observations o
                INNER JOIN _ephemeral_id_map m
                    ON o.patient_id = m.raw_patient_id
                ORDER BY m.patient_pseudo_id, o.obs_date, o.code
                """
            )
        finally:
            clean_con.execute("DETACH _stg_ro")

        # Immediately destroy ephemeral mapping table so NO reversible link exists anywhere.
        clean_con.execute("DROP TABLE _ephemeral_id_map")

        # Store safe non-identifying privacy metadata in clean DB.
        clean_con.execute(
            """
            CREATE TABLE privacy_metadata (
                pipeline_version VARCHAR NOT NULL,
                pseudonym_algorithm VARCHAR NOT NULL,
                pseudonym_format VARCHAR NOT NULL,
                is_anonymized BOOLEAN NOT NULL,
                requires_aggregate_suppression BOOLEAN NOT NULL,
                min_cohort_size INTEGER NOT NULL,
                created_at_utc VARCHAR NOT NULL
            )
            """
        )
        clean_con.execute(
            "INSERT INTO privacy_metadata VALUES (?, ?, ?, ?, ?, ?, ?)",
            [
                __version__,
                "HMAC-SHA256",
                f"{PSEUDO_ID_PREFIX}<{PSEUDO_ID_HEX_LEN}hex>",
                False,  # Pseudonymization != full anonymization!
                True,
                MIN_COHORT_SIZE,
                started_at.isoformat(),
            ],
        )

        # Verify record count reconciliation.
        reconciliations: list[TableReconciliation] = []
        mapping_pairs = [
            ("norm_patients", "clean_patients"),
            ("norm_conditions", "clean_conditions"),
            ("norm_medications", "clean_medications"),
            ("norm_observations", "clean_observations"),
        ]
        for norm_tbl, clean_tbl in mapping_pairs:
            c_rows = int(clean_con.execute(f"SELECT COUNT(*) FROM {clean_tbl}").fetchone()[0])
            n_rows = norm_counts[norm_tbl]
            retained = list(CLEAN_SCHEMAS[clean_tbl])
            renamed = RENAMED_SOURCE_COLUMNS.get(clean_tbl, set())
            removed = [c for c in norm_col_map[norm_tbl] if c not in retained and c not in renamed]
            reconciliations.append(
                TableReconciliation(
                    norm_table=norm_tbl,
                    clean_table=clean_tbl,
                    norm_rows=n_rows,
                    clean_rows=c_rows,
                    matched=(n_rows == c_rows),
                    columns_removed=removed,
                    columns_retained=retained,
                )
            )
            if n_rows != c_rows:
                raise RuntimeError(
                    f"Clean reconciliation failed for {clean_tbl}: norm={n_rows}, clean={c_rows}"
                )

        # Verify referential integrity across all clean clinical tables.
        orphan_counts: dict[str, int] = {}
        for child_tbl in ("clean_conditions", "clean_medications", "clean_observations"):
            orphans = int(
                clean_con.execute(
                    f"""
                    SELECT COUNT(*) FROM {child_tbl} c
                    LEFT JOIN clean_patients p ON c.patient_pseudo_id = p.patient_pseudo_id
                    WHERE p.patient_pseudo_id IS NULL
                    """
                ).fetchone()[0]
            )
            orphan_counts[child_tbl] = orphans
        ref_integrity_ok = all(v == 0 for v in orphan_counts.values())

        schema_ok, schema_findings = _check_schema_leakage(clean_con)
        value_ok, value_findings = _check_value_leakage(clean_con, staging_db_path)

        # Draft report to run secret leakage scan against final payload too.
        identifiers_removed = {
            "direct_patient_identifiers": [
                "patient_id", "ssn", "drivers", "passport",
                "prefix", "first_name", "last_name", "suffix", "maiden_name",
                "address", "city", "zip", "lat", "lon", "birthplace",
            ],
            "restricted_dates": [
                "birth_date (used only to derive age_at_first_metformin, then dropped)",
                "death_date", "is_deceased", "death_date_invalidated",
            ],
            "clinical_system_identifiers": [
                "conditions.encounter_id",
                "medications.encounter_id", "medications.payer_id",
                "observations.encounter_id",
            ],
            "quasi_identifiers_and_financials_removed": [
                "marital", "race", "ethnicity", "gender", "state", "county",
                "healthcare_expenses", "healthcare_coverage",
                "medications.base_cost", "medications.payer_coverage",
                "medications.dispenses", "medications.total_cost",
                "medications.description", "medications.normalized_description",
                "medications.reason_code", "medications.reason_description",
            ],
            "free_text_and_raw_value_fields_removed": [
                "observations.value_raw",
                "observations.value_text (incl. 2,144 unique ECG notes & 1,539 cause-of-death labels)",
                "observations.unit_original",
            ],
            "internal_lineage_columns_removed": [
                "_source_row_num (all 4 tables)",
            ],
        }

        finished_at = datetime.now(timezone.utc)
        duration_seconds = round(time.perf_counter() - t0, 3)

        report = PrivacyReport(
            pipeline_version=__version__,
            pipeline_stage="phase_3_privacy_engine",
            status="PENDING_SECRET_CHECK",
            pseudonym_algorithm="HMAC-SHA256",
            pseudonym_format=f"{PSEUDO_ID_PREFIX}<{PSEUDO_ID_HEX_LEN}hex>",
            pseudonym_source_field="patients.Id",
            key_source=key_source,
            is_anonymized=False,
            pseudonymization_note=(
                "Stable pseudonyms remain linkable and are NOT equivalent to full anonymization. "
                "Aggregate-only queries with MIN_COHORT_SIZE=10 suppression remain mandatory."
            ),
            started_at_utc=started_at.isoformat(),
            finished_at_utc=finished_at.isoformat(),
            duration_seconds=duration_seconds,
            patients_pseudonymized=len(pseudo_map_rows),
            duplicate_pseudonyms_found=dup_pseudos,
            patients_with_derived_metformin_age=with_age,
            patients_without_metformin_age=without_age,
            identifiers_removed_by_category=identifiers_removed,
            table_reconciliation=reconciliations,
            referential_integrity_passed=ref_integrity_ok,
            orphan_counts=orphan_counts,
            schema_leakage_passed=schema_ok,
            schema_leakage_findings=schema_findings,
            value_leakage_passed=value_ok,
            value_leakage_findings=value_findings,
            secret_leakage_passed=False,
            secret_leakage_findings=[],
            reproducibility_check_passed=repro_ok,
        )

        secret_ok, secret_findings = _check_secret_leakage(
            clean_con, key_bytes, json.dumps(report.to_dict())
        )
        report.secret_leakage_passed = secret_ok
        report.secret_leakage_findings = secret_findings

        all_passed = (
            ref_integrity_ok
            and schema_ok
            and value_ok
            and secret_ok
            and repro_ok
            and all(r.matched for r in reconciliations)
        )
        report.status = "SUCCESS" if all_passed else "FAILED"
    except Exception:
        clean_con.close()
        if tmp_db_path.exists():
            tmp_db_path.unlink()
        raise
    else:
        clean_con.close()

    if report.status != "SUCCESS":
        if tmp_db_path.exists():
            tmp_db_path.unlink()
        raise RuntimeError(
            "Privacy validation failed; clean database was NOT promoted. "
            f"ref_ok={report.referential_integrity_passed}, schema_ok={report.schema_leakage_passed}, "
            f"value_ok={report.value_leakage_passed}, secret_ok={report.secret_leakage_passed}, "
            f"repro_ok={report.reproducibility_check_passed}"
        )

    # Atomic swap into final destination path.
    os.replace(tmp_db_path, clean_db_path)

    if report_path is not None:
        report_path = Path(report_path)
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(json.dumps(report.to_dict(), indent=2), encoding="utf-8")

    return report
