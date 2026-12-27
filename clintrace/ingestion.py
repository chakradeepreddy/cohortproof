"""Phase 1 Ingestion Engine: CSV validation, DuckDB staging load, and rejection ledger.

Responsibilities (Phase 1 ONLY):
- Accept a configurable input directory containing the four clinical CSV files.
- Validate file presence and CSV header schemas strictly.
- Load raw values as VARCHAR into DuckDB staging tables (no normalization or coercion).
- Detect and safely log malformed rows, missing/duplicate patient IDs,
  unknown patient references, and exact duplicate rows.
- Preserve semantic duplicates and invalid date-order anomalies with diagnostic flags
  so Phase 2 handles approved transformation rules cleanly.
- Enforce the exact row-conservation invariant:
      rows_read == rows_accepted + rows_rejected
- Never write raw PII (names, SSNs, addresses, original patient UUIDs) into
  rejection logs, anomaly logs, or JSON summary reports.
"""

from __future__ import annotations

import csv
import json
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import duckdb

from clintrace import __version__
from clintrace.config import NO_NULL_SENTINEL, TABLE_SCHEMAS, TableSchema


class SchemaValidationError(ValueError):
    """Raised when an input directory, required CSV file, or header schema is invalid."""


@dataclass
class TableIngestionStats:
    """Aggregate ingestion metrics for one input CSV table (no PII)."""

    table_name: str
    filename: str
    schema_valid: bool
    actual_columns: list[str]
    missing_columns: list[str]
    extra_columns: list[str]
    rows_read: int = 0
    rows_accepted: int = 0
    rows_rejected: int = 0
    malformed_rows: int = 0
    missing_patient_id_rows: int = 0
    duplicate_patient_id_rows: int = 0
    unknown_patient_rows: int = 0
    exact_duplicates_removed: int = 0
    conservation_check_passed: bool = False
    blank_value_counts: dict[str, int] = field(default_factory=dict)
    literal_null_counts: dict[str, int] = field(default_factory=dict)
    anomaly_counts: dict[str, int] = field(default_factory=dict)


@dataclass
class IngestionReport:
    """Structured Phase 1 ingestion report (safe aggregate metadata only)."""

    pipeline_version: str
    pipeline_stage: str
    status: str
    input_dir_name: str
    started_at_utc: str
    finished_at_utc: str
    duration_seconds: float
    total_rows_read: int
    total_rows_accepted: int
    total_rows_rejected: int
    all_conservation_checks_passed: bool
    tables: list[TableIngestionStats]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _quote_ident(name: str) -> str:
    """Safely double-quote a SQL identifier for DuckDB."""
    return '"' + name.replace('"', '""') + '"'


def _escape_sql_literal(value: str) -> str:
    """Safely single-quote a SQL string literal for DuckDB DDL statements."""
    return "'" + value.replace("'", "''") + "'"


def _read_and_validate_header(csv_path: Path, schema: TableSchema) -> tuple[list[str], list[str], list[str]]:
    """Read CSV header row and check required columns exist."""
    if not csv_path.exists():
        raise SchemaValidationError(f"Required file missing: {schema.filename}")
    if not csv_path.is_file():
        raise SchemaValidationError(f"Expected a file but found non-file: {schema.filename}")

    # Read ONLY the header line(s) in binary mode so Python's 8 KB text buffer
    # never triggers inconsistent whole-file failures for invalid UTF-8 bytes
    # occurring in data rows after a valid header; data rows are consistently
    # handled and logged by DuckDB's store_rejects reader.
    header_bytes = b""
    with csv_path.open("rb") as handle:
        while True:
            chunk = handle.readline()
            if not chunk:
                break
            header_bytes += chunk
            # Keep reading if a quoted header field spans multiple lines.
            if header_bytes.count(b'"') % 2 == 0:
                break

    if not header_bytes:
        raise SchemaValidationError(f"CSV file is empty (no header row): {schema.filename}")

    try:
        header_text = header_bytes.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise SchemaValidationError(f"Invalid UTF-8 encoding in CSV header: {schema.filename}") from exc

    reader = csv.reader([header_text])
    try:
        header = next(reader)
    except StopIteration as exc:
        raise SchemaValidationError(f"CSV file is empty (no header row): {schema.filename}") from exc

    if len(header) != len(set(header)):
        raise SchemaValidationError(f"Duplicate column names detected in header of {schema.filename}")

    if any(col.strip() == "" for col in header):
        raise SchemaValidationError(f"Blank column name detected in header of {schema.filename}")

    required_set = set(schema.required_columns)
    actual_set = set(header)
    missing = [col for col in schema.required_columns if col not in actual_set]
    extra = [col for col in header if col not in required_set]

    if missing:
        raise SchemaValidationError(
            f"Schema validation failed for {schema.filename}: missing required columns {missing}"
        )

    return header, missing, extra


