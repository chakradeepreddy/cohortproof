"""Configuration constants and verified CSV schema definitions for CohortProof."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_OUTPUT_DIR = PROJECT_ROOT / "outputs"
DEFAULT_STAGING_DB_PATH = DEFAULT_OUTPUT_DIR / "clintrace_staging.duckdb"
DEFAULT_INGESTION_REPORT_PATH = DEFAULT_OUTPUT_DIR / "ingestion_report.json"

# Sentinel passed to DuckDB read_csv(nullstr=...) so Phase 1 preserves raw "" and
# literal "null" strings untouched until Phase 2 normalization.
NO_NULL_SENTINEL = "__CLINTRACE_NO_NULL_SENTINEL__"

# Minimum cohort threshold (documented here; enforced in Phase 5 API / Phase 8 UI).
MIN_COHORT_SIZE = 10


@dataclass(frozen=True)
class TableSchema:
    """Expected input CSV schema and staging table configuration."""

    table_name: str
    filename: str
    required_columns: tuple[str, ...]
    patient_id_column: str
    is_patient_master: bool = False


# Schemas verified directly against the actual Phase 0 CSV headers.
TABLE_SCHEMAS: tuple[TableSchema, ...] = (
    TableSchema(
        table_name="patients",
        filename="patients.csv",
        required_columns=(
            "Id",
            "BIRTHDATE",
            "DEATHDATE",
            "SSN",
            "DRIVERS",
            "PASSPORT",
            "PREFIX",
            "FIRST",
            "LAST",
            "SUFFIX",
            "MAIDEN",
            "MARITAL",
            "RACE",
            "ETHNICITY",
            "GENDER",
            "BIRTHPLACE",
            "ADDRESS",
            "CITY",
            "STATE",
            "COUNTY",
            "ZIP",
            "LAT",
            "LON",
            "HEALTHCARE_EXPENSES",
            "HEALTHCARE_COVERAGE",
        ),
        patient_id_column="Id",
        is_patient_master=True,
    ),
    TableSchema(
        table_name="conditions",
        filename="conditions.csv",
        required_columns=(
            "START",
            "STOP",
            "PATIENT",
            "ENCOUNTER",
            "CODE",
            "DESCRIPTION",
        ),
        patient_id_column="PATIENT",
    ),
    TableSchema(
        table_name="medications",
        filename="medications.csv",
        required_columns=(
            "START",
            "STOP",
            "PATIENT",
            "PAYER",
            "ENCOUNTER",
            "CODE",
            "DESCRIPTION",
            "BASE_COST",
            "PAYER_COVERAGE",
            "DISPENSES",
            "TOTALCOST",
            "REASONCODE",
            "REASONDESCRIPTION",
        ),
        patient_id_column="PATIENT",
    ),
    TableSchema(
        table_name="observations",
        filename="observations.csv",
        required_columns=(
            "DATE",
            "PATIENT",
            "ENCOUNTER",
            "CODE",
            "DESCRIPTION",
            "VALUE",
            "UNITS",
            "TYPE",
        ),
        patient_id_column="PATIENT",
    ),
)

TABLE_SCHEMA_MAP: dict[str, TableSchema] = {s.table_name: s for s in TABLE_SCHEMAS}

