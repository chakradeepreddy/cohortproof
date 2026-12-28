# CohortProof

> **Every cohort. Every transformation. Every claim — traceable.**

Privacy-first clinical data engineering, provenance, data quality, and research intelligence platform built for Dumroo Hackathon 2026 (Problem 3: Mini Clinical Data Platform).

> **Note:** Previously developed under the working name *ClinTrace*. Internal package, CLI module (`python -m clintrace.cli`), database filenames (`clintrace_staging.duckdb`, `clintrace_clean.duckdb`), and environment variables (`CLINTRACE_PSEUDO_KEY`, `CLINTRACE_API_URL`) remain unchanged for technical compatibility.

## Architecture Overview

1. **Ingestion (`clintrace/ingestion.py`)** — Validates CSV headers/schemas, loads all 4 clinical CSVs verbatim into restricted DuckDB staging, checks patient FK integrity, removes/logs exact duplicates, preserves semantic variants, and records every rejection safely.
2. **Normalization (`clintrace/normalization.py`)** — Literal calendar-date standardization (`YYYY-MM-DD`, zero timezone shift), RxNorm generic mapping, unit-aware lab rules (Globulin/eGFR safety separation, ALP/ALT/AST/Free T4 synonyms, HbA1c precision), and full `rules_audit` tracking.
3. **Privacy Engine (`clintrace/privacy.py`)** — Local 256-bit secret key (`secrets/pseudonym.key`, Git-ignored), stable `HMAC-SHA256` pseudonymous patient IDs (`PT_<32hex>`), direct-identifier/free-text/demographic stripping into a separate minimized DuckDB (`outputs/clintrace_clean.duckdb`), derived `age_at_first_metformin`, and leak verification. *(Pseudonymization is NOT anonymization.)*
4. **Research Query Engine (`clintrace/research.py`)** — Transparent 5-CTE DuckDB SQL cross-checked by an independent pure-Python evaluator on the clean DB only (`66` qualifying patients on the supplied dataset).
5. **Aggregate Query API (`clintrace/api.py`, `clintrace/api_security.py`)** — Read-only FastAPI service enforcing an immutable minimum cohort threshold of `10`, omitting suppressed-group metadata and raw `min`/`max`, preserving lab unit separation, rate limiting, race-free DuckDB query timeouts, process-isolated research deadlines, an allowlisted `GET /provenance` endpoint, and a controlled synthetic demo endpoint (`POST /demo/run-sample-pipeline`).
6. **Provenance Ledger (`clintrace/provenance.py`)** — Schema `v1.3.0` strict-allowlist JSON audit ledger (`outputs/provenance_ledger.json`) with SHA-256 fingerprints, logical artifact label (`clean_database`), `SUCCESS`/`PARTIAL`/`FAILED` states, and full 4-table reconciliation across ingestion, normalization, and privacy.
7. **Synthetic Sample Pipeline (`clintrace/sample_demo.py`)** — Deterministic four-CSV synthetic dataset executed across all five real pipeline stages inside an isolated `spawn` child process with an ephemeral in-memory key and hard timeout/reap guarantees.
8. **Clinical Research Command Center (`dashboard/app.py`)** — Streamlit + Plotly interface connecting **exclusively** to the aggregate-only FastAPI service (including `GET /provenance` and `POST /demo/run-sample-pipeline`) with strict client-side response validation and zero local DB/artifact/secret dependency.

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

## Public Deployment Guide (Zero-Cost Manual Setup)

> **Status:** Cloud deployment is **not yet completed**. Follow these manual steps only after committing the Phase 10.2 changes and verifying tests pass. Never commit raw CSVs, staging DBs, clean DBs, secret keys, or tokens to the public repository.

### 1. Private GitHub Artifact Repository

Store deployment artifacts outside the public code repository in a **separate private GitHub repository**:

1. Create a new **Private** GitHub repository (for example, `<your-owner>/<private-artifacts-repo>`). Never make it public.
2. Upload **only** these two verified files to the repository root:
   - `clintrace_clean.duckdb`
   - `provenance_ledger.json`
   *(Never upload raw CSVs, `clintrace_staging.duckdb`, `secrets/pseudonym.key`, or stage reports.)*
