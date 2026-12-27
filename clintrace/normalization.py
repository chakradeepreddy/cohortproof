"""Phase 2 Normalization Engine: clean calendar dates, generic drugs, lab units, and nulls.

Responsibilities (Phase 2 ONLY):
- Read Phase 1 staging tables (`stg_*`) WITHOUT modifying them.
- Standardize calendar dates to SQL `DATE` using literal `YYYY-MM-DD` extraction
  and strict Gregorian calendar validation (ZERO timezone conversion).
- Normalize medication descriptions to lowercase single-spaced text and map codes to
  generic drug names conservatively (flagging ambiguous brand-only packs instead of
  guessing).
- Normalize lab units explicitly using verified rules:
    * Globulin (`10834-0`): preserve original values/units, flag `AMBIGUOUS_UNIT_LABEL`,
      exclude from combined-unit aggregations (do NOT blindly multiply/divide by 10).
    * eGFR (`33914-3`): preserve clinically distinct unit definitions (`mL/min/{1.73_m2}`
      vs `mL/min`), exclude from combined-unit aggregations.
    * ALP (`6768-6`), ALT (`1742-6`), AST (`1920-8`): normalize synonymous UCUM
      `[iU]/L` -> `U/L` (factor 1.0, equivalence verified).
    * Free T4 (`3024-7`): normalize exact case variant `ng/dl` -> `ng/dL` (factor 1.0).
    * HbA1c (`4548-4`): require `%` unit and finite numeric value; no rounding.
- Convert empty strings, whitespace-only strings, and literal `"null"` strings to SQL `NULL`.
- Preserve valid medication `START` dates when `STOP < START`, setting invalid `STOP` to
  `NULL` and logging the transformation so duration calculations are never corrupted.
- Preserve semantic duplicate variants (22 observations, 93 medications) with explicit flags.
- Enforce row conservation: `rows_in == rows_out + rows_rejected` for every table.
- Never leak PII or original patient IDs into audit/rejection tables or JSON reports.
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import duckdb

from clintrace import __version__

# Strict ISO-8601 date or timestamp format (matches YYYY-MM-DD or YYYY-MM-DDTHH:MM:SS[.fff][Z|±HH:MM]).
ISO_DATE_OR_TS_REGEX = r"^\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})?)?$"

# Verified RxNorm code -> generic active ingredient mapping.
# Covers metformin, bracketed brand names, casing variants, source typos, and combo/device labels
# where the active ingredient is unambiguously verified.
EXACT_RXNORM_GENERIC_MAP: dict[str, str] = {
    # Target diabetes medication (explicitly verified in Phase 0)
    "860975": "metformin",
    # Other diabetes medications present in dataset
    "1373463": "canagliflozin",
    "897122": "liraglutide",
    # Bracketed brand-name descriptions verified from actual Phase 0 CSV inspection
    "106892": "insulin human isophane / regular insulin human",  # [Humulin]
    "205923": "epoetin alfa",  # [Epogen]
    "235389": "mestranol / norethynodrel",  # [Enovid]
    "308971": "carbamazepine",  # [Tegretol]
    "865098": "insulin lispro",  # [Humalog]
    # Code with parenthetical generic next to brand name
    "205532": "dornase alfa",  # Pulmozyme (Dornase Alfa)
    # RxNorm code with spelling typo in source description ("hydrocholoride")
    "834357": "amiodarone",
    # Casing variants sharing the same RxNorm code
    "1049221": "acetaminophen / oxycodone",
    "1000126": "medroxyprogesterone acetate",
    "583214": "paclitaxel",
    # Combination without strengths
    "856980": "acetaminophen / hydrocodone",
}

# Brand-only packs / devices whose CSV descriptions do NOT state generic ingredients.
# Intentionally left unmapped (`generic_name = NULL`, `mapping_method = 'AMBIGUOUS_BRAND_ONLY'`)
# rather than guessing without an authoritative external RxNorm lookup table.
AMBIGUOUS_BRAND_ONLY_CODES: frozenset[str] = frozenset(
    {
        "1359133",  # Estrostep Fe 28 Day Pack
        "1367439",  # NuvaRing
        "1605257",  # Liletta
        "1856546",  # Kyleena
        "1946840",  # Verzenio
        "748856",   # Yaz
        "748879",   # Levora
        "748962",   # Camila
        "749762",   # Seasonique
        "749785",   # Ortho Tri-Cyclen
        "749882",   # Norinyl
        "751905",   # Trinessa
        "757594",   # Jolivette
        "807283",   # Mirena
        "831533",   # Errin
        "978950",   # Natazia
    }
)

# Verified UCUM synonymous unit normalizations: (LOINC code, raw unit) -> (canonical unit, note).
SYNONYMOUS_LAB_UNIT_MAP: dict[tuple[str, str], tuple[str, str]] = {
    ("6768-6", "[iU]/L"): ("U/L", "ALP: UCUM international unit [iU]/L == U/L (factor 1.0)"),
    ("1742-6", "[iU]/L"): ("U/L", "ALT: UCUM international unit [iU]/L == U/L (factor 1.0)"),
    ("1920-8", "[iU]/L"): ("U/L", "AST: UCUM international unit [iU]/L == U/L (factor 1.0)"),
    ("3024-7", "ng/dl"): ("ng/dL", "Free T4: casing standardization ng/dl -> ng/dL (factor 1.0)"),
}

# LOINC codes whose units are deliberately NOT converted or combined.
AMBIGUOUS_UNIT_LOINC_CODES: frozenset[str] = frozenset({"10834-0"})  # Globulin (Synthea g/L vs g/dL anomaly)
DISTINCT_DEF_UNIT_LOINC_CODES: frozenset[str] = frozenset({"33914-3"})  # eGFR (mL/min/{1.73_m2} vs mL/min)

# Regex patterns for conservative rule-based RxNorm generic ingredient extraction.
_LEADING_PREFIX_RE = re.compile(
    r"^(?:nda\d+\s+|abuse-deterrent\s+)?(?:\d+(?:\.\d+)?\s*(?:hr|ml|actuat|mg)\s+)+",
    re.IGNORECASE,
)
_BRACKET_BRAND_RE = re.compile(r"\s*\[[^\]]+\]\s*$")
_STRENGTH_AND_FORM_RE = re.compile(
    r"\s+\d+(?:\.\d+)?\s*(?:mg/ml|mg/hr|mg/actuat|mg|unt/ml|unt|mcg|g|ml|%)(?:\b.*)?$",
    re.IGNORECASE,
)
_SALT_SUFFIX_RE = re.compile(
    r"\s+(?:hydrochloride|hydrocholoride|sulfate|sodium|potassium|maleate|tartrate|bitartrate|"
    r"citrate|succinate|fumarate|monohydrate|bromide|acetate|hydrobromide|modified|extended release|"
    r"delayed release|oral tablet|oral capsule|oral solution|oral suspension|chewable tablet|"
    r"injectable solution|injectable suspension|injection|prefilled syringe|transdermal patch|"
    r"transdermal system|drug implant|topical cream|dry powder inhaler|metered dose inhaler|"
    r"inhalant solution|inhalation solution|mucosal spray|pen injector|auto-injector)$",
    re.IGNORECASE,
)


def _clean_whitespace(text: str) -> str:
    return re.sub(r"\s+", " ", text.strip())


def _extract_single_ingredient(part: str) -> str:
    cleaned = _clean_whitespace(part).lower()
    cleaned = _LEADING_PREFIX_RE.sub("", cleaned).strip()
    cleaned = _BRACKET_BRAND_RE.sub("", cleaned).strip()
    # Handle dosage form when no numeric strength precedes it (e.g., "24hr nicotine transdermal patch").
    cleaned = re.sub(r"^\d+hr\s+", "", cleaned).strip()
    cleaned = _STRENGTH_AND_FORM_RE.sub("", cleaned).strip()
    # Strip trailing salt / dosage-form descriptors repeatedly (e.g., "extended release oral tablet").
    for _ in range(4):
        updated = _SALT_SUFFIX_RE.sub("", cleaned).strip()
        if updated == cleaned:
            break
        cleaned = updated
    return cleaned


def derive_generic_medication(code: str, description: str) -> tuple[str | None, str]:
    """Derive normalized generic ingredient(s) for a medication code/description.

    Returns `(generic_name_or_none, mapping_method)` where `mapping_method` is one of:
    - `EXACT_CODE_MAP`
    - `AMBIGUOUS_BRAND_ONLY`
    - `RULE_CLEANED`
    - `UNMAPPED_UNKNOWN`
    """
    code_clean = (code or "").strip()
    desc_clean = _clean_whitespace(description or "")

    if code_clean in EXACT_RXNORM_GENERIC_MAP:
        return EXACT_RXNORM_GENERIC_MAP[code_clean], "EXACT_CODE_MAP"

    if code_clean in AMBIGUOUS_BRAND_ONLY_CODES:
        return None, "AMBIGUOUS_BRAND_ONLY"

    if not desc_clean or desc_clean.lower() == "null":
        return None, "UNMAPPED_UNKNOWN"

    # Reject bracketed brand names not explicitly verified in EXACT_RXNORM_GENERIC_MAP.
    if "[" in desc_clean or "]" in desc_clean:
        return None, "AMBIGUOUS_BRAND_ONLY"

    # Clean each component of combination drugs separated by " / " (spaces prevent splitting "MG/ML").
    parts = re.split(r"\s+/\s+", desc_clean)
    ingredients = [_extract_single_ingredient(part) for part in parts]
    ingredients = [ing for ing in ingredients if ing]

    if not ingredients or any(len(ing) < 2 for ing in ingredients):
        return None, "UNMAPPED_UNKNOWN"

    return " / ".join(ingredients), "RULE_CLEANED"


@dataclass
class TableNormalizationStats:
    """Aggregate normalization statistics for one table (no PII)."""

    table_name: str
    rows_in: int
    rows_out: int
    rows_rejected: int
    conservation_check_passed: bool
    rejection_counts: dict[str, int] = field(default_factory=dict)
    transformation_counts: dict[str, int] = field(default_factory=dict)


@dataclass
class NormalizationRuleAudit:
    """Affected row count for a single documented normalization rule."""

    rule_id: str
    table_name: str
    action: str
    description: str
    affected_rows: int


@dataclass
class NormalizationReport:
    """Structured Phase 2 normalization report (safe aggregate metadata only)."""

    pipeline_version: str
    pipeline_stage: str
    status: str
    started_at_utc: str
    finished_at_utc: str
    duration_seconds: float
    total_rows_in: int
    total_rows_out: int
    total_rows_rejected: int
    all_conservation_checks_passed: bool
    tables: list[TableNormalizationStats]
    rules_audit: list[NormalizationRuleAudit]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _nullable_text_sql(expr: str) -> str:
    """SQL expression trimming text and converting '' / whitespace / literal 'null' to NULL."""
    return (
        f"CASE WHEN {expr} IS NULL OR TRIM({expr}) = '' "
        f"OR LOWER(TRIM({expr})) = 'null' THEN NULL ELSE TRIM({expr}) END"
    )


def _parse_date_sql(expr: str) -> str:
    """SQL expression extracting literal YYYY-MM-DD (NO timezone shift) as Gregorian DATE."""
    cleaned = _nullable_text_sql(expr)
    return (
        f"CASE WHEN {cleaned} IS NOT NULL "
        f"AND regexp_matches({cleaned}, '{ISO_DATE_OR_TS_REGEX}') "
        f"THEN TRY_STRPTIME(SUBSTR({cleaned}, 1, 10), '%Y-%m-%d')::DATE "
        f"ELSE NULL END"
    )


def _init_normalization_tables(con: duckdb.DuckDBPyConnection) -> None:
    """Create clean Phase 2 audit, transformation, and rejection tables."""
    con.execute(
        """
        CREATE OR REPLACE TABLE normalization_rejections (
            table_name VARCHAR NOT NULL,
            source_row_num BIGINT NOT NULL,
            rejection_reason VARCHAR NOT NULL,
            record_fingerprint VARCHAR NOT NULL,
            details VARCHAR NOT NULL
        );

        CREATE OR REPLACE TABLE normalization_transformations (
            table_name VARCHAR NOT NULL,
            source_row_num BIGINT NOT NULL,
            rule_id VARCHAR NOT NULL,
            record_fingerprint VARCHAR NOT NULL,
            details VARCHAR NOT NULL
        );

        CREATE OR REPLACE TABLE normalization_audit (
            rule_id VARCHAR NOT NULL,
            table_name VARCHAR NOT NULL,
            action VARCHAR NOT NULL,
            description VARCHAR NOT NULL,
            affected_rows BIGINT NOT NULL
        );

        CREATE OR REPLACE TABLE normalization_summary (
            table_name VARCHAR PRIMARY KEY,
            rows_in BIGINT NOT NULL,
            rows_out BIGINT NOT NULL,
            rows_rejected BIGINT NOT NULL,
            conservation_check_passed BOOLEAN NOT NULL,
            rejection_counts_json VARCHAR NOT NULL,
            transformation_counts_json VARCHAR NOT NULL
        );
        """
    )


def _record_audit(
    con: duckdb.DuckDBPyConnection,
    audits: list[NormalizationRuleAudit],
    rule_id: str,
    table_name: str,
    action: str,
    description: str,
    affected_rows: int,
) -> None:
    item = NormalizationRuleAudit(
        rule_id=rule_id,
        table_name=table_name,
        action=action,
        description=description,
        affected_rows=int(affected_rows),
    )
    audits.append(item)
    con.execute(
        "INSERT INTO normalization_audit VALUES (?, ?, ?, ?, ?)",
        [item.rule_id, item.table_name, item.action, item.description, item.affected_rows],
    )


def _normalize_patients(
    con: duckdb.DuckDBPyConnection,
    audits: list[NormalizationRuleAudit],
) -> TableNormalizationStats:
    """Normalize patients table dates, whitespace, and literal nulls without removing PII yet."""
    con.execute(
        f"""
        CREATE OR REPLACE TEMP TABLE _work_patients AS
        SELECT
            _source_row_num,
            LEFT(sha256(concat_ws('|', COALESCE("Id", ''), COALESCE("BIRTHDATE", ''), COALESCE("DEATHDATE", ''))), 16) AS _fp,
            {_nullable_text_sql('"Id"')} AS patient_id,
            {_nullable_text_sql('"BIRTHDATE"')} AS birth_date_raw,
            {_parse_date_sql('"BIRTHDATE"')} AS birth_date,
            {_nullable_text_sql('"DEATHDATE"')} AS death_date_raw,
            {_parse_date_sql('"DEATHDATE"')} AS death_date,
            {_nullable_text_sql('"SSN"')} AS ssn,
            {_nullable_text_sql('"DRIVERS"')} AS drivers,
            {_nullable_text_sql('"PASSPORT"')} AS passport,
            {_nullable_text_sql('"PREFIX"')} AS prefix,
            {_nullable_text_sql('"FIRST"')} AS first_name,
            {_nullable_text_sql('"LAST"')} AS last_name,
            {_nullable_text_sql('"SUFFIX"')} AS suffix,
            {_nullable_text_sql('"MAIDEN"')} AS maiden_name,
            {_nullable_text_sql('"MARITAL"')} AS marital,
            LOWER({_nullable_text_sql('"RACE"')}) AS race,
            LOWER({_nullable_text_sql('"ETHNICITY"')}) AS ethnicity,
            UPPER({_nullable_text_sql('"GENDER"')}) AS gender,
            {_nullable_text_sql('"BIRTHPLACE"')} AS birthplace,
            {_nullable_text_sql('"ADDRESS"')} AS address,
            {_nullable_text_sql('"CITY"')} AS city,
            {_nullable_text_sql('"STATE"')} AS state,
            {_nullable_text_sql('"COUNTY"')} AS county,
            {_nullable_text_sql('"ZIP"')} AS zip,
            TRY_CAST({_nullable_text_sql('"LAT"')} AS DOUBLE) AS lat,
            TRY_CAST({_nullable_text_sql('"LON"')} AS DOUBLE) AS lon,
            TRY_CAST({_nullable_text_sql('"HEALTHCARE_EXPENSES"')} AS DOUBLE) AS healthcare_expenses,
            TRY_CAST({_nullable_text_sql('"HEALTHCARE_COVERAGE"')} AS DOUBLE) AS healthcare_coverage
        FROM stg_patients
        """
    )

    con.execute(
        """
        CREATE OR REPLACE TEMP TABLE _classified_norm_patients AS
        SELECT
            *,
            CASE
                WHEN birth_date_raw IS NULL THEN 'MISSING_REQUIRED_DATE'
                WHEN birth_date IS NULL THEN 'INVALID_DATE'
                WHEN death_date IS NOT NULL AND death_date < birth_date THEN 'DEATH_BEFORE_BIRTH'
                ELSE NULL
            END AS _reject_reason,
            (death_date_raw IS NOT NULL AND death_date IS NULL) AS _death_date_invalidated
        FROM _work_patients
        """
    )

    con.execute(
        """
        INSERT INTO normalization_rejections
            (table_name, source_row_num, rejection_reason, record_fingerprint, details)
        SELECT
            'patients',
            _source_row_num,
            _reject_reason,
            _fp,
            CASE _reject_reason
                WHEN 'MISSING_REQUIRED_DATE' THEN 'Blank required BIRTHDATE'
                WHEN 'INVALID_DATE' THEN 'Invalid Gregorian calendar date in BIRTHDATE'
                WHEN 'DEATH_BEFORE_BIRTH' THEN 'DEATHDATE precedes BIRTHDATE'
                ELSE 'Rejected during patient normalization'
            END
        FROM _classified_norm_patients
        WHERE _reject_reason IS NOT NULL
        """
    )

    con.execute(
        """
        INSERT INTO normalization_transformations
            (table_name, source_row_num, rule_id, record_fingerprint, details)
        SELECT
            'patients',
            _source_row_num,
            'PAT_INVALID_DEATHDATE_NULLED',
            _fp,
            'Invalid optional DEATHDATE set to NULL; valid patient record preserved'
        FROM _classified_norm_patients
        WHERE _reject_reason IS NULL AND _death_date_invalidated
        """
    )

    con.execute(
        """
        CREATE OR REPLACE TABLE norm_patients AS
        SELECT
            _source_row_num,
            patient_id,
            birth_date,
            death_date,
            (death_date IS NOT NULL) AS is_deceased,
            _death_date_invalidated AS death_date_invalidated,
            ssn,
            drivers,
            passport,
            prefix,
            first_name,
            last_name,
            suffix,
            maiden_name,
            marital,
            race,
            ethnicity,
            gender,
            birthplace,
            address,
            city,
            state,
            county,
            zip,
            lat,
            lon,
            healthcare_expenses,
            healthcare_coverage
        FROM _classified_norm_patients
        WHERE _reject_reason IS NULL
        ORDER BY _source_row_num
        """
    )

    invalid_death_count = int(
        con.execute(
            "SELECT COUNT(*) FROM norm_patients WHERE death_date_invalidated"
        ).fetchone()[0]
    )
    blank_birth_to_null = int(
        con.execute("SELECT COUNT(*) FROM stg_patients WHERE LOWER(TRIM(COALESCE(\"DEATHDATE\", ''))) = 'null'").fetchone()[0]
    )
    _record_audit(
        con, audits, "PAT_DATE_STANDARDIZE", "patients", "STANDARDIZE",
        "Standardize BIRTHDATE and DEATHDATE to literal YYYY-MM-DD SQL DATE (no TZ conversion)",
        int(con.execute("SELECT COUNT(*) FROM norm_patients").fetchone()[0]),
    )
    _record_audit(
        con, audits, "PAT_INVALID_DEATHDATE_NULLED", "patients", "NULL_INVALID_OPTIONAL_DATE",
        "Set invalid optional DEATHDATE values to NULL while preserving patient record",
        invalid_death_count,
    )
    _record_audit(
        con, audits, "PAT_LITERAL_NULL_COERCED", "patients", "MISSING_VALUE",
        "Convert literal 'null' string in DEATHDATE to SQL NULL",
        blank_birth_to_null,
    )

    stats = _finalize_table_stats(con, "patients", "stg_patients", "norm_patients")
    con.execute("DROP TABLE IF EXISTS _work_patients")
    con.execute("DROP TABLE IF EXISTS _classified_norm_patients")
    return stats


def _normalize_conditions(
    con: duckdb.DuckDBPyConnection,
    audits: list[NormalizationRuleAudit],
) -> TableNormalizationStats:
    """Normalize conditions table dates, text whitespace, and invalid STOP dates."""
    con.execute(
        f"""
        CREATE OR REPLACE TEMP TABLE _work_conditions AS
        SELECT
            c._source_row_num,
            LEFT(sha256(concat_ws('|', COALESCE(c."START", ''), COALESCE(c."STOP", ''), COALESCE(c."CODE", ''))), 16) AS _fp,
            {_nullable_text_sql('c."PATIENT"')} AS patient_id,
            {_nullable_text_sql('c."ENCOUNTER"')} AS encounter_id,
            {_nullable_text_sql('c."CODE"')} AS code,
            {_nullable_text_sql('c."DESCRIPTION"')} AS description,
            {_nullable_text_sql('c."START"')} AS start_date_raw,
            {_parse_date_sql('c."START"')} AS start_date,
            {_nullable_text_sql('c."STOP"')} AS stop_date_raw,
            {_parse_date_sql('c."STOP"')} AS stop_date,
            (p.patient_id IS NULL) AS _orphan_after_norm
        FROM stg_conditions c
        LEFT JOIN (SELECT patient_id FROM norm_patients) p
            ON {_nullable_text_sql('c."PATIENT"')} = p.patient_id
        """
    )

    con.execute(
        """
        CREATE OR REPLACE TEMP TABLE _classified_norm_conditions AS
        SELECT
            *,
            CASE
                WHEN _orphan_after_norm THEN 'UNKNOWN_PATIENT_REFERENCE'
                WHEN start_date_raw IS NULL THEN 'MISSING_REQUIRED_DATE'
                WHEN start_date IS NULL THEN 'INVALID_DATE'
                ELSE NULL
            END AS _reject_reason,
            (stop_date_raw IS NOT NULL AND stop_date IS NULL) AS _stop_date_parse_failed,
            (start_date IS NOT NULL AND stop_date IS NOT NULL AND stop_date < start_date) AS _stop_before_start
        FROM _work_conditions
        """
    )

    con.execute(
        """
        INSERT INTO normalization_rejections
            (table_name, source_row_num, rejection_reason, record_fingerprint, details)
        SELECT
            'conditions',
            _source_row_num,
            _reject_reason,
            _fp,
            CASE _reject_reason
                WHEN 'UNKNOWN_PATIENT_REFERENCE' THEN 'Parent patient was rejected during normalization'
                WHEN 'MISSING_REQUIRED_DATE' THEN 'Blank required condition START date'
                WHEN 'INVALID_DATE' THEN 'Invalid Gregorian calendar date in condition START'
                ELSE 'Rejected during condition normalization'
            END
        FROM _classified_norm_conditions
        WHERE _reject_reason IS NOT NULL
        """
    )

    con.execute(
        """
        INSERT INTO normalization_transformations
            (table_name, source_row_num, rule_id, record_fingerprint, details)
        SELECT
            'conditions',
            _source_row_num,
            CASE WHEN _stop_before_start THEN 'COND_STOP_BEFORE_START_NULLED' ELSE 'COND_INVALID_STOP_NULLED' END,
            _fp,
            CASE
                WHEN _stop_before_start THEN 'Condition STOP < START; START preserved and STOP set to NULL'
                ELSE 'Invalid optional condition STOP date set to NULL; record preserved'
            END
        FROM _classified_norm_conditions
        WHERE _reject_reason IS NULL AND (_stop_before_start OR _stop_date_parse_failed)
        """
    )

    con.execute(
        """
        CREATE OR REPLACE TABLE norm_conditions AS
        SELECT
            _source_row_num,
            patient_id,
            encounter_id,
            code,
            description,
            start_date,
            CASE WHEN _stop_before_start THEN NULL ELSE stop_date END AS stop_date,
            (_stop_before_start OR _stop_date_parse_failed) AS stop_date_invalidated,
            (CASE WHEN _stop_before_start THEN NULL ELSE stop_date END IS NULL
             AND NOT (_stop_before_start OR _stop_date_parse_failed)) AS is_ongoing
        FROM _classified_norm_conditions
        WHERE _reject_reason IS NULL
        ORDER BY _source_row_num
        """
    )

    stop_null_count = int(
        con.execute("SELECT COUNT(*) FROM norm_conditions WHERE stop_date_invalidated").fetchone()[0]
    )
    _record_audit(
        con, audits, "COND_DATE_STANDARDIZE", "conditions", "STANDARDIZE",
        "Standardize condition START and STOP to literal YYYY-MM-DD SQL DATE (no TZ conversion)",
        int(con.execute("SELECT COUNT(*) FROM norm_conditions").fetchone()[0]),
    )
    _record_audit(
        con, audits, "COND_INVALID_STOP_NULLED", "conditions", "NULL_INVALID_OPTIONAL_DATE",
        "Preserve START and set invalid or STOP < START condition STOP dates to NULL",
        stop_null_count,
    )

    stats = _finalize_table_stats(con, "conditions", "stg_conditions", "norm_conditions")
    con.execute("DROP TABLE IF EXISTS _work_conditions")
    con.execute("DROP TABLE IF EXISTS _classified_norm_conditions")
    return stats


def _build_medication_lookup_table(con: duckdb.DuckDBPyConnection) -> dict[str, int]:
    """Build a small verified lookup table for distinct (CODE, DESCRIPTION) pairs."""
    pairs = con.execute(
        """
        SELECT DISTINCT
            COALESCE(TRIM("CODE"), '') AS code,
            COALESCE(TRIM("DESCRIPTION"), '') AS description
        FROM stg_medications
        """
    ).fetchall()

    con.execute(
        """
        CREATE OR REPLACE TEMP TABLE _med_generic_lookup (
            code VARCHAR,
            description VARCHAR,
            normalized_description VARCHAR,
            generic_name VARCHAR,
            mapping_method VARCHAR
        )
        """
    )

    method_rows: list[tuple[str, str, str, str | None, str]] = []
    for code, desc in pairs:
        norm_desc = _clean_whitespace(desc).lower() if desc and desc.lower() != "null" else ""
        generic, method = derive_generic_medication(code, desc)
        method_rows.append((code, desc, norm_desc, generic, method))

    if method_rows:
        con.executemany(
            "INSERT INTO _med_generic_lookup VALUES (?, ?, ?, ?, ?)",
            method_rows,
        )
    return {}


def _normalize_medications(
    con: duckdb.DuckDBPyConnection,
    audits: list[NormalizationRuleAudit],
) -> TableNormalizationStats:
    """Normalize medications with STOP < START preservation and conservative generic drug mapping."""
    _build_medication_lookup_table(con)

    con.execute(
        f"""
        CREATE OR REPLACE TEMP TABLE _work_medications AS
        SELECT
            m._source_row_num,
            LEFT(sha256(concat_ws('|', COALESCE(m."START", ''), COALESCE(m."STOP", ''), COALESCE(m."CODE", ''), COALESCE(m."BASE_COST", ''))), 16) AS _fp,
            {_nullable_text_sql('m."PATIENT"')} AS patient_id,
            {_nullable_text_sql('m."PAYER"')} AS payer_id,
            {_nullable_text_sql('m."ENCOUNTER"')} AS encounter_id,
            {_nullable_text_sql('m."CODE"')} AS code,
            {_nullable_text_sql('m."DESCRIPTION"')} AS description,
            NULLIF(lk.normalized_description, '') AS normalized_description,
            lk.generic_name,
            COALESCE(lk.mapping_method, 'UNMAPPED_UNKNOWN') AS mapping_method,
            {_nullable_text_sql('m."START"')} AS start_date_raw,
            {_parse_date_sql('m."START"')} AS start_date,
            {_nullable_text_sql('m."STOP"')} AS stop_date_raw,
            {_parse_date_sql('m."STOP"')} AS stop_date,
            TRY_CAST({_nullable_text_sql('m."BASE_COST"')} AS DOUBLE) AS base_cost,
            TRY_CAST({_nullable_text_sql('m."PAYER_COVERAGE"')} AS DOUBLE) AS payer_coverage,
            TRY_CAST({_nullable_text_sql('m."DISPENSES"')} AS BIGINT) AS dispenses,
            TRY_CAST({_nullable_text_sql('m."TOTALCOST"')} AS DOUBLE) AS total_cost,
            {_nullable_text_sql('m."REASONCODE"')} AS reason_code,
            {_nullable_text_sql('m."REASONDESCRIPTION"')} AS reason_description,
            (p.patient_id IS NULL) AS _orphan_after_norm,
            (row_number() OVER (
                PARTITION BY m."PATIENT", m."CODE", m."START", m."STOP"
                ORDER BY m._source_row_num
            ) > 1) AS is_semantic_dup_variant
        FROM stg_medications m
        LEFT JOIN _med_generic_lookup lk
            ON COALESCE(TRIM(m."CODE"), '') = lk.code
           AND COALESCE(TRIM(m."DESCRIPTION"), '') = lk.description
        LEFT JOIN (SELECT patient_id FROM norm_patients) p
            ON {_nullable_text_sql('m."PATIENT"')} = p.patient_id
        """
    )

    con.execute(
        """
        CREATE OR REPLACE TEMP TABLE _classified_norm_medications AS
        SELECT
            *,
            CASE
                WHEN _orphan_after_norm THEN 'UNKNOWN_PATIENT_REFERENCE'
                WHEN start_date_raw IS NULL THEN 'MISSING_REQUIRED_DATE'
                WHEN start_date IS NULL THEN 'INVALID_DATE'
                ELSE NULL
            END AS _reject_reason,
            (stop_date_raw IS NOT NULL AND stop_date IS NULL) AS _stop_date_parse_failed,
            (start_date IS NOT NULL AND stop_date IS NOT NULL AND stop_date < start_date) AS _stop_before_start
        FROM _work_medications
        """
    )

    con.execute(
        """
        INSERT INTO normalization_rejections
            (table_name, source_row_num, rejection_reason, record_fingerprint, details)
        SELECT
            'medications',
            _source_row_num,
            _reject_reason,
            _fp,
            CASE _reject_reason
                WHEN 'UNKNOWN_PATIENT_REFERENCE' THEN 'Parent patient was rejected during normalization'
                WHEN 'MISSING_REQUIRED_DATE' THEN 'Blank required medication START date'
                WHEN 'INVALID_DATE' THEN 'Invalid Gregorian calendar date in medication START'
                ELSE 'Rejected during medication normalization'
            END
        FROM _classified_norm_medications
        WHERE _reject_reason IS NOT NULL
        """
    )

    # Approved Design Correction #1: preserve valid START, set invalid STOP to NULL, log anomaly.
    con.execute(
        """
        INSERT INTO normalization_transformations
            (table_name, source_row_num, rule_id, record_fingerprint, details)
        SELECT
            'medications',
            _source_row_num,
            CASE WHEN _stop_before_start THEN 'MED_STOP_BEFORE_START_NULLED' ELSE 'MED_INVALID_STOP_NULLED' END,
            _fp,
            CASE
                WHEN _stop_before_start THEN 'Medication STOP < START; valid START preserved and invalid STOP set to NULL'
                ELSE 'Invalid optional medication STOP date set to NULL; valid START preserved'
            END
        FROM _classified_norm_medications
        WHERE _reject_reason IS NULL AND (_stop_before_start OR _stop_date_parse_failed)
        """
    )

    con.execute(
        """
        CREATE OR REPLACE TABLE norm_medications AS
        SELECT
            _source_row_num,
            patient_id,
            payer_id,
            encounter_id,
            code,
            description,
            normalized_description,
            generic_name,
            mapping_method,
            start_date,
            CASE WHEN _stop_before_start THEN NULL ELSE stop_date END AS stop_date,
            (_stop_before_start OR _stop_date_parse_failed) AS stop_date_invalidated,
            CASE
                WHEN _stop_before_start OR _stop_date_parse_failed OR stop_date IS NULL THEN NULL
                ELSE date_diff('day', start_date, stop_date)
            END AS duration_days,
            base_cost,
            payer_coverage,
            dispenses,
            total_cost,
            reason_code,
            reason_description,
            is_semantic_dup_variant
        FROM _classified_norm_medications
        WHERE _reject_reason IS NULL
        ORDER BY _source_row_num
        """
    )

    stop_before_start_count = int(
        con.execute(
            "SELECT COUNT(*) FROM normalization_transformations WHERE table_name='medications' AND rule_id='MED_STOP_BEFORE_START_NULLED'"
        ).fetchone()[0]
    )
    stop_invalid_parse_count = int(
        con.execute(
            "SELECT COUNT(*) FROM normalization_transformations WHERE table_name='medications' AND rule_id='MED_INVALID_STOP_NULLED'"
        ).fetchone()[0]
    )
    method_counts = dict(
        con.execute(
            "SELECT mapping_method, COUNT(*) FROM norm_medications GROUP BY mapping_method"
        ).fetchall()
    )
    sem_dup_count = int(
        con.execute("SELECT COUNT(*) FROM norm_medications WHERE is_semantic_dup_variant").fetchone()[0]
    )
    _record_audit(
        con, audits, "MED_DATE_STANDARDIZE", "medications", "STANDARDIZE",
        "Standardize medication START and STOP to literal YYYY-MM-DD SQL DATE (no TZ conversion)",
        int(con.execute("SELECT COUNT(*) FROM norm_medications").fetchone()[0]),
    )
    _record_audit(
        con, audits, "MED_STOP_BEFORE_START_NULLED", "medications", "NULL_INVALID_STOP_DATE",
        "Preserve valid START and set STOP < START dates to NULL (excluded from duration calculations)",
        stop_before_start_count,
    )
    if stop_invalid_parse_count > 0:
        _record_audit(
            con, audits, "MED_INVALID_STOP_NULLED", "medications", "NULL_INVALID_OPTIONAL_DATE",
            "Preserve valid START and set unparseable optional STOP dates to NULL",
            stop_invalid_parse_count,
        )
    _record_audit(
        con, audits, "MED_GENERIC_EXACT_CODE_MAP", "medications", "NORMALIZE_MEDICATION",
        "Map verified RxNorm codes (incl. metformin 860975, bracketed brands, case variants, typo) to generic names",
        int(method_counts.get("EXACT_CODE_MAP", 0)),
    )
    _record_audit(
        con, audits, "MED_GENERIC_RULE_CLEANED", "medications", "NORMALIZE_MEDICATION",
        "Extract generic ingredient name via conservative strength/form/whitespace stripping",
        int(method_counts.get("RULE_CLEANED", 0)),
    )
    _record_audit(
        con, audits, "MED_AMBIGUOUS_BRAND_ONLY", "medications", "FLAG_UNMAPPED",
        "Preserve brand-only packs/devices without guessing generic ingredient",
        int(method_counts.get("AMBIGUOUS_BRAND_ONLY", 0)),
    )
    _record_audit(
        con, audits, "MED_SEMANTIC_DUP_PRESERVED", "medications", "FLAG_PRESERVED",
        "Preserve billing/payer/encounter semantic variants with is_semantic_dup_variant = TRUE",
        sem_dup_count,
    )

    stats = _finalize_table_stats(con, "medications", "stg_medications", "norm_medications")
    con.execute("DROP TABLE IF EXISTS _med_generic_lookup")
    con.execute("DROP TABLE IF EXISTS _work_medications")
    con.execute("DROP TABLE IF EXISTS _classified_norm_medications")
    return stats


def _normalize_observations(
    con: duckdb.DuckDBPyConnection,
    audits: list[NormalizationRuleAudit],
) -> TableNormalizationStats:
    """Normalize observations with literal date slicing, verified unit rules, and strict HbA1c checks."""
    # Build small SQL CASE lookup for verified unit synonyms from SYNONYMOUS_LAB_UNIT_MAP.
    synonym_when_clauses = []
    for (loinc, raw_unit), (canon_unit, _) in SYNONYMOUS_LAB_UNIT_MAP.items():
        synonym_when_clauses.append(
            f"WHEN code = '{loinc}' AND unit_original = '{raw_unit}' THEN '{canon_unit}'"
        )
    synonym_case_sql = "CASE " + " ".join(synonym_when_clauses) + " ELSE unit_original END"

    ambiguous_in = ", ".join(f"'{c}'" for c in sorted(AMBIGUOUS_UNIT_LOINC_CODES))
    distinct_in = ", ".join(f"'{c}'" for c in sorted(DISTINCT_DEF_UNIT_LOINC_CODES))

    synonym_flag_clauses = " OR ".join(
        f"(code = '{loinc}' AND unit_original = '{raw_unit}')"
        for (loinc, raw_unit) in SYNONYMOUS_LAB_UNIT_MAP
    )

    con.execute(
        f"""
        CREATE OR REPLACE TEMP TABLE _work_observations AS
        SELECT
            o._source_row_num,
            LEFT(sha256(concat_ws('|', COALESCE(o."DATE", ''), COALESCE(o."CODE", ''), COALESCE(o."VALUE", ''), COALESCE(o."UNITS", ''))), 16) AS _fp,
            {_nullable_text_sql('o."PATIENT"')} AS patient_id,
            {_nullable_text_sql('o."ENCOUNTER"')} AS encounter_id,
            {_nullable_text_sql('o."CODE"')} AS code,
            {_nullable_text_sql('o."DESCRIPTION"')} AS description,
            {_nullable_text_sql('o."DATE"')} AS obs_date_raw,
            {_parse_date_sql('o."DATE"')} AS obs_date,
            {_nullable_text_sql('o."VALUE"')} AS value_raw,
            {_nullable_text_sql('o."UNITS"')} AS unit_original,
            LOWER({_nullable_text_sql('o."TYPE"')}) AS obs_type,
            TRY_CAST({_nullable_text_sql('o."VALUE"')} AS DOUBLE) AS _val_double,
            (LOWER(TRIM(COALESCE(o."UNITS", ''))) = 'null') AS _unit_was_literal_null,
            (p.patient_id IS NULL) AS _orphan_after_norm,
            (row_number() OVER (
                PARTITION BY o."PATIENT", o."DATE", o."CODE", o."VALUE", o."UNITS"
                ORDER BY o._source_row_num
            ) > 1) AS is_semantic_dup_variant
        FROM stg_observations o
        LEFT JOIN (SELECT patient_id FROM norm_patients) p
            ON {_nullable_text_sql('o."PATIENT"')} = p.patient_id
        """
    )

    con.execute(
        f"""
        CREATE OR REPLACE TEMP TABLE _classified_norm_observations AS
        SELECT
            *,
            CASE
                WHEN _orphan_after_norm THEN 'UNKNOWN_PATIENT_REFERENCE'
                WHEN obs_date_raw IS NULL THEN 'MISSING_REQUIRED_DATE'
                WHEN obs_date IS NULL THEN 'INVALID_DATE'
                WHEN obs_type = 'numeric' AND (_val_double IS NULL OR NOT isfinite(_val_double))
                    THEN 'NON_NUMERIC_LAB_VALUE'
                WHEN code = '4548-4' AND COALESCE(unit_original, '') != '%'
                    THEN 'UNEXPECTED_LAB_UNIT'
                ELSE NULL
            END AS _reject_reason,
            {synonym_case_sql} AS unit_normalized,
            CASE
                WHEN code IN ({ambiguous_in}) THEN 'AMBIGUOUS_UNIT_LABEL'
                WHEN code IN ({distinct_in}) THEN 'DISTINCT_CLINICAL_DEFINITION'
                WHEN {synonym_flag_clauses} THEN 'SYNONYMOUS_UNIT_NORMALIZED'
                WHEN unit_original IS NULL AND obs_type = 'text' THEN 'MISSING_UNIT_QUALITATIVE'
                WHEN unit_original IS NULL AND obs_type = 'numeric' THEN 'MISSING_UNIT_NUMERIC'
                ELSE 'VALID'
            END AS unit_quality_flag,
            CASE
                WHEN code IN ({ambiguous_in}) THEN FALSE
                WHEN code IN ({distinct_in}) THEN FALSE
                WHEN obs_type != 'numeric' THEN FALSE
                ELSE TRUE
            END AS include_in_combined_unit_agg
        FROM _work_observations
        """
    )

    con.execute(
        """
        INSERT INTO normalization_rejections
            (table_name, source_row_num, rejection_reason, record_fingerprint, details)
        SELECT
            'observations',
            _source_row_num,
            _reject_reason,
            _fp,
            CASE _reject_reason
                WHEN 'UNKNOWN_PATIENT_REFERENCE' THEN 'Parent patient was rejected during normalization'
                WHEN 'MISSING_REQUIRED_DATE' THEN 'Blank required observation DATE'
                WHEN 'INVALID_DATE' THEN 'Invalid Gregorian calendar date in observation DATE'
                WHEN 'NON_NUMERIC_LAB_VALUE' THEN 'Numeric observation VALUE could not be parsed as finite number'
                WHEN 'UNEXPECTED_LAB_UNIT' THEN 'HbA1c (4548-4) observation unit is not %'
                ELSE 'Rejected during observation normalization'
            END
        FROM _classified_norm_observations
        WHERE _reject_reason IS NOT NULL
        """
    )

    con.execute(
        """
        INSERT INTO normalization_transformations
            (table_name, source_row_num, rule_id, record_fingerprint, details)
        SELECT
            'observations',
            _source_row_num,
            'OBS_SYNONYM_UNIT_NORMALIZED',
            _fp,
            'Normalized synonymous unit ' || unit_original || ' -> ' || unit_normalized || ' (factor 1.0)'
        FROM _classified_norm_observations
        WHERE _reject_reason IS NULL AND unit_quality_flag = 'SYNONYMOUS_UNIT_NORMALIZED'
        """
    )

    con.execute(
        """
        CREATE OR REPLACE TABLE norm_observations AS
        SELECT
            _source_row_num,
            patient_id,
            encounter_id,
            code,
            description,
            obs_date,
            obs_type,
            value_raw,
            CASE WHEN obs_type = 'numeric' THEN _val_double ELSE NULL END AS value_numeric,
            CASE WHEN obs_type = 'text' THEN value_raw ELSE NULL END AS value_text,
            unit_original,
            unit_normalized,
            unit_quality_flag,
            include_in_combined_unit_agg,
            is_semantic_dup_variant
        FROM _classified_norm_observations
        WHERE _reject_reason IS NULL
        ORDER BY _source_row_num
        """
    )

    norm_count = int(con.execute("SELECT COUNT(*) FROM norm_observations").fetchone()[0])
    syn_unit_count = int(
        con.execute(
            "SELECT COUNT(*) FROM norm_observations WHERE unit_quality_flag = 'SYNONYMOUS_UNIT_NORMALIZED'"
        ).fetchone()[0]
    )
    ambig_unit_count = int(
        con.execute(
            "SELECT COUNT(*) FROM norm_observations WHERE unit_quality_flag = 'AMBIGUOUS_UNIT_LABEL'"
        ).fetchone()[0]
    )
    distinct_unit_count = int(
        con.execute(
            "SELECT COUNT(*) FROM norm_observations WHERE unit_quality_flag = 'DISTINCT_CLINICAL_DEFINITION'"
        ).fetchone()[0]
    )
    lit_null_count = int(
        con.execute(
            "SELECT COUNT(*) FROM _classified_norm_observations WHERE _reject_reason IS NULL AND _unit_was_literal_null"
        ).fetchone()[0]
    )
    sem_dup_count = int(
        con.execute("SELECT COUNT(*) FROM norm_observations WHERE is_semantic_dup_variant").fetchone()[0]
    )
    hba1c_count = int(
        con.execute("SELECT COUNT(*) FROM norm_observations WHERE code = '4548-4'").fetchone()[0]
    )

    _record_audit(
        con, audits, "OBS_DATE_STANDARDIZE", "observations", "STANDARDIZE",
        "Standardize observation DATE to literal YYYY-MM-DD SQL DATE (no UTC->local TZ shift)",
        norm_count,
    )
    _record_audit(
        con, audits, "OBS_LITERAL_NULL_UNIT_COERCED", "observations", "MISSING_VALUE",
        "Convert literal 'null' string in UNITS to SQL NULL",
        lit_null_count,
    )
    _record_audit(
        con, audits, "OBS_SYNONYM_UNIT_NORMALIZED", "observations", "NORMALIZE_UNIT",
        "Normalize verified synonymous units ([iU]/L -> U/L for ALP/ALT/AST; ng/dl -> ng/dL for 3024-7, factor 1.0)",
        syn_unit_count,
    )
    _record_audit(
        con, audits, "OBS_GLOBULIN_AMBIGUOUS_FLAGGED", "observations", "FLAG_AMBIGUOUS_UNIT",
        "Preserve Globulin (10834-0) g/L and g/dL without conversion; exclude from combined-unit aggregations",
        ambig_unit_count,
    )
    _record_audit(
        con, audits, "OBS_EGFR_DISTINCT_DEF_FLAGGED", "observations", "FLAG_DISTINCT_UNIT",
        "Preserve distinct eGFR (33914-3) definitions (mL/min/{1.73_m2} vs mL/min); prevent cross-unit combining",
        distinct_unit_count,
    )
    _record_audit(
        con, audits, "OBS_HBA1C_VALIDATED", "observations", "VALIDATE",
        "Verify HbA1c (4548-4) observations are numeric and measured in % without rounding",
        hba1c_count,
    )
    _record_audit(
        con, audits, "OBS_SEMANTIC_DUP_PRESERVED", "observations", "FLAG_PRESERVED",
        "Preserve distinct-encounter/description semantic variants with is_semantic_dup_variant = TRUE",
        sem_dup_count,
    )

    stats = _finalize_table_stats(con, "observations", "stg_observations", "norm_observations")
    con.execute("DROP TABLE IF EXISTS _work_observations")
    con.execute("DROP TABLE IF EXISTS _classified_norm_observations")
    return stats


def _finalize_table_stats(
    con: duckdb.DuckDBPyConnection,
    table_name: str,
    stg_table: str,
    norm_table: str,
) -> TableNormalizationStats:
    """Compute and assert exact row conservation for one normalized table."""
    rows_in = int(con.execute(f"SELECT COUNT(*) FROM {stg_table}").fetchone()[0])
    rows_out = int(con.execute(f"SELECT COUNT(*) FROM {norm_table}").fetchone()[0])

    rej_counts = {
        str(reason): int(cnt)
        for reason, cnt in con.execute(
            """
            SELECT rejection_reason, COUNT(*)
            FROM normalization_rejections
            WHERE table_name = ?
            GROUP BY rejection_reason
            ORDER BY rejection_reason
            """,
            [table_name],
        ).fetchall()
    }
    tx_counts = {
        str(rule): int(cnt)
        for rule, cnt in con.execute(
            """
            SELECT rule_id, COUNT(*)
            FROM normalization_transformations
            WHERE table_name = ?
            GROUP BY rule_id
            ORDER BY rule_id
            """,
            [table_name],
        ).fetchall()
    }

    rows_rejected = int(sum(rej_counts.values()))
    conservation_ok = rows_in == (rows_out + rows_rejected)
    if not conservation_ok:
        raise RuntimeError(
            f"Normalization conservation failed for {table_name}: "
            f"in={rows_in}, out={rows_out}, rejected={rows_rejected}"
        )

    con.execute(
        "INSERT INTO normalization_summary VALUES (?, ?, ?, ?, ?, ?, ?)",
        [
            table_name,
            rows_in,
            rows_out,
            rows_rejected,
            conservation_ok,
            json.dumps(rej_counts),
            json.dumps(tx_counts),
        ],
    )

    return TableNormalizationStats(
        table_name=table_name,
        rows_in=rows_in,
        rows_out=rows_out,
        rows_rejected=rows_rejected,
        conservation_check_passed=conservation_ok,
        rejection_counts=rej_counts,
        transformation_counts=tx_counts,
    )


def run_normalization(
    db_path: Path,
    report_path: Path | None = None,
) -> NormalizationReport:
    """Execute Phase 2 normalization inside the staging DuckDB without altering `stg_*` tables."""
    db_path = Path(db_path)
    if not db_path.exists():
        raise FileNotFoundError(f"Staging database not found: {db_path}")

    started_at = datetime.now(timezone.utc)
    t0 = time.perf_counter()

    audits: list[NormalizationRuleAudit] = []
    con = duckdb.connect(str(db_path))
    try:
        # Confirm required Phase 1 staging tables exist.
        existing = {
            r[0]
            for r in con.execute("SELECT table_name FROM information_schema.tables").fetchall()
        }
        required = {"stg_patients", "stg_conditions", "stg_medications", "stg_observations"}
        missing = sorted(required - existing)
        if missing:
            raise ValueError(f"Missing Phase 1 staging tables in DuckDB: {missing}")

        _init_normalization_tables(con)

        # Normalize patients first so parent validity propagates to child tables.
        stats_list = [
            _normalize_patients(con, audits),
            _normalize_conditions(con, audits),
            _normalize_medications(con, audits),
            _normalize_observations(con, audits),
        ]
    finally:
        con.close()

    finished_at = datetime.now(timezone.utc)
    duration_seconds = round(time.perf_counter() - t0, 3)

    total_in = sum(s.rows_in for s in stats_list)
    total_out = sum(s.rows_out for s in stats_list)
    total_rej = sum(s.rows_rejected for s in stats_list)
    all_ok = all(s.conservation_check_passed for s in stats_list)

    report = NormalizationReport(
        pipeline_version=__version__,
        pipeline_stage="phase_2_normalization",
        status="SUCCESS" if all_ok else "FAILED",
        started_at_utc=started_at.isoformat(),
        finished_at_utc=finished_at.isoformat(),
        duration_seconds=duration_seconds,
        total_rows_in=total_in,
        total_rows_out=total_out,
        total_rows_rejected=total_rej,
        all_conservation_checks_passed=all_ok,
        tables=stats_list,
        rules_audit=audits,
    )

    if report_path is not None:
        report_path = Path(report_path)
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(json.dumps(report.to_dict(), indent=2), encoding="utf-8")

    return report