def _init_metadata_tables(con: duckdb.DuckDBPyConnection) -> None:
    """Create clean Phase 1 staging metadata tables."""
    con.execute(
        """
        CREATE OR REPLACE TABLE ingestion_rejections (
            table_name VARCHAR NOT NULL,
            source_row_num BIGINT NOT NULL,
            rejection_reason VARCHAR NOT NULL,
            record_fingerprint VARCHAR NOT NULL,
            details VARCHAR NOT NULL
        );

        CREATE OR REPLACE TABLE ingestion_anomalies (
            table_name VARCHAR NOT NULL,
            source_row_num BIGINT NOT NULL,
            anomaly_type VARCHAR NOT NULL,
            record_fingerprint VARCHAR NOT NULL,
            details VARCHAR NOT NULL
        );

        CREATE OR REPLACE TABLE ingestion_summary (
            table_name VARCHAR PRIMARY KEY,
            filename VARCHAR NOT NULL,
            schema_valid BOOLEAN NOT NULL,
            rows_read BIGINT NOT NULL,
            rows_accepted BIGINT NOT NULL,
            rows_rejected BIGINT NOT NULL,
            malformed_rows BIGINT NOT NULL,
            missing_patient_id_rows BIGINT NOT NULL,
            duplicate_patient_id_rows BIGINT NOT NULL,
            unknown_patient_rows BIGINT NOT NULL,
            exact_duplicates_removed BIGINT NOT NULL,
            conservation_check_passed BOOLEAN NOT NULL,
            missing_columns_json VARCHAR NOT NULL,
            extra_columns_json VARCHAR NOT NULL,
            blank_value_counts_json VARCHAR NOT NULL,
            literal_null_counts_json VARCHAR NOT NULL,
            anomaly_counts_json VARCHAR NOT NULL
        );
        """
    )


def _fingerprint_expr(columns: list[str]) -> str:
    """Build DuckDB SQL expression returning a 16-char SHA-256 fingerprint of a row."""
    quoted = [f"COALESCE({_quote_ident(c)}, '<NULL>')" for c in columns]
    return f"LEFT(sha256(concat_ws('|', {', '.join(quoted)})), 16)"


