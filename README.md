# CohortProof

> **Every cohort. Every transformation. Every claim — traceable.**

Privacy-first clinical data engineering, provenance, data quality, and research intelligence platform built for Dumroo Hackathon 2026 (Problem 3: Mini Clinical Data Platform).

> **Note:** Previously developed under the working name *ClinTrace*. Internal package, CLI module (`python -m clintrace.cli`), database filenames (`clintrace_staging.duckdb`, `clintrace_clean.duckdb`), and environment variables (`CLINTRACE_PSEUDO_KEY`, `CLINTRACE_API_URL`) remain unchanged for technical compatibility.

## Architecture Overview

1. **Ingestion (`clintrace/ingestion.py`)** — Validates CSV headers/schemas, loads all 4 clinical CSVs verbatim into restricted DuckDB staging, checks patient FK integrity, removes/logs exact duplicates, preserves semantic variants, and records every rejection safely.
2. **Normalization (`clintrace/normalization.py`)** — Literal calendar-date standardization (`YYYY-MM-DD`, zero timezone shift), RxNorm generic mapping, unit-aware lab rules (Globulin/eGFR safety separation, ALP/ALT/AST/Free T4 synonyms, HbA1c precision), and full `rules_audit` tracking.
3. **Privacy Engine (`clintrace/privacy.py`)** — Local 256-bit secret key (`secrets/pseudonym.key`, Git-ignored), stable `HMAC-SHA256` pseudonymous patient IDs (`PT_<32hex>`), direct-identifier/free-text/demographic stripping into a separate minimized DuckDB (`outputs/clintrace_clean.duckdb`), derived `age_at_first_metformin`, and leak verification. *(Pseudonymization is NOT anonymization.)*
4. **Research Query Engine (`clintrace/research.py`)** — Transparent 5-CTE DuckDB SQL cross-checked by an independent pure-Python evaluator on the clean DB only (`66` qualifying patients on the supplied dataset).
5. **Aggregate Query API (`clintrace/api.py`)** — Read-only FastAPI service enforcing an immutable minimum cohort threshold of `10`, omitting suppressed-group metadata and raw `min`/`max`, and preserving lab unit separation.
6. **Provenance Ledger (`clintrace/provenance.py`)** — Schema `v1.3.0` strict-allowlist JSON audit ledger (`outputs/provenance_ledger.json`) with SHA-256 fingerprints, logical artifact label (`clean_database`), `SUCCESS`/`PARTIAL`/`FAILED` states, and full 4-table reconciliation across ingestion, normalization, and privacy.
7. **Clinical Research Command Center (`dashboard/app.py`)** — Streamlit + Plotly interface connecting to the validated provenance ledger and live aggregate-only FastAPI service (Overview, Data Pipeline, Data Quality, Privacy Center, Research Explorer, Provenance Ledger).

## Local Setup

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

## Run the Pipeline (CLI)

```bash
# 1. Ingest raw clinical CSVs into restricted staging DB
python -m clintrace.cli ingest \
  --input-dir coherent-clinical-data-csv \
  --db-path outputs/clintrace_staging.duckdb \
  --report-path outputs/ingestion_report.json

# 2. Normalize staged tables
python -m clintrace.cli normalize \
  --db-path outputs/clintrace_staging.duckdb \
  --report-path outputs/normalization_report.json

# 3. Pseudonymize & minimize into clean analytical DB
python -m clintrace.cli privatize \
  --staging-db-path outputs/clintrace_staging.duckdb \
  --clean-db-path outputs/clintrace_clean.duckdb \
  --key-path secrets/pseudonym.key \
  --report-path outputs/privacy_report.json

# 4. Run and independently verify the official research query
python -m clintrace.cli research \
  --db-path outputs/clintrace_clean.duckdb \
  --report-path outputs/research_report.json

# 5. Generate the strict allowlist provenance ledger (schema v1.3.0)
python -m clintrace.cli provenance \
  --input-dir coherent-clinical-data-csv \
  --outputs-dir outputs \
  --clean-db-path outputs/clintrace_clean.duckdb \
  --ledger-path outputs/provenance_ledger.json
```

## Launch Backend & Dashboard Locally

Open **two terminals** with `.venv` activated:

```bash
# Terminal 1 — FastAPI aggregate-only backend (http://127.0.0.1:8000)
.venv/bin/python -m clintrace.cli serve \
  --db-path outputs/clintrace_clean.duckdb \
  --host 127.0.0.1 \
  --port 8000
```

```bash
# Terminal 2 — Streamlit CohortProof dashboard (http://127.0.0.1:8501)
.venv/bin/streamlit run dashboard/app.py \
  --server.address 127.0.0.1 \
  --server.port 8501
```

Optional environment variable to point the dashboard at a non-default API URL:

```bash
CLINTRACE_API_URL=http://127.0.0.1:8000 .venv/bin/streamlit run dashboard/app.py
```

## Run Tests

```bash
.venv/bin/pytest -v
```

## Data Privacy Notice

Raw clinical CSV datasets (`*.csv`), generated DuckDB stores (`outputs/*.duckdb`), JSON reports (`outputs/*.json`), and local secret keys (`secrets/pseudonym.key`) are Git-ignored and must **never** be committed or uploaded.