3. Generate their SHA-256 checksums locally:
   ```bash
   # macOS
   shasum -a 256 outputs/clintrace_clean.duckdb outputs/provenance_ledger.json
   # Linux
   sha256sum outputs/clintrace_clean.duckdb outputs/provenance_ledger.json
   ```
4. Record the **immutable 40-character Git commit SHA** of the commit containing those two files. *(Using a branch name is supported but weaker because branches are mutable; `scripts/fetch_artifacts.py` emits a warning.)*
5. Create a GitHub **fine-grained Personal Access Token (PAT)**:
   - Resource owner: your account/org.
   - Repository access: **Only select repositories** → your private artifact repo.
   - Permissions: **Repository permissions → Contents → Read-only**.
   - Store the token only in your hosting provider's encrypted environment-variable settings.

### 2. Backend Service — Render Free Web Service

Create a **Web Service** connected to this repository:

- **Python version:** `3.13.5` (pinned in `.python-version`).
- **Build command:**
  ```bash
  pip install -r requirements-api.txt
  ```
- **Start command:**
  ```bash
  python scripts/fetch_artifacts.py && uvicorn clintrace.api:get_default_app --factory --host 0.0.0.0 --port $PORT
  ```
  Startup fails closed if artifact retrieval, SHA-256 verification (`hmac.compare_digest`), or clean DuckDB schema validation fails.

#### Required Render Environment Variables

| Variable | Value / Format | Purpose |
| --- | --- | --- |
| `CLINTRACE_ARTIFACT_REPO` | `<owner>/<private-repo>` | Private GitHub repository holding deployment artifacts |
| `CLINTRACE_ARTIFACT_REF` | `<40-char commit SHA>` | Immutable commit reference (strongly preferred over branch name) |
| `CLINTRACE_ARTIFACT_TOKEN` | `<fine-grained PAT>` | Read-only Contents token (mark as secret; never placed in URLs/logs) |
| `CLINTRACE_CLEAN_DB_SHA256` | `<64-char hex SHA-256>` | Expected checksum of `clintrace_clean.duckdb` |
| `CLINTRACE_PROVENANCE_SHA256` | `<64-char hex SHA-256>` | Expected checksum of `provenance_ledger.json` |
| `CLINTRACE_ARTIFACTS_DIR` | e.g. `/tmp/cohortproof_artifacts` | Destination directory outside source tree for downloaded artifacts |
| `CLINTRACE_CLEAN_DB_PATH` | `<CLINTRACE_ARTIFACTS_DIR>/clintrace_clean.duckdb` | Clean DuckDB path opened strictly read-only |
| `CLINTRACE_PROVENANCE_PATH` | `<CLINTRACE_ARTIFACTS_DIR>/provenance_ledger.json` | Ledger JSON served through strict allowlist at `GET /provenance` |

#### Optional Backend Environment Variables

| Variable | Default | Notes |
| --- | --- | --- |
| `CLINTRACE_ARTIFACT_TIMEOUT_SECONDS` | `60` | Download timeout in seconds (max `300`) |
| `CLINTRACE_QUERY_TIMEOUT_SECONDS` | `5.0` | DuckDB aggregate & isolated research query deadline (max `30.0`) |
| `CLINTRACE_TRUST_PROXY_HEADERS` | `0` | Leave disabled (`0`) unless verified behind a single trusted reverse proxy |
| `CLINTRACE_TRUSTED_PROXY_CIDRS` | *(empty)* | Comma-separated proxy CIDR(s); required if `CLINTRACE_TRUST_PROXY_HEADERS=1`. Only the rightmost entry of a single `X-Forwarded-For` header is trusted |

> **Atomicity note:** `scripts/fetch_artifacts.py` downloads, verifies, fsyncs, and `chmod 0444`s both files before promotion, using rollback-safe sequential `os.replace()` calls with backup preservation on incomplete rollback. Because POSIX cannot swap two separate filenames in a single atomic syscall, re-running the fetcher restores consistency after an abrupt kill/power loss.

### 3. Frontend — Streamlit Community Cloud