def _load_raw_with_rejects(
    con: duckdb.DuckDBPyConnection,
    csv_path: Path,
    schema: TableSchema,
    header: list[str],
) -> tuple[str, int]:
    """Load CSV into a temporary DuckDB table as all-VARCHAR while logging malformed lines.

    Returns (temp_table_name, malformed_row_count).
    """
    raw_table = f"_raw_{schema.table_name}"
    rejects_table = f"_csv_rejects_{schema.table_name}"
    scans_table = f"_csv_scans_{schema.table_name}"

    con.execute(f"DROP TABLE IF EXISTS {_quote_ident(raw_table)}")
    con.execute(f"DROP TABLE IF EXISTS {_quote_ident(rejects_table)}")
    con.execute(f"DROP TABLE IF EXISTS {_quote_ident(scans_table)}")

    col_spec = ", ".join(f"{_quote_ident(col)}: 'VARCHAR'" for col in header)
    csv_literal = _escape_sql_literal(str(csv_path))

    # nullstr uses an unreachable sentinel so "" and literal "null" remain untouched
    # in Phase 1 staging; strict_mode=true prevents silent truncation of extra columns,
    # and store_rejects captures both missing-column and extra-column parse errors.
    con.execute(
        f"""
        CREATE TEMP TABLE {_quote_ident(raw_table)} AS
        SELECT
            row_number() OVER () AS _source_row_num,
            *
        FROM read_csv(
            {csv_literal},
            header = true,
            all_varchar = true,
            auto_detect = false,
            columns = {{{col_spec}}},
            delim = ',',
            quote = '"',
            escape = '"',
            nullstr = {_escape_sql_literal(NO_NULL_SENTINEL)},
            strict_mode = true,
            ignore_errors = true,
            store_rejects = true,
            rejects_table = {_escape_sql_literal(rejects_table)},
            rejects_scan = {_escape_sql_literal(scans_table)}
        )
        """
    )

    malformed_count = 0
    table_exists = con.execute(
        "SELECT COUNT(*) FROM information_schema.tables WHERE table_name = ?",
        [rejects_table],
    ).fetchone()[0]

    if table_exists:
        # DuckDB may emit multiple error entries for a single malformed CSV line
        # (one per missing/extra column). Deduplicate by line so rows_read is exact.
        malformed_count = con.execute(
            f"SELECT COUNT(DISTINCT line) FROM {_quote_ident(rejects_table)}"
        ).fetchone()[0]
        if malformed_count > 0:
            # Hash the raw csv_line so NO raw PII persists in ingestion_rejections.
            con.execute(
                f"""
                INSERT INTO ingestion_rejections
                    (table_name, source_row_num, rejection_reason, record_fingerprint, details)
                SELECT
                    ?,
                    CAST(line AS BIGINT),
                    'MALFORMED_ROW',
                    LEFT(sha256(COALESCE(MIN(csv_line), '')), 16),
                    'CSV parse error: ' || COALESCE(MIN(error_type), 'UNKNOWN')
                FROM {_quote_ident(rejects_table)}
                GROUP BY line
                ORDER BY line
                """,
                [schema.table_name],
            )
        # Drop DuckDB's internal rejects tables immediately to remove raw csv_line content.
        con.execute(f"DROP TABLE IF EXISTS {_quote_ident(rejects_table)}")
    con.execute(f"DROP TABLE IF EXISTS {_quote_ident(scans_table)}")

    return raw_table, int(malformed_count)


def _compute_null_and_blank_counts(
    con: duckdb.DuckDBPyConnection,
    table_name: str,
    columns: list[str],
) -> tuple[dict[str, int], dict[str, int]]:
    """Count blank/whitespace-only and literal 'null' values per column without altering rows."""
    if not columns:
        return {}, {}

    blank_exprs = [
        f"COUNT(*) FILTER (WHERE {_quote_ident(c)} IS NULL OR TRIM({_quote_ident(c)}) = '')"
        for c in columns
    ]
    null_exprs = [
        f"COUNT(*) FILTER (WHERE LOWER(TRIM(COALESCE({_quote_ident(c)}, ''))) = 'null')"
        for c in columns
    ]
    row = con.execute(f"SELECT {', '.join(blank_exprs + null_exprs)} FROM {_quote_ident(table_name)}").fetchone()
    n = len(columns)
    blank_counts = {columns[i]: int(row[i]) for i in range(n)}
    literal_null_counts = {columns[i]: int(row[n + i]) for i in range(n)}
    return blank_counts, literal_null_counts


