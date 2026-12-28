"""Phase 7 Bonus: Deterministic calendar date-shift invariance harness.

Applies the same integer calendar-day offset to every applicable date column for a
patient across all four clinical CSVs (`patients.csv`, `conditions.csv`,
`medications.csv`, `observations.csv`), preserving:
- relative temporal ordering within each patient,
- literal calendar-date semantics (NO timezone conversions),
- exact timestamp suffixes (e.g. `T18:30:00Z`),
- blank optional dates verbatim,
- all non-date values verbatim.

Safety guarantees:
- Rejects `output_dir` whenever it already exists (empty, non-empty, or file).
- Writes all four CSVs into a temporary sibling directory and promotes via a
  single directory rename (`tmp_dir.rename(output_dir)`), cleaning up on any error.
- Reuses `TABLE_SCHEMAS` to validate required columns, exact row column counts,
  non-empty patient identifiers, and child-table patient references in all modes.
- Rejects invalid offsets (non-int, bool) and out-of-range Gregorian dates.
- Never writes patient IDs, pseudonyms, names, or raw rows into reports or errors.

Known mathematical limitation (documented honestly):
- Calendar-day shifting preserves date ordering (`<`, `==`, `>`) strictly for ALL
  valid offsets. Exact completed-year age (`>= 18`) is NOT universally invariant
  under arbitrary non-4-year-cycle day shifts when a patient sits right on a
  leap-day/year-span birthday boundary (see `test_documented_leap_day_age_boundary_edge_case`).
"""

from __future__ import annotations

import csv
import datetime as dt
import hashlib
import re
import shutil
import tempfile
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from clintrace.config import TABLE_SCHEMAS
from clintrace.normalization import ISO_DATE_OR_TS_REGEX

_ISO_DATE_OR_TS_RE = re.compile(ISO_DATE_OR_TS_REGEX)

# Verified applicable date columns per source CSV file.
DATE_COLUMNS_BY_TABLE: dict[str, tuple[str, ...]] = {
    "patients": ("BIRTHDATE", "DEATHDATE"),
    "conditions": ("START", "STOP"),
    "medications": ("START", "STOP"),
    "observations": ("DATE",),
}


class DateShiftError(ValueError):
    """Raised when date-shift inputs, schemas, rows, offsets, or resulting dates are invalid."""


@dataclass
class DateShiftReport:
    """PII-free summary report of a deterministic date-shift transformation."""

    patients_shifted: int
    min_offset_days: int
    max_offset_days: int
    zero_shift_patients: int
    seed: str | None
    uniform_offset_days: int | None
    rows_processed_by_table: dict[str, int] = field(default_factory=dict)
    date_values_shifted_by_table: dict[str, int] = field(default_factory=dict)
    blank_dates_preserved_by_table: dict[str, int] = field(default_factory=dict)
    timestamp_suffixes_preserved: int = 0
    date_columns_shifted: dict[str, list[str]] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _validate_int_offset(value: Any, label: str = "offset_days") -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise DateShiftError(f"{label} must be an integer (got {type(value).__name__}).")
    return value


def shift_iso_date_value(raw_value: str, offset_days: int) -> tuple[str, bool]:
    """Shift a literal ISO-8601 date or timestamp string by `offset_days` calendar days.

    Returns `(shifted_value, had_timestamp_suffix)`.
    Blank / whitespace-only strings are returned verbatim.
    Raises `DateShiftError` for invalid dates, invalid offsets, or Gregorian overflow.
    """
    _validate_int_offset(offset_days)
    if raw_value == "" or raw_value.strip() == "":
        return raw_value, False

    if not _ISO_DATE_OR_TS_RE.match(raw_value):
        raise DateShiftError("Encountered invalid date/timestamp format during date shifting.")

    date_part = raw_value[:10]
    suffix = raw_value[10:]
    try:
        parsed_date = dt.date.fromisoformat(date_part)
    except ValueError as exc:
        raise DateShiftError("Encountered impossible Gregorian calendar date during date shifting.") from exc

    try:
        shifted_date = parsed_date + dt.timedelta(days=offset_days)
    except OverflowError as exc:
        raise DateShiftError("Resulting shifted date falls outside valid Gregorian calendar range.") from exc

    return shifted_date.isoformat() + suffix, bool(suffix)


