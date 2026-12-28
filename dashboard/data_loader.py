"""Pure-Python data loaders for the CohortProof dashboard.

Strictly separates network/file loading and privacy-safe state modeling from
Streamlit rendering so every failure mode is deterministic and unit-testable.

Guarantees:
- Never hardcodes real-data metrics or substitutes fake fallback data.
- Validates provenance ledgers with `clintrace.provenance.validate_ledger()`.
- Handles API unreachable, HTTP 403 suppression, HTTP 422 validation errors,
  HTTP 500 safe errors, missing ledger, invalid JSON, schema failures,
  empty datasets, and missing optional fields cleanly.
- Never reads restricted CSVs, staging DBs, or secret keys.
"""

from __future__ import annotations

import ipaddress
import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx

from clintrace.provenance import (
    DEFAULT_PROVENANCE_LEDGER_PATH,
    ProvenanceValidationError,
    validate_ledger,
)

DEFAULT_API_BASE_URL = os.environ.get("CLINTRACE_API_URL", "http://127.0.0.1:8000").rstrip("/")
DEFAULT_REQUEST_TIMEOUT = 8.0


@dataclass(frozen=True)
class LedgerLoadResult:
    """Validated provenance ledger state (never fabricates missing data)."""

    status: str  # "OK" | "MISSING" | "INVALID"
    data: dict[str, Any] | None = None
    error_code: str | None = None
    error_message: str | None = None

    @property
    def is_available(self) -> bool:
        return self.status == "OK" and self.data is not None

    @property
    def overall_status(self) -> str:
        if not self.is_available:
            return "UNAVAILABLE"
        return str(self.data.get("pipeline_integrity", {}).get("overall_status", "UNKNOWN"))


@dataclass(frozen=True)
class ApiResult:
    """Normalized outcome of a FastAPI call."""

    status: str  # "OK" | "SUPPRESSED" | "INVALID_PARAMS" | "UNAVAILABLE" | "ERROR"
    data: dict[str, Any] | None = None
    http_status: int | None = None
    error_code: str | None = None
    error_message: str | None = None
    min_cohort_size: int | None = None


@dataclass(frozen=True)
class DashboardSnapshot:
    """Safe snapshot combining ledger state and core read-only API checks."""

    ledger: LedgerLoadResult
    health: ApiResult
    privacy_policy: ApiResult
    research: ApiResult
    api_base_url: str
    warnings: list[str] = field(default_factory=list)


def load_provenance_ledger(
    ledger_path: Path | str = DEFAULT_PROVENANCE_LEDGER_PATH,
) -> LedgerLoadResult:
    """Load and strictly validate `outputs/provenance_ledger.json`."""
    path = Path(ledger_path)
    if not path.exists() or not path.is_file():
        return LedgerLoadResult(
            status="MISSING",
            error_code="LEDGER_MISSING",
            error_message=(
                "No provenance ledger was found at the configured path. "
                "Run `python -m clintrace.cli provenance` to generate one."
            ),
        )

    try:
        raw_text = path.read_text(encoding="utf-8")
        payload = json.loads(raw_text)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return LedgerLoadResult(
            status="INVALID",
            error_code="LEDGER_MALFORMED_JSON",
            error_message="The provenance ledger file could not be parsed as valid UTF-8 JSON.",
        )

    if not isinstance(payload, dict):
        return LedgerLoadResult(
            status="INVALID",
            error_code="LEDGER_INVALID_TYPE",
            error_message="The provenance ledger root must be a JSON object.",
        )

    try:
        validate_ledger(payload)
    except ProvenanceValidationError as exc:
        return LedgerLoadResult(
            status="INVALID",
            error_code="LEDGER_SCHEMA_INVALID",
            error_message=f"Provenance ledger failed integrity validation: {exc}",
        )

    return LedgerLoadResult(status="OK", data=payload)


def is_loopback_url(url: str) -> bool:
    """Return True when `url` targets a loopback host (`localhost`, `127.0.0.0/8`, `::1`).

    Loopback requests bypass external environment HTTP proxies (`trust_env=False`)
    so local FastAPI calls are never intercepted with proxy HTTP 400 errors, while
    remote API hosts keep `trust_env=True` for legitimate corporate proxy configs.
    """
    try:
        hostname = urlparse(url).hostname
    except ValueError:
        return False
    if not hostname:
        return False
    normalized = hostname.strip().lower().rstrip(".")
    if normalized == "localhost":
        return True
    try:
        return ipaddress.ip_address(normalized).is_loopback
    except ValueError:
        return False


def _safe_error_detail(response: httpx.Response) -> tuple[str | None, str | None, int | None]:
    """Extract safe structured error metadata from FastAPI responses."""
    try:
        body = response.json()
    except ValueError:
        return None, None, None
    if not isinstance(body, dict):
        return None, None, None
    detail = body.get("detail") if isinstance(body.get("detail"), dict) else body
    code = detail.get("error") if isinstance(detail.get("error"), str) else None
    msg = detail.get("message") if isinstance(detail.get("message"), str) else None
    raw_min = detail.get("min_cohort_size")
    min_cs = raw_min if isinstance(raw_min, int) and not isinstance(raw_min, bool) else None
    return code, msg, min_cs