def _record_non_destructive_anomalies(
    con: duckdb.DuckDBPyConnection,
    schema: TableSchema,
    staging_table: str,
    columns: list[str],
) -> dict[str, int]:
    """Flag date-order anomalies and semantic duplicates WITHOUT removing rows."""
    fp = _fingerprint_expr(columns)
    anomaly_counts: dict[str, int] = {}

    if schema.table_name == "patients":
        con.execute(
            f"""
            INSERT INTO ingestion_anomalies
                (table_name, source_row_num, anomaly_type, record_fingerprint, details)
            SELECT
                'patients',
                _source_row_num,
                'DEATH_BEFORE_BIRTH',
                {fp},
                'DEATHDATE precedes BIRTHDATE (preserved in staging for Phase 2 review)'
            FROM {_quote_ident(staging_table)}
            WHERE TRIM(COALESCE("BIRTHDATE", '')) != ''
              AND TRIM(COALESCE("DEATHDATE", '')) != ''
              AND SUBSTR(TRIM("DEATHDATE"), 1, 10) < SUBSTR(TRIM("BIRTHDATE"), 1, 10)
            """
        )
    elif schema.table_name == "conditions":
        con.execute(
            f"""
            INSERT INTO ingestion_anomalies
                (table_name, source_row_num, anomaly_type, record_fingerprint, details)
            SELECT
                'conditions',
                _source_row_num,
                'COND_STOP_BEFORE_START',
                {fp},
                'Condition STOP precedes START (preserved in staging for Phase 2 handling)'
            FROM {_quote_ident(staging_table)}
            WHERE TRIM(COALESCE("START", '')) != ''
              AND TRIM(COALESCE("STOP", '')) != ''
              AND SUBSTR(TRIM("STOP"), 1, 10) < SUBSTR(TRIM("START"), 1, 10)
            """
        )
    elif schema.table_name == "medications":
        con.execute(
            f"""
            INSERT INTO ingestion_anomalies
                (table_name, source_row_num, anomaly_type, record_fingerprint, details)
            SELECT
                'medications',
                _source_row_num,
                'MED_STOP_BEFORE_START',
                {fp},
                'Medication STOP precedes START (Phase 2 rule: preserve START, set STOP to NULL)'
            FROM {_quote_ident(staging_table)}
            WHERE TRIM(COALESCE("START", '')) != ''
              AND TRIM(COALESCE("STOP", '')) != ''
              AND SUBSTR(TRIM("STOP"), 1, 10) < SUBSTR(TRIM("START"), 1, 10)
            """
        )
        # Flag (do NOT delete) semantic medication duplicates sharing (PATIENT, CODE, START, STOP).
        con.execute(
            f"""
            WITH ranked AS (
                SELECT
                    _source_row_num,
                    {fp} AS fp,
                    row_number() OVER (
                        PARTITION BY "PATIENT", "CODE", "START", "STOP"
                        ORDER BY _source_row_num
                    ) AS sem_rn
                FROM {_quote_ident(staging_table)}
            )
            INSERT INTO ingestion_anomalies
                (table_name, source_row_num, anomaly_type, record_fingerprint, details)
            SELECT
                'medications',
                _source_row_num,
                'MED_SEMANTIC_DUPLICATE_VARIANT',
                fp,
                'Shares (PATIENT, CODE, START, STOP) with earlier row; preserved as billing/encounter variant'
            FROM ranked
            WHERE sem_rn > 1
            """
        )
    elif schema.table_name == "observations":
        # Flag (do NOT delete) semantic observation duplicates sharing (PATIENT, DATE, CODE, VALUE, UNITS).
        con.execute(
            f"""
            WITH ranked AS (
                SELECT
                    _source_row_num,
                    {fp} AS fp,
                    row_number() OVER (
                        PARTITION BY "PATIENT", "DATE", "CODE", "VALUE", "UNITS"
                        ORDER BY _source_row_num
                    ) AS sem_rn
                FROM {_quote_ident(staging_table)}
            )
            INSERT INTO ingestion_anomalies
                (table_name, source_row_num, anomaly_type, record_fingerprint, details)
            SELECT
                'observations',
                _source_row_num,
                'OBS_SEMANTIC_DUPLICATE_VARIANT',
                fp,
                'Shares (PATIENT, DATE, CODE, VALUE, UNITS) with earlier row; preserved (differs in encounter/description)'
            FROM ranked
            WHERE sem_rn > 1
            """
        )

    rows = con.execute(
        """
        SELECT anomaly_type, COUNT(*)
        FROM ingestion_anomalies
        WHERE table_name = ?
        GROUP BY anomaly_type
        ORDER BY anomaly_type
        """,
        [schema.table_name],
    ).fetchall()
    for anomaly_type, count in rows:
        anomaly_counts[str(anomaly_type)] = int(count)
    return anomaly_counts


