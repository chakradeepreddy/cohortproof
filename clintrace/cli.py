"""Command-line interface for CohortProof (formerly ClinTrace; package `clintrace`)."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from clintrace.config import DEFAULT_INGESTION_REPORT_PATH, DEFAULT_OUTPUT_DIR, DEFAULT_STAGING_DB_PATH, TABLE_SCHEMAS
from clintrace.ingestion import SchemaValidationError, run_ingestion
from clintrace.normalization import run_normalization
from clintrace.privacy import (
    DEFAULT_CLEAN_DB_PATH,
    DEFAULT_KEY_PATH,
    DEFAULT_PRIVACY_REPORT_PATH,
    run_privacy_engine,
)
from clintrace.provenance import DEFAULT_PROVENANCE_LEDGER_PATH, build_provenance_ledger
from clintrace.research import DEFAULT_RESEARCH_REPORT_PATH, run_research_query

DEFAULT_NORMALIZATION_REPORT_PATH = DEFAULT_OUTPUT_DIR / "normalization_report.json"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="clintrace",
        description="CohortProof — Privacy-first clinical data engineering, provenance, data quality, and research intelligence platform",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    ingest_cmd = subparsers.add_parser(
        "ingest",
        help="Phase 1: Validate and load four clinical CSV files into DuckDB staging.",
    )
    ingest_cmd.add_argument(
        "--input-dir",
        type=Path,
        required=True,
        help="Directory containing patients.csv, conditions.csv, medications.csv, observations.csv.",
    )
    ingest_cmd.add_argument(
        "--db-path",
        type=Path,
        default=DEFAULT_STAGING_DB_PATH,
        help="Output path for the restricted DuckDB staging database.",
    )
    ingest_cmd.add_argument(
        "--report-path",
        type=Path,
        default=DEFAULT_INGESTION_REPORT_PATH,
        help="Output path for the JSON ingestion statistics report.",
    )

    norm_cmd = subparsers.add_parser(
        "normalize",
        help="Phase 2: Normalize staged VARCHAR tables into clean norm_* tables.",
    )
    norm_cmd.add_argument(
        "--db-path",
        type=Path,
        default=DEFAULT_STAGING_DB_PATH,
        help="Path to the DuckDB database containing Phase 1 stg_* tables.",
    )
    norm_cmd.add_argument(
        "--report-path",
        type=Path,
        default=DEFAULT_NORMALIZATION_REPORT_PATH,
        help="Output path for the JSON normalization audit report.",
    )

    priv_cmd = subparsers.add_parser(
        "privatize",
        help="Phase 3: Transform restricted norm_* tables into minimized pseudonymized clean DB.",
    )
    priv_cmd.add_argument(
        "--staging-db-path",
        type=Path,
        default=DEFAULT_STAGING_DB_PATH,
        help="Path to the restricted staging DuckDB database (opened read-only).",
    )
    priv_cmd.add_argument(
        "--clean-db-path",
        type=Path,
        default=DEFAULT_CLEAN_DB_PATH,
        help="Output path for the minimized pseudonymized clean DuckDB database.",
    )
    priv_cmd.add_argument(
        "--key-path",
        type=Path,
        default=DEFAULT_KEY_PATH,
        help="Path to the local HMAC-SHA256 secret key (generated if missing; ignored by Git).",
    )
    priv_cmd.add_argument(
        "--report-path",
        type=Path,
        default=DEFAULT_PRIVACY_REPORT_PATH,
        help="Output path for the PII-free JSON privacy report.",
    )

    research_cmd = subparsers.add_parser(
        "research",
        help="Phase 4: Execute and independently verify the official research query on clean DB.",
    )
    research_cmd.add_argument(
        "--db-path",
        type=Path,
        default=DEFAULT_CLEAN_DB_PATH,
        help="Path to the minimized pseudonymized clean DuckDB database (opened read-only).",
    )
    research_cmd.add_argument(
        "--report-path",
        type=Path,
        default=DEFAULT_RESEARCH_REPORT_PATH,
        help="Output path for the PII-free JSON research report.",
    )

    serve_cmd = subparsers.add_parser(
        "serve",
        help="Phase 5: Start the privacy-preserving aggregate-only FastAPI server.",
    )
    serve_cmd.add_argument(
        "--db-path",
        type=Path,
        default=DEFAULT_CLEAN_DB_PATH,
        help="Path to the minimized pseudonymized clean DuckDB database.",
    )
    serve_cmd.add_argument(
        "--host",
        type=str,
        default="127.0.0.1",
        help="Host interface to bind.",
    )
    serve_cmd.add_argument(
        "--port",
        type=int,
        default=8000,
        help="Port to bind.",
    )

    prov_cmd = subparsers.add_parser(
        "provenance",
        help="Phase 8: Build the privacy-safe Data Provenance & Quality Ledger JSON.",
    )
    prov_cmd.add_argument(
        "--input-dir",
        type=Path,
        default=None,
        help="Optional directory of the four source CSVs for SHA-256 dataset fingerprinting.",
    )
    prov_cmd.add_argument(
        "--outputs-dir",
        type=Path,
        default=DEFAULT_OUTPUT_DIR,
        help="Directory containing stage JSON reports.",
    )
    prov_cmd.add_argument(
        "--clean-db-path",
        type=Path,
        default=DEFAULT_CLEAN_DB_PATH,
        help="Optional path to clintrace_clean.duckdb for output artifact fingerprinting.",
    )
    prov_cmd.add_argument(
        "--ledger-path",
        type=Path,
        default=DEFAULT_PROVENANCE_LEDGER_PATH,
        help="Output path for the provenance ledger JSON file.",
    )

    run_cmd = subparsers.add_parser(
        "run",
        help="Run the complete 5-stage pipeline (ingest -> normalize -> privatize -> research -> provenance).",
    )
    run_cmd.add_argument(
        "--input-dir",
        type=Path,
        required=True,
        help="Directory containing patients.csv, conditions.csv, medications.csv, observations.csv.",
    )
    run_cmd.add_argument(
        "--outputs-dir",
        type=Path,
        default=DEFAULT_OUTPUT_DIR,
        help="New output directory for databases, reports, and provenance ledger (must not already exist).",
    )
    run_cmd.add_argument(
        "--key-path",
        type=Path,
        default=DEFAULT_KEY_PATH,
        help="Path to the local HMAC-SHA256 secret key (generated if missing; ignored by Git).",
    )
    return parser


def _run_full_pipeline_command(
    *,
    input_dir: Path,
    outputs_dir: Path,
    key_path: Path,
) -> int:
    """Orchestrate all five existing pipeline stages with fail-fast, non-overwrite guarantees."""
    if not input_dir.exists() or not input_dir.is_dir():
        print("[ERROR] Input directory does not exist or is not a directory.", file=sys.stderr)
        return 2

    missing_csvs = [
        schema.filename
        for schema in TABLE_SCHEMAS
        if not (input_dir / schema.filename).exists() or not (input_dir / schema.filename).is_file()
    ]
    if missing_csvs:
        print(
            f"[ERROR] Input directory is missing required CSV file(s): {', '.join(missing_csvs)}",
            file=sys.stderr,
        )
        return 2

    resolved_input = input_dir.resolve()
    resolved_outputs = outputs_dir.resolve()
    if resolved_outputs == resolved_input or resolved_outputs.is_relative_to(resolved_input):
        print(
            "[ERROR] Output directory must be distinct from and outside the input directory.",
            file=sys.stderr,
        )
        return 2

    if outputs_dir.is_symlink() or outputs_dir.exists():
        print(
            "[ERROR] Output directory already exists. Refusing to overwrite existing data; choose a new --outputs-dir.",
            file=sys.stderr,
        )
        return 2

    resolved_key = key_path.resolve()
    if resolved_key.is_relative_to(resolved_outputs) or resolved_key.is_relative_to(resolved_input):
        print(
            "[ERROR] --key-path must be stored outside both --input-dir and --outputs-dir.",
            file=sys.stderr,
        )
        return 2

    try:
        outputs_dir.mkdir(parents=True, exist_ok=False)
    except OSError as exc:
        print(f"[ERROR] Could not create output directory: {exc}", file=sys.stderr)
        return 1

    staging_db = outputs_dir / "clintrace_staging.duckdb"
    ingestion_report_path = outputs_dir / "ingestion_report.json"
    normalization_report_path = outputs_dir / "normalization_report.json"
    clean_db = outputs_dir / "clintrace_clean.duckdb"
    privacy_report_path = outputs_dir / "privacy_report.json"
    research_report_path = outputs_dir / "research_report.json"
    ledger_path = outputs_dir / "provenance_ledger.json"

    # Stage 1 — Ingestion
    try:
        ing_report = run_ingestion(
            input_dir=input_dir,
            db_path=staging_db,
            report_path=ingestion_report_path,
        )
    except SchemaValidationError as exc:
        print(
            f"[ERROR] Stage 1 (ingest) schema validation failed: {exc}\n"
            f"[ERROR] Pipeline run did not complete. Partial artifacts (if any) were preserved in: {outputs_dir}",
            file=sys.stderr,
        )
        return 2
    except Exception as exc:
        print(
            f"[ERROR] Stage 1 (ingest) failed: {exc}\n"
            f"[ERROR] Pipeline run did not complete. Partial artifacts (if any) were preserved in: {outputs_dir}",
            file=sys.stderr,
        )
        return 1
    if ing_report.status != "SUCCESS":
        print(
            f"[ERROR] Stage 1 (ingest) ended with status: {ing_report.status}\n"
            f"[ERROR] Pipeline run did not complete. Partial artifacts (if any) were preserved in: {outputs_dir}",
            file=sys.stderr,
        )
        return 1
    print(
        f"[1/5] Ingestion: {ing_report.status} "
        f"(read={ing_report.total_rows_read:,}, accepted={ing_report.total_rows_accepted:,}, "
        f"rejected={ing_report.total_rows_rejected:,})"
    )

    # Stage 2 — Normalization
    try:
        norm_report = run_normalization(
            db_path=staging_db,
            report_path=normalization_report_path,
        )
    except Exception as exc:
        print(
            f"[ERROR] Stage 2 (normalize) failed: {exc}\n"
            f"[ERROR] Pipeline run did not complete. Partial artifacts (if any) were preserved in: {outputs_dir}",
            file=sys.stderr,
        )
        return 1
    if norm_report.status != "SUCCESS":
        print(
            f"[ERROR] Stage 2 (normalize) ended with status: {norm_report.status}\n"
            f"[ERROR] Pipeline run did not complete. Partial artifacts (if any) were preserved in: {outputs_dir}",
            file=sys.stderr,
        )
        return 1
    print(
        f"[2/5] Normalization: {norm_report.status} "
        f"(in={norm_report.total_rows_in:,}, out={norm_report.total_rows_out:,}, "
        f"rejected={norm_report.total_rows_rejected:,})"
    )

    # Stage 3 — Privacy Engine (preserves existing HMAC key handling; never prints secrets)
    try:
        priv_report = run_privacy_engine(
            staging_db_path=staging_db,
            clean_db_path=clean_db,
            key_path=key_path,
            report_path=privacy_report_path,
        )
    except Exception as exc:
        print(
            f"[ERROR] Stage 3 (privatize) failed: {exc}\n"
            f"[ERROR] Pipeline run did not complete. Partial artifacts (if any) were preserved in: {outputs_dir}",
            file=sys.stderr,
        )
        return 1
    if priv_report.status != "SUCCESS":
        print(
            f"[ERROR] Stage 3 (privatize) ended with status: {priv_report.status}\n"
            f"[ERROR] Pipeline run did not complete. Partial artifacts (if any) were preserved in: {outputs_dir}",
            file=sys.stderr,
        )
        return 1
    print(
        f"[3/5] Privacy Engine: {priv_report.status} "
        f"(patients_pseudonymized={priv_report.patients_pseudonymized:,}, is_anonymized=False)"
    )

    # Stage 4 — Research Query & Independent Verification
    try:
        res_report = run_research_query(
            db_path=clean_db,
            report_path=research_report_path,
        )
    except Exception as exc:
        print(
            f"[ERROR] Stage 4 (research) failed: {exc}\n"
            f"[ERROR] Pipeline run did not complete. Partial artifacts (if any) were preserved in: {outputs_dir}",
            file=sys.stderr,
        )
        return 1
    if res_report.validation_status != "PASSED" or not res_report.verification_agreed:
        print(
            f"[ERROR] Stage 4 (research) validation failed "
            f"(status={res_report.validation_status}, agreed={res_report.verification_agreed})\n"
            f"[ERROR] Pipeline run did not complete. Partial artifacts (if any) were preserved in: {outputs_dir}",
            file=sys.stderr,
        )
        return 1
    print(
        f"[4/5] Research Query: {res_report.validation_status} "
        f"(qualifying={res_report.qualifying_patient_count}, agreed={res_report.verification_agreed})"
    )

    # Stage 5 — Data Provenance & Quality Ledger
    try:
        ledger = build_provenance_ledger(
            outputs_dir=outputs_dir,
            input_dir=input_dir,
            clean_db_path=clean_db,
            ledger_path=ledger_path,
        )
    except Exception as exc:
        print(
            f"[ERROR] Stage 5 (provenance) failed: {exc}\n"
            f"[ERROR] Pipeline run did not complete. Partial artifacts (if any) were preserved in: {outputs_dir}",
            file=sys.stderr,
        )
        return 1
    integrity = ledger["pipeline_integrity"]
    overall_status = integrity["overall_status"]
    print(
        f"[5/5] Provenance Ledger: {overall_status} "
        f"(schema v{integrity['ledger_schema_version']})"
    )
    if overall_status == "SUCCESS":
        print(f"Pipeline outputs written to: {outputs_dir}")
        return 0
    print(
        f"[ERROR] Pipeline run did not complete cleanly (status={overall_status}). "
        f"Partial artifacts were preserved in: {outputs_dir}",
        file=sys.stderr,
    )
    if overall_status == "PARTIAL":
        return 2
    return 1


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "ingest":
        try:
            report = run_ingestion(
                input_dir=args.input_dir,
                db_path=args.db_path,
                report_path=args.report_path,
            )
        except SchemaValidationError as exc:
            print(f"[ERROR] Schema validation failed: {exc}", file=sys.stderr)
            return 2
        except Exception as exc:
            print(f"[ERROR] Ingestion failed: {exc}", file=sys.stderr)
            return 1

        print(f"Ingestion status: {report.status} ({report.duration_seconds:.2f}s)")
        print(
            f"Totals: read={report.total_rows_read:,} | "
            f"accepted={report.total_rows_accepted:,} | "
            f"rejected={report.total_rows_rejected:,}"
        )
        for tbl in report.tables:
            print(
                f"  - {tbl.table_name:12s}: read={tbl.rows_read:,}, "
                f"accepted={tbl.rows_accepted:,}, rejected={tbl.rows_rejected:,}, "
                f"exact_dups={tbl.exact_duplicates_removed:,}, "
                f"malformed={tbl.malformed_rows:,}, "
                f"unknown_patient={tbl.unknown_patient_rows:,}, "
                f"anomalies={sum(tbl.anomaly_counts.values()):,}"
            )
        print(f"Report written to: {args.report_path}")
        return 0

    if args.command == "normalize":
        try:
            report = run_normalization(
                db_path=args.db_path,
                report_path=args.report_path,
            )
        except Exception as exc:
            print(f"[ERROR] Normalization failed: {exc}", file=sys.stderr)
            return 1

        print(f"Normalization status: {report.status} ({report.duration_seconds:.2f}s)")
        print(
            f"Totals: in={report.total_rows_in:,} | "
            f"out={report.total_rows_out:,} | "
            f"rejected={report.total_rows_rejected:,}"
        )
        for tbl in report.tables:
            print(
                f"  - {tbl.table_name:12s}: in={tbl.rows_in:,}, "
                f"out={tbl.rows_out:,}, rejected={tbl.rows_rejected:,}, "
                f"transforms={sum(tbl.transformation_counts.values()):,}"
            )
        print(f"Report written to: {args.report_path}")
        return 0

    if args.command == "privatize":
        try:
            report = run_privacy_engine(
                staging_db_path=args.staging_db_path,
                clean_db_path=args.clean_db_path,
                key_path=args.key_path,
                report_path=args.report_path,
            )
        except Exception as exc:
            print(f"[ERROR] Privacy engine failed: {exc}", file=sys.stderr)
            return 1

        print(f"Privacy engine status: {report.status} ({report.duration_seconds:.2f}s)")
        print(
            f"Patients pseudonymized={report.patients_pseudonymized:,} "
            f"(with_metformin_age={report.patients_with_derived_metformin_age:,}, "
            f"without={report.patients_without_metformin_age:,})"
        )
        print(
            f"Checks: ref_integrity={report.referential_integrity_passed} | "
            f"schema_leak_free={report.schema_leakage_passed} | "
            f"value_leak_free={report.value_leakage_passed} | "
            f"secret_leak_free={report.secret_leakage_passed} | "
            f"reproducible={report.reproducibility_check_passed}"
        )
        print(f"Clean DB written to: {args.clean_db_path}")
        print(f"Report written to: {args.report_path}")
        return 0

    if args.command == "research":
        try:
            report = run_research_query(
                db_path=args.db_path,
                report_path=args.report_path,
            )
        except Exception as exc:
            print(f"[ERROR] Research query failed: {exc}", file=sys.stderr)
            return 1

        print(f"Research query status: {report.validation_status}")
        print(f"Qualifying patient count: {report.qualifying_patient_count}")
        print(
            f"Verification: primary_sql={report.primary_sql_count} | "
            f"independent_python={report.independent_verification_count} | "
            f"agreed={report.verification_agreed}"
        )
        print(f"Report written to: {args.report_path}")
        return 0

    if args.command == "serve":
        import uvicorn

        from clintrace.api import create_app

        try:
            app = create_app(db_path=args.db_path)
        except Exception as exc:
            print(f"[ERROR] Cannot start API server: {exc}", file=sys.stderr)
            return 1

        uvicorn.run(app, host=args.host, port=args.port)
        return 0

    if args.command == "provenance":
        try:
            ledger = build_provenance_ledger(
                outputs_dir=args.outputs_dir,
                input_dir=args.input_dir,
                clean_db_path=args.clean_db_path,
                ledger_path=args.ledger_path,
            )
        except Exception as exc:
            print(f"[ERROR] Provenance ledger failed: {exc}", file=sys.stderr)
            return 1

        integrity = ledger["pipeline_integrity"]
        status = integrity["overall_status"]
        if status == "SUCCESS":
            print(f"Provenance ledger status: SUCCESS — complete provenance (schema v{integrity['ledger_schema_version']})")
        elif status == "PARTIAL":
            missing_parts = []
            if integrity["input_dataset_fingerprint_sha256"] is None:
                missing_parts.append("source_dataset_fingerprint")
            if not integrity["output_artifact_fingerprints_sha256"]:
                missing_parts.append("clean_db_fingerprint")
            print(
                f"Provenance ledger status: PARTIAL — missing {', '.join(missing_parts)} "
                f"(schema v{integrity['ledger_schema_version']})"
            )
        else:
            print(f"Provenance ledger status: FAILED (schema v{integrity['ledger_schema_version']})")
        print(f"Completed stages: {', '.join(integrity['completed_stages']) or 'none'}")
        if integrity["failed_stage"]:
            print(f"Failed stage: {integrity['failed_stage']} ({integrity['safe_error_category']})")
        elif integrity["safe_error_category"]:
            print(f"Reason: {integrity['safe_error_category']}")
        print(f"Ledger written to: {args.ledger_path}")
        if status == "SUCCESS":
            return 0
        if status == "PARTIAL":
            return 2
        return 1

    if args.command == "run":
        return _run_full_pipeline_command(
            input_dir=args.input_dir,
            outputs_dir=args.outputs_dir,
            key_path=args.key_path,
        )

    return 1


if __name__ == "__main__":
    raise SystemExit(main())