1. Deploy from this repository with **Main file path:** `dashboard/app.py` and Python `3.13.5`.
2. Dependencies are resolved automatically from `requirements.txt` (which reuses `-r requirements-api.txt`).
3. Configure `CLINTRACE_API_URL` to your deployed backend base URL (`https://...`, no trailing slash) using either:
   - Environment variable `CLINTRACE_API_URL`, **or**
   - Streamlit Cloud **App Settings → Secrets** (TOML):
     ```toml
     CLINTRACE_API_URL = "https://<your-backend-host>"
     ```
   *(Resolution order: `CLINTRACE_API_URL` env var → `st.secrets["CLINTRACE_API_URL"]` → local fallback `http://127.0.0.1:8000`.)*
4. The frontend reads **no** local DuckDB files, provenance files, or secrets. Remote API calls use a `45s` timeout (`55s` for the synthetic demo) and `trust_env=True`; loopback calls use `8s` (`30s` demo) and `trust_env=False`.
5. **Free-tier cold starts:** Render Free services sleep after inactivity. The first request after idle may take up to a minute; the dashboard displays a neutral `API SNAPSHOT` status and retryable wake-up banner only on remote connect/timeout/generic `502`/`503`/`504` responses.

### 4. Controlled Synthetic Demo (`POST /demo/run-sample-pipeline`)

- Triggered from the **Overview** page's **Run Synthetic Pipeline Demo** button or via an empty `POST /demo/run-sample-pipeline`.
- Runs a **fixed, fictional four-CSV dataset** (`18` synthetic patients, `12` qualifying) through all five real pipeline stages in an isolated `spawn` child process with an **ephemeral in-memory HMAC key** and hard timeout/reap enforcement.
- Strictly rejects query parameters, file uploads, and non-empty request bodies (bounded streaming check). Arbitrary public CSV uploads and SQL execution are **not** supported.
- Results are labeled `SYNTHETIC DEMO RUN` / `NOT REFERENCE DATASET` and never modify the reference database or provenance ledger.

### 5. Troubleshooting Common Deployment Failures

| Symptom | Likely Cause | Resolution |
| --- | --- | --- |
| `[CONFIG_MISSING]` / `[CONFIG_INVALID]` at Render boot | Missing or malformed `CLINTRACE_ARTIFACT_*` env var | Verify all 8 required env vars, `owner/name` format, 40-char commit SHA, and 64-hex SHA-256 values |
| Authentication failure / HTTP `401`/`403`/`404` from GitHub API | Expired PAT, wrong repo access, or missing Contents read permission | Regenerate fine-grained PAT scoped solely to the private artifact repo with **Contents: Read-only** |
| Checksum mismatch (`CHECKSUM_MISMATCH`) | Stale SHA-256 env var or modified file on branch | Recompute SHA-256 locally, confirm committed bytes match, and pin `CLINTRACE_ARTIFACT_REF` to the exact commit SHA |
| Backend startup failure (`_validate_api_db`) | Symlinked DB path, missing file, or staging DB supplied instead of clean DB | Ensure `CLINTRACE_CLEAN_DB_PATH` points to the verified `clintrace_clean.duckdb` downloaded by `fetch_artifacts.py` |
| `PROVENANCE_UNAVAILABLE` (`503`) / `PROVENANCE_INVALID` (`500`) | Missing or tampered `provenance_ledger.json` | Confirm `CLINTRACE_PROVENANCE_PATH` points to the downloaded v1.3.0 ledger |
| Dashboard shows `WAKING UP` / timeout after idle | Render Free instance sleeping (cold start) | Wait ~30–60 seconds and click **Retry Connection** |
| HTTP `429 RATE_LIMITED` | Exceeded per-scope rate limit (demo is limited to `2` req / `60s`) | Respect the `Retry-After` header before retrying |

## Data Privacy Notice

Raw clinical CSV datasets (`*.csv`), generated DuckDB stores (`outputs/*.duckdb`), JSON reports (`outputs/*.json`), local secret keys (`secrets/pseudonym.key`), environment files (`.env`, `.env.*` except `.env.example`), and Streamlit secrets (`.streamlit/secrets.toml`) are Git-ignored and must **never** be committed or uploaded.

**Privacy boundary:** Pseudonymization (`HMAC-SHA256`) is **NOT** anonymization. Stable pseudonyms remain linkable across tables with the same secret key. Aggregate-only API access and the immutable minimum cohort threshold (`10`) are mandatory; single-query suppression reduces direct small-cell disclosure but does not eliminate all overlapping-query differencing attacks.