def _ingest_single_table(
    con: duckdb.DuckDBPyConnection,
    input_dir: Path,
    schema: TableSchema,
) -> TableIngestionStats:
    """Validate, stage, filter exact duplicates/invalid FK rows, and audit one table."""
    csv_path = input_dir / schema.filename
    header, missing_cols, extra_cols = _read_and_validate_header(csv_path, schema)

    raw_table, malformed_count = _load_raw_with_rejects(con, csv_path, schema, header)
    parsed_count = int(con.execute(f"SELECT COUNT(*) FROM {_quote_ident(raw_table)}").fetchone()[0])
    rows_read = parsed_count + malformed_count

    blank_counts, literal_null_counts = _compute_null_and_blank_counts(con, raw_table, header)

    staging_table = f"stg_{schema.table_name}"
    con.execute(f"DROP TABLE IF EXISTS {_quote_ident(staging_table)}")

    quoted_cols = ", ".join(_quote_ident(c) for c in header)
    pid_col = _quote_ident(schema.patient_id_column)
    fp = _fingerprint_expr(header)

    if schema.is_patient_master:
        work_table = "_classified_patients"
        con.execute(
            f"""
            CREATE OR REPLACE TEMP TABLE {_quote_ident(work_table)} AS
            SELECT
                _source_row_num,
                {quoted_cols},
                {fp} AS _fp,
                CASE
                    WHEN {pid_col} IS NULL OR TRIM({pid_col}) = '' THEN 'MISSING_PATIENT_ID'
                    WHEN row_number() OVER (PARTITION BY {quoted_cols} ORDER BY _source_row_num) > 1
                        THEN 'EXACT_DUPLICATE_ROW'
                    WHEN row_number() OVER (
                        PARTITION BY CASE WHEN TRIM(COALESCE({pid_col}, '')) = '' THEN NULL ELSE {pid_col} END
                        ORDER BY _source_row_num
                    ) > 1
                        THEN 'DUPLICATE_PATIENT_ID'
                    ELSE NULL
                END AS _reject_reason
            FROM {_quote_ident(raw_table)}
            """
        )
    else:
        work_table = f"_classified_{schema.table_name}"
        con.execute(
            f"""
            CREATE OR REPLACE TEMP TABLE {_quote_ident(work_table)} AS
            SELECT
                r._source_row_num,
                {', '.join('r.' + _quote_ident(c) for c in header)},
                { _fingerprint_expr_aliased(header, 'r') } AS _fp,
                CASE
                    WHEN r.{pid_col} IS NULL OR TRIM(r.{pid_col}) = '' THEN 'MISSING_PATIENT_ID'
                    WHEN p."Id" IS NULL THEN 'UNKNOWN_PATIENT_REFERENCE'
                    WHEN row_number() OVER (
                        PARTITION BY {', '.join('r.' + _quote_ident(c) for c in header)}
                        ORDER BY r._source_row_num
                    ) > 1
                        THEN 'EXACT_DUPLICATE_ROW'
                    ELSE NULL
                END AS _reject_reason
            FROM {_quote_ident(raw_table)} r
            LEFT JOIN (SELECT DISTINCT "Id" FROM stg_patients) p
                ON r.{pid_col} = p."Id"
            """
        )

    # Log every rejected row safely (zero raw PII / original IDs in details).
    reason_details = {
        "MISSING_PATIENT_ID": f"Blank required identifier column {schema.patient_id_column}",
        "DUPLICATE_PATIENT_ID": "Duplicate patient Id; first occurrence retained",
        "UNKNOWN_PATIENT_REFERENCE": "PATIENT value not found in accepted patients.Id",
        "EXACT_DUPLICATE_ROW": "Exact duplicate across all columns; first occurrence retained",
    }
    con.execute(
        f"""
        INSERT INTO ingestion_rejections
            (table_name, source_row_num, rejection_reason, record_fingerprint, details)
        SELECT
            ?,
            _source_row_num,
            _reject_reason,
            _fp,
            CASE _reject_reason
                WHEN 'MISSING_PATIENT_ID' THEN ?
                WHEN 'DUPLICATE_PATIENT_ID' THEN ?
                WHEN 'UNKNOWN_PATIENT_REFERENCE' THEN ?
                WHEN 'EXACT_DUPLICATE_ROW' THEN ?
                ELSE 'Rejected during Phase 1 ingestion'
            END
        FROM {_quote_ident(work_table)}
        WHERE _reject_reason IS NOT NULL
        """,
        [
            schema.table_name,
            reason_details["MISSING_PATIENT_ID"],
            reason_details["DUPLICATE_PATIENT_ID"],
            reason_details["UNKNOWN_PATIENT_REFERENCE"],
            reason_details["EXACT_DUPLICATE_ROW"],
        ],
    )

    # Materialize accepted rows verbatim (all VARCHAR, preserving raw values for Phase 2).
    con.execute(
        f"""
        CREATE TABLE {_quote_ident(staging_table)} AS
        SELECT _source_row_num, {quoted_cols}
        FROM {_quote_ident(work_table)}
        WHERE _reject_reason IS NULL
        ORDER BY _source_row_num
        """
    )

    # Clean up temporary working tables.
    con.execute(f"DROP TABLE IF EXISTS {_quote_ident(work_table)}")
    con.execute(f"DROP TABLE IF EXISTS {_quote_ident(raw_table)}")

    rows_accepted = int(con.execute(f"SELECT COUNT(*) FROM {_quote_ident(staging_table)}").fetchone()[0])

    reason_counts = dict(
        con.execute(
            """
            SELECT rejection_reason, COUNT(*)
            FROM ingestion_rejections
            WHERE table_name = ?
            GROUP BY rejection_reason
            """,
            [schema.table_name],
        ).fetchall()
    )
    rows_rejected = int(sum(reason_counts.values()))
    conservation_ok = rows_read == (rows_accepted + rows_rejected)
    if not conservation_ok:
        raise RuntimeError(
            f"Row conservation invariant failed for {schema.filename}: "
            f"read={rows_read}, accepted={rows_accepted}, rejected={rows_rejected}"
        )

    anomaly_counts = _record_non_destructive_anomalies(con, schema, staging_table, header)

    stats = TableIngestionStats(
        table_name=schema.table_name,
        filename=schema.filename,
        schema_valid=True,
        actual_columns=header,
        missing_columns=missing_cols,
        extra_columns=extra_cols,
        rows_read=rows_read,
        rows_accepted=rows_accepted,
        rows_rejected=rows_rejected,
        malformed_rows=int(reason_counts.get("MALFORMED_ROW", 0)),
        missing_patient_id_rows=int(reason_counts.get("MISSING_PATIENT_ID", 0)),
        duplicate_patient_id_rows=int(reason_counts.get("DUPLICATE_PATIENT_ID", 0)),
        unknown_patient_rows=int(reason_counts.get("UNKNOWN_PATIENT_REFERENCE", 0)),
        exact_duplicates_removed=int(reason_counts.get("EXACT_DUPLICATE_ROW", 0)),
        conservation_check_passed=conservation_ok,
        blank_value_counts=blank_counts,
        literal_null_counts=literal_null_counts,
        anomaly_counts=anomaly_counts,
    )

    con.execute(
        """
        INSERT INTO ingestion_summary VALUES (
            ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
        )
        """,
        [
            stats.table_name,
            stats.filename,
            stats.schema_valid,
            stats.rows_read,
            stats.rows_accepted,
            stats.rows_rejected,
            stats.malformed_rows,
            stats.missing_patient_id_rows,
            stats.duplicate_patient_id_rows,
            stats.unknown_patient_rows,
            stats.exact_duplicates_removed,
            stats.conservation_check_passed,
            json.dumps(stats.missing_columns),
            json.dumps(stats.extra_columns),
            json.dumps(stats.blank_value_counts),
            json.dumps(stats.literal_null_counts),
            json.dumps(stats.anomaly_counts),
        ],
    )

    return stats


