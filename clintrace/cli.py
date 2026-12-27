"""Command-line interface for ClinTrace (Phase 1: ingestion subcommand)."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from clintrace.config import DEFAULT_INGESTION_REPORT_PATH, DEFAULT_STAGING_DB_PATH
from clintrace.ingestion import SchemaValidationError, run_ingestion


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="clintrace",
        description="ClinTrace — Privacy-first Clinical Data Engineering Platform",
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
    return parser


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

    return 1


if __name__ == "__main__":
    raise SystemExit(main())