def compute_patient_offset(
    patient_id: str,
    *,
    min_days: int,
    max_days: int,
    seed: str,
) -> int:
    """Deterministically map a patient ID + seed to an integer day offset in [min_days, max_days]."""
    min_days = _validate_int_offset(min_days, "min_days")
    max_days = _validate_int_offset(max_days, "max_days")
    if min_days > max_days:
        raise DateShiftError("min_days must be less than or equal to max_days.")
    span = max_days - min_days + 1
    digest = hashlib.sha256(f"{seed}|{patient_id}".encode("utf-8")).digest()
    bucket = int.from_bytes(digest[:8], byteorder="big", signed=False) % span
    return min_days + bucket


def shift_dataset_csvs(
    input_dir: Path,
    output_dir: Path,
    *,
    uniform_offset_days: int | None = None,
    patient_offsets: dict[str, int] | None = None,
    min_days: int = -365,
    max_days: int = 365,
    seed: str = "clintrace-date-shift-v1",
) -> DateShiftReport:
    """Create a separately date-shifted copy of all four clinical CSV files atomically.

    Offset precedence:
      1. `uniform_offset_days` (applies the same offset to every patient), else
      2. `patient_offsets` (explicit per-patient map matching `patients.csv` exactly), else
      3. deterministic SHA-256 offset in `[min_days, max_days]` seeded by `seed`.
    """
    input_dir = Path(input_dir)
    output_dir = Path(output_dir)

    if not input_dir.exists() or not input_dir.is_dir():
        raise DateShiftError("Input dataset directory does not exist.")

    resolved_input = input_dir.resolve()
    resolved_output = output_dir.resolve()
    if resolved_output == resolved_input or resolved_output.is_relative_to(resolved_input):
        raise DateShiftError(
            "output_dir must be distinct from and outside input_dir to protect source CSVs."
        )

    # Reject output_dir whenever it already exists (empty, non-empty, or file)
    # so final promotion is a single atomic directory rename with zero overwrite risk.
    if output_dir.exists():
        raise DateShiftError(
            "output_dir already exists; refusing to overwrite or promote into an existing path."
        )

    modes_set = sum(v is not None for v in (uniform_offset_days, patient_offsets))
    if modes_set > 1:
        raise DateShiftError("Specify at most one of uniform_offset_days or patient_offsets.")

    if uniform_offset_days is not None:
        _validate_int_offset(uniform_offset_days, "uniform_offset_days")
    if patient_offsets is not None:
        for pid, off in patient_offsets.items():
            if not isinstance(pid, str) or pid.strip() == "":
                raise DateShiftError("patient_offsets contains an empty patient key.")
            _validate_int_offset(off, "patient_offset")

    # Validate all required files exist before creating temporary staging.
    for schema in TABLE_SCHEMAS:
        src = input_dir / schema.filename
        if not src.exists() or not src.is_file():
            raise DateShiftError(f"Required input CSV missing: {schema.filename}")

    output_dir.parent.mkdir(parents=True, exist_ok=True)
    tmp_dir = Path(tempfile.mkdtemp(prefix=".clintrace_shift_tmp_", dir=str(output_dir.parent)))

    offset_map: dict[str, int] = {}
    known_patient_ids: set[str] = set()
    rows_processed: dict[str, int] = {}
    values_shifted: dict[str, int] = {}
    blanks_preserved: dict[str, int] = {}
    ts_suffix_count = 0

    try:
        # TABLE_SCHEMAS orders patients.csv first so known_patient_ids is complete before child CSVs.
        for schema in TABLE_SCHEMAS:
            src_path = input_dir / schema.filename
            dst_path = tmp_dir / schema.filename
            date_cols = DATE_COLUMNS_BY_TABLE[schema.table_name]

            t_rows = 0
            t_shifted = 0
            t_blanks = 0

            with (
                src_path.open("r", encoding="utf-8-sig", newline="") as src_f,
                dst_path.open("w", encoding="utf-8", newline="") as dst_f,
            ):
                reader = csv.reader(src_f)
                writer = csv.writer(dst_f)
                try:
                    header = next(reader)
                except StopIteration as exc:
                    raise DateShiftError(f"CSV file is empty: {schema.filename}") from exc

                if len(header) != len(set(header)):
                    raise DateShiftError(f"Duplicate column names in header of {schema.filename}")

                missing_required = [c for c in schema.required_columns if c not in header]
                if missing_required:
                    raise DateShiftError(
                        f"Missing required columns in {schema.filename}: {missing_required}"
                    )

                col_idx = {name: i for i, name in enumerate(header)}
                expected_col_count = len(header)
                pid_i = col_idx[schema.patient_id_column]
                date_indices = [col_idx[dc] for dc in date_cols]
                writer.writerow(header)

                for row_num, row in enumerate(reader, start=1):
                    t_rows += 1
                    if len(row) != expected_col_count:
                        raise DateShiftError(
                            f"Malformed row in {schema.filename} at data row {row_num}: "
                            f"expected {expected_col_count} columns, found {len(row)}."
                        )

                    pid = row[pid_i]
                    if pid == "" or pid.strip() == "":
                        raise DateShiftError(
                            f"Empty patient identifier in {schema.filename} at data row {row_num}."
                        )

                    if schema.is_patient_master:
                        known_patient_ids.add(pid)
                        if pid not in offset_map:
                            if uniform_offset_days is not None:
                                offset_map[pid] = uniform_offset_days
                            elif patient_offsets is not None:
                                if pid not in patient_offsets:
                                    raise DateShiftError(
                                        "patient_offsets is missing offset mappings for one or more patients."
                                    )
                                offset_map[pid] = patient_offsets[pid]
                            else:
                                offset_map[pid] = compute_patient_offset(
                                    pid, min_days=min_days, max_days=max_days, seed=seed
                                )
                    else:
                        if pid not in known_patient_ids:
                            raise DateShiftError(
                                f"Unknown patient reference in {schema.filename} at data row {row_num}."
                            )

                    off = offset_map[pid]
                    out_row = list(row)
                    for di in date_indices:
                        raw_dt = out_row[di]
                        if raw_dt == "" or raw_dt.strip() == "":
                            t_blanks += 1
                        else:
                            shifted_dt, had_ts = shift_iso_date_value(raw_dt, off)
                            out_row[di] = shifted_dt
                            t_shifted += 1
                            if had_ts:
                                ts_suffix_count += 1
                    writer.writerow(out_row)

            # After scanning patients.csv, reject unknown keys in explicit patient_offsets.
            if schema.is_patient_master and patient_offsets is not None:
                unknown_ids = set(patient_offsets.keys()) - known_patient_ids
                if unknown_ids:
                    raise DateShiftError(
                        "patient_offsets contains unknown patient identifiers not present in patients.csv."
                    )

            rows_processed[schema.table_name] = t_rows
            values_shifted[schema.table_name] = t_shifted
            blanks_preserved[schema.table_name] = t_blanks

        # Single atomic directory rename onto guaranteed non-existent target path.
        tmp_dir.rename(output_dir)
    except Exception:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        raise

    used_offsets = list(offset_map.values())
    return DateShiftReport(
        patients_shifted=len(offset_map),
        min_offset_days=min(used_offsets) if used_offsets else 0,
        max_offset_days=max(used_offsets) if used_offsets else 0,
        zero_shift_patients=sum(1 for v in used_offsets if v == 0),
        seed=seed if (uniform_offset_days is None and patient_offsets is None) else None,
        uniform_offset_days=uniform_offset_days,
        rows_processed_by_table=rows_processed,
        date_values_shifted_by_table=values_shifted,
        blank_dates_preserved_by_table=blanks_preserved,
        timestamp_suffixes_preserved=ts_suffix_count,
        date_columns_shifted={k: list(v) for k, v in DATE_COLUMNS_BY_TABLE.items()},
    )