class ClinTraceApiClient:
    """Thin HTTP client for the existing CohortProof aggregate-only FastAPI service."""

    def __init__(
        self,
        base_url: str = DEFAULT_API_BASE_URL,
        *,
        timeout: float = DEFAULT_REQUEST_TIMEOUT,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self._transport = transport

    @property
    def trust_env(self) -> bool:
        """Bypass env proxies for loopback hosts; preserve them for remote API hosts."""
        return not is_loopback_url(self.base_url)

    def _get(self, path: str, params: dict[str, Any] | None = None) -> ApiResult:
        clean_params = {k: v for k, v in (params or {}).items() if v is not None and v != ""}
        url = f"{self.base_url}{path}"
        try:
            with httpx.Client(
                timeout=self.timeout,
                transport=self._transport,
                trust_env=self.trust_env,
            ) as client:
                response = client.get(url, params=clean_params)
        except httpx.RequestError:
            return ApiResult(
                status="UNAVAILABLE",
                error_code="API_UNREACHABLE",
                error_message=(
                    f"Unable to reach the CohortProof Query API at {self.base_url}. "
                    "Start the backend with `python -m clintrace.cli serve`."
                ),
            )

        if response.status_code == 200:
            try:
                data = response.json()
            except ValueError:
                return ApiResult(
                    status="ERROR",
                    http_status=200,
                    error_code="INVALID_API_JSON",
                    error_message="API returned non-JSON content.",
                )
            if not isinstance(data, dict):
                return ApiResult(
                    status="ERROR",
                    http_status=200,
                    error_code="INVALID_API_PAYLOAD",
                    error_message="API returned an unexpected payload structure.",
                )
            return ApiResult(status="OK", data=data, http_status=200)

        err_code, err_msg, min_cs = _safe_error_detail(response)
        if response.status_code == 403 and err_code == "COHORT_SUPPRESSED":
            return ApiResult(
                status="SUPPRESSED",
                http_status=403,
                error_code="COHORT_SUPPRESSED",
                error_message=err_msg
                or "Cohort refused under minimum privacy threshold policy.",
                min_cohort_size=min_cs,
            )
        if response.status_code == 422:
            return ApiResult(
                status="INVALID_PARAMS",
                http_status=422,
                error_code=err_code or "INVALID_QUERY_PARAMETERS",
                error_message=err_msg or "One or more query parameters were rejected.",
            )
        return ApiResult(
            status="ERROR",
            http_status=response.status_code,
            error_code=err_code or f"HTTP_{response.status_code}",
            error_message=err_msg or f"API request failed with HTTP {response.status_code}.",
        )

    def get_health(self) -> ApiResult:
        return self._get("/health")

    def get_privacy_policy(self) -> ApiResult:
        return self._get("/privacy/policy")

    def get_research_result(self) -> ApiResult:
        return self._get("/research/metformin-hba1c")

    def get_diagnoses(
        self,
        *,
        code: str | None = None,
        search: str | None = None,
        limit: int = 25,
    ) -> ApiResult:
        return self._get(
            "/aggregate/diagnoses",
            {"code": code, "search": search, "limit": limit},
        )

    def get_medications(
        self,
        *,
        code: str | None = None,
        generic_name: str | None = None,
        search: str | None = None,
        limit: int = 25,
    ) -> ApiResult:
        return self._get(
            "/aggregate/medications",
            {"code": code, "generic_name": generic_name, "search": search, "limit": limit},
        )

    def get_labs(
        self,
        *,
        code: str | None = None,
        unit: str | None = None,
        gt: float | None = None,
        lt: float | None = None,
        limit: int = 25,
    ) -> ApiResult:
        return self._get(
            "/aggregate/labs",
            {"code": code, "unit": unit, "gt": gt, "lt": lt, "limit": limit},
        )


def load_dashboard_snapshot(
    *,
    ledger_path: Path | str = DEFAULT_PROVENANCE_LEDGER_PATH,
    api_base_url: str = DEFAULT_API_BASE_URL,
    transport: httpx.BaseTransport | None = None,
) -> DashboardSnapshot:
    """Collect a fresh, non-cached snapshot of ledger and live API status."""
    client = ClinTraceApiClient(api_base_url, transport=transport)
    ledger = load_provenance_ledger(ledger_path)
    health = client.get_health()
    if health.status == "OK":
        privacy_policy = client.get_privacy_policy()
        research = client.get_research_result()
    else:
        unavailable = ApiResult(
            status="UNAVAILABLE",
            error_code="API_UNREACHABLE",
            error_message=health.error_message,
        )
        privacy_policy = unavailable
        research = unavailable

    warnings: list[str] = []
    if not ledger.is_available:
        warnings.append(ledger.error_message or "Provenance ledger unavailable.")
    if health.status != "OK":
        warnings.append(health.error_message or "Query API unavailable.")

    return DashboardSnapshot(
        ledger=ledger,
        health=health,
        privacy_policy=privacy_policy,
        research=research,
        api_base_url=api_base_url,
        warnings=warnings,
    )


def friendly_ledger_label(ledger_path: Path | str) -> str:
    """Return a privacy-safe display label without leaking local paths or usernames."""
    try:
        resolved = Path(ledger_path).expanduser().resolve()
        default_resolved = DEFAULT_PROVENANCE_LEDGER_PATH.expanduser().resolve()
        if resolved == default_resolved:
            return "Project provenance ledger"
    except OSError:
        pass
    return "Custom provenance ledger"


def format_int(value: Any) -> str:
    """Format strict non-bool integers with thousands separators, else em-dash."""
    if isinstance(value, int) and not isinstance(value, bool):
        return f"{value:,}"
    return "—"


def safe_get(mapping: dict[str, Any] | None, *keys: str, default: Any = None) -> Any:
    """Safely traverse nested dicts without raising on missing optional fields."""
    cur: Any = mapping
    for key in keys:
        if not isinstance(cur, dict) or key not in cur:
            return default
        cur = cur[key]
    return cur if cur is not None else default