def _fingerprint_expr_aliased(columns: list[str], alias: str) -> str:
    """Build aliased DuckDB SQL expression returning a 16-char SHA-256 fingerprint."""
    quoted = [f"COALESCE({alias}.{_quote_ident(c)}, '<NULL>')" for c in columns]
    return f"LEFT(sha256(concat_ws('|', {', '.join(quoted)})), 16)"


def run_ingestion(
    input_dir: Path,
    db_path: Path,
    report_path: Path | None = None,
) -> IngestionReport:
    """Execute Phase 1 ingestion across all four clinical CSV files into DuckDB.

    Args:
        input_dir: Folder containing patients.csv, conditions.csv, medications.csv, observations.csv.
        db_path: Destination DuckDB staging database file (rebuilt cleanly on each run).
        report_path: Optional path to write the JSON ingestion statistics report.

    Returns:
        IngestionReport containing safe aggregate metrics and validation results.
    """
    input_dir = Path(input_dir)
    db_path = Path(db_path)

    if not input_dir.exists() or not input_dir.is_dir():
        raise SchemaValidationError(f"Input directory does not exist or is not a directory: {input_dir}")

    # Validate all four schemas upfront before creating/overwriting the DuckDB store.
    for schema in TABLE_SCHEMAS:
        _read_and_validate_header(input_dir / schema.filename, schema)

    started_at = datetime.now(timezone.utc)
    t0 = time.perf_counter()

    db_path.parent.mkdir(parents=True, exist_ok=True)
    if db_path.exists():
        db_path.unlink()

    con = duckdb.connect(str(db_path))
    try:
        _init_metadata_tables(con)
        table_stats: list[TableIngestionStats] = []
        # TABLE_SCHEMAS places patients first so stg_patients exists before FK checks.
        for schema in TABLE_SCHEMAS:
            stats = _ingest_single_table(con, input_dir, schema)
            table_stats.append(stats)
    finally:
        con.close()

    finished_at = datetime.now(timezone.utc)
    duration_seconds = round(time.perf_counter() - t0, 3)

    total_read = sum(t.rows_read for t in table_stats)
    total_accepted = sum(t.rows_accepted for t in table_stats)
    total_rejected = sum(t.rows_rejected for t in table_stats)
    all_ok = all(t.conservation_check_passed for t in table_stats)

    report = IngestionReport(
        pipeline_version=__version__,
        pipeline_stage="phase_1_ingestion",
        status="SUCCESS" if all_ok else "FAILED",
        input_dir_name=input_dir.name,
        started_at_utc=started_at.isoformat(),
        finished_at_utc=finished_at.isoformat(),
        duration_seconds=duration_seconds,
        total_rows_read=total_read,
        total_rows_accepted=total_accepted,
        total_rows_rejected=total_rejected,
        all_conservation_checks_passed=all_ok,
        tables=table_stats,
    )

    if report_path is not None:
        report_path = Path(report_path)
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(json.dumps(report.to_dict(), indent=2), encoding="utf-8")

    return report
