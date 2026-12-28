"""Security, rate-limiting, timeout, and public-serialization helpers for CohortProof API.

Design boundaries:
- Rate limiting is thread-safe, memory-bounded, and keyed by per-instance HMAC-SHA256
  digests of client identifiers (plaintext IPs are never stored in limiter state).
- Active client buckets are NEVER evicted to satisfy capacity limits: once
  `max_clients_per_scope` tracked clients are active (after full expired-entry pruning),
  new unknown-to-table clients share a single restrictive `"__overflow__"` bucket so
  capacity flooding cannot reset an active client's quota.
- `X-Forwarded-For` is ignored unless BOTH `trust_proxy_headers=True` AND the direct
  socket peer (`request.client.host`) belongs to explicitly configured
  `trusted_proxy_cidrs`. When trusted, ONLY the single rightmost entry of a single
  `X-Forwarded-For` header is parsed — malformed rightmost entries never fall back
  to earlier client-controlled entries.
- Render deployment prerequisite before enabling `CLINTRACE_TRUST_PROXY_HEADERS=1`:
  verify (1) the actual internal direct peer CIDR(s) observed in `request.client.host`
  for `CLINTRACE_TRUSTED_PROXY_CIDRS`, (2) that Render is the single trusted edge
  appending the client IP as the rightmost `X-Forwarded-For` entry, and (3) that no
  additional untrusted proxy sits between Render and the client.
- DuckDB read-only aggregate timeouts use `con.interrupt()` coordinated with a lock and
  event so the timer never interrupts a closed connection and never leaks threads.
- Research query timeouts execute untouched `clintrace.research.run_research_query()`
  inside a `spawn` child process so deadline expiration genuinely terminates and reaps
  the executing process (failing closed if termination cannot be confirmed).
- Public provenance and sample-demo serializers apply strict explicit allowlists on top
  of `validate_ledger()` — never returning raw ledger JSON or arbitrary extra keys.
"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import math
import multiprocessing
import multiprocessing.connection
import os
import secrets
import threading
import time
from collections import deque
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TypeVar

import duckdb
from fastapi import Request

from clintrace.config import MIN_COHORT_SIZE
from clintrace.provenance import CLEAN_DB_ARTIFACT_LABEL, validate_ledger
from clintrace.research import run_research_query

T = TypeVar("T")
IPNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network

UNKNOWN_CLIENT_KEY = "__unknown__"
OVERFLOW_CLIENT_KEY = "__overflow__"
DEFAULT_QUERY_TIMEOUT_SECONDS = 5.0
MAX_QUERY_TIMEOUT_SECONDS = 30.0
DEFAULT_DUCKDB_MEMORY_LIMIT = "256MB"
DEFAULT_DUCKDB_THREADS = 2
MAX_PROVENANCE_BYTES = 2 * 1024 * 1024  # 2 MiB safety cap

_RESEARCH_REAP_GRACE_SECONDS = 1.0
_RESEARCH_KILL_REAP_TIMEOUT_SECONDS = 3.0

DEFAULT_RATE_LIMITS: dict[str, tuple[int, float, int, int]] = {
    # scope: (max_requests, window_seconds, unknown_max_requests, overflow_max_requests)
    "aggregate": (30, 60.0, 15, 5),
    "research": (15, 60.0, 5, 2),
    "provenance": (30, 60.0, 10, 5),
    "demo": (2, 60.0, 1, 1),
}


class QueryTimeoutError(TimeoutError):
    """Raised when a read-only DuckDB or research query exceeds its execution budget."""


class ResearchTerminationError(RuntimeError):
    """Raised when a timed-out research child process cannot be confirmed stopped/reaped."""


class ResearchExecutionError(RuntimeError):
    """Raised when the isolated research child process exits unsuccessfully."""


class PublicSerializationError(ValueError):
    """Raised when a provenance ledger or sample result fails strict public validation."""


def parse_bool_env(name: str, default: bool = False) -> bool:
    """Parse a boolean environment flag conservatively."""
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    norm = raw.strip().lower()
    if norm in {"1", "true", "yes", "on"}:
        return True
    if norm in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f"Invalid boolean value for {name}.")


def parse_timeout_env(
    name: str,
    *,
    default: float = DEFAULT_QUERY_TIMEOUT_SECONDS,
    max_value: float = MAX_QUERY_TIMEOUT_SECONDS,
) -> float:
    """Parse a positive bounded timeout environment value."""
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = float(raw.strip())
    except ValueError as exc:
        raise ValueError(f"Invalid numeric timeout for {name}.") from exc
    if not math.isfinite(value) or value <= 0.0 or value > max_value:
        raise ValueError(f"Timeout {name} must be > 0 and <= {max_value}.")
    return value


def parse_trusted_proxy_cidrs(raw: str | None) -> tuple[IPNetwork, ...]:
    """Parse comma-separated CIDR networks for explicitly trusted reverse proxies."""
    if raw is None or not raw.strip():
        return ()
    networks: list[IPNetwork] = []
    for item in raw.split(","):
        token = item.strip()
        if not token:
            continue
        try:
            networks.append(ipaddress.ip_network(token, strict=False))
        except ValueError as exc:
            raise ValueError("Invalid CIDR entry in trusted proxy configuration.") from exc
    return tuple(networks)


def _parse_ip(raw: str | None) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    if not raw:
        return None
    candidate = raw.strip()
    if not candidate or "%" in candidate or any(ch.isspace() for ch in candidate):
        return None
    try:
        return ipaddress.ip_address(candidate)
    except ValueError:
        return None


def _is_trusted_peer(
    peer: ipaddress.IPv4Address | ipaddress.IPv6Address | None,
    trusted_proxy_cidrs: Sequence[IPNetwork],
) -> bool:
    if peer is None or not trusted_proxy_cidrs:
        return False
    return any(peer in net for net in trusted_proxy_cidrs)


def resolve_client_ip(
    request: Request,
    *,
    trust_proxy_headers: bool,
    trusted_proxy_cidrs: Sequence[IPNetwork] = (),
) -> str:
    """Resolve client IP safely without trusting arbitrary peers or malformed XFF chains.

    `X-Forwarded-For` is honored ONLY when:
    1. `trust_proxy_headers=True`, AND
    2. `trusted_proxy_cidrs` is non-empty, AND
    3. `request.client.host` is a valid IP contained in `trusted_proxy_cidrs`.
    In that case, there must be exactly one `X-Forwarded-For` header and ONLY its
    rightmost comma-separated entry is accepted; if missing, ambiguous, or malformed,
    returns `UNKNOWN_CLIENT_KEY` without scanning backwards to client-controlled hops.
    """
    client_host = request.client.host if request.client is not None else None
    direct_ip = _parse_ip(client_host)

    if trust_proxy_headers and _is_trusted_peer(direct_ip, trusted_proxy_cidrs):
        getlist = getattr(request.headers, "getlist", None)
        if callable(getlist):
            header_values = list(getlist("x-forwarded-for"))
        else:
            single = request.headers.get("x-forwarded-for")
            header_values = [single] if single is not None else []
        if len(header_values) != 1:
            return UNKNOWN_CLIENT_KEY
        raw_xff = header_values[0]
        if not raw_xff or not raw_xff.strip():
            return UNKNOWN_CLIENT_KEY
        parts = [part.strip() for part in raw_xff.split(",")]
        rightmost = parts[-1]
        parsed_rightmost = _parse_ip(rightmost)
        return str(parsed_rightmost) if parsed_rightmost is not None else UNKNOWN_CLIENT_KEY

    return str(direct_ip) if direct_ip is not None else UNKNOWN_CLIENT_KEY


@dataclass(frozen=True)
class RateLimitPolicy:
    max_requests: int
    window_seconds: float
    unknown_max_requests: int
    overflow_max_requests: int | None = None

    @property
    def effective_overflow_max_requests(self) -> int:
        if self.overflow_max_requests is not None:
            return self.overflow_max_requests
        return min(self.unknown_max_requests, max(1, self.max_requests // 4))


class BoundedRateLimiter:
    """Thread-safe, memory-bounded sliding-window rate limiter with non-evicting active quotas.

    - Stores only per-instance HMAC-SHA256 digests of client identifiers.
    - Prunes ALL expired buckets across the scope map (never assuming insertion order
      equals expiration order).
    - NEVER evicts active client buckets when capacity is reached; instead routes new
      clients into a shared conservative `"__overflow__"` bucket so flooding cannot
      reset an active client's quota.
    - Total memory per scope is strictly bounded at `max_clients_per_scope + 2`
      (tracked clients + `"__unknown__"` + `"__overflow__"`).
    """

    def __init__(
        self,
        policies: dict[str, RateLimitPolicy] | None = None,
        *,
        max_clients_per_scope: int = 4096,
        clock: Callable[[], float] | None = None,
    ) -> None:
        if max_clients_per_scope < 1:
            raise ValueError("max_clients_per_scope must be >= 1.")
        self._policies: dict[str, RateLimitPolicy] = (
            dict(policies)
            if policies is not None
            else {
                scope: RateLimitPolicy(max_req, window_s, unknown_max, overflow_max)
                for scope, (max_req, window_s, unknown_max, overflow_max) in DEFAULT_RATE_LIMITS.items()
            }
        )
        self._max_clients_per_scope = max_clients_per_scope
        self._clock = clock or time.monotonic
        self._salt = secrets.token_bytes(32)
        self._lock = threading.Lock()
        self._unknown_key = self._hash_key(UNKNOWN_CLIENT_KEY)
        self._overflow_key = self._hash_key(OVERFLOW_CLIENT_KEY)
        self._buckets: dict[str, dict[str, deque[float]]] = {
            scope: {} for scope in self._policies
        }
        self._special_buckets: dict[str, dict[str, deque[float]]] = {
            scope: {} for scope in self._policies
        }

    def _hash_key(self, client_id: str) -> str:
        return hmac.new(self._salt, client_id.encode("utf-8"), hashlib.sha256).hexdigest()

    @staticmethod
    def _prune_map_expired(bucket_map: dict[str, deque[float]], cutoff: float) -> int:
        expired_keys: list[str] = []
        for k, ts_deque in bucket_map.items():
            while ts_deque and ts_deque[0] <= cutoff:
                ts_deque.popleft()
            if not ts_deque:
                expired_keys.append(k)
        for k in expired_keys:
            bucket_map.pop(k, None)
        return len(expired_keys)

    def prune_expired(self, scope: str) -> int:
        """Explicitly prune all expired tracked and special buckets for `scope`."""
        policy = self._policies[scope]
        with self._lock:
            cutoff = self._clock() - policy.window_seconds
            removed = self._prune_map_expired(self._buckets[scope], cutoff)
            removed += self._prune_map_expired(self._special_buckets[scope], cutoff)
            return removed

    def bucket_count(self, scope: str) -> int:
        """Return count of tracked regular client buckets for `scope`."""
        with self._lock:
            return len(self._buckets.get(scope, ()))

    def total_bucket_count(self, scope: str) -> int:
        """Return total stored buckets (tracked + unknown/overflow) for `scope`."""
        with self._lock:
            return len(self._buckets.get(scope, ())) + len(self._special_buckets.get(scope, ()))

    def stored_keys(self, scope: str) -> tuple[str, ...]:
        """Return opaque hashed keys stored for `scope` (for testing/audit only)."""
        with self._lock:
            return tuple(self._buckets.get(scope, ())) + tuple(self._special_buckets.get(scope, ()))

    def check(self, scope: str, client_id: str) -> tuple[bool, int]:
        """Check and consume one slot for `(scope, client_id)`.

        Returns `(allowed, retry_after_seconds)`.
        """
        policy = self._policies[scope]
        window = policy.window_seconds
        is_unknown = client_id == UNKNOWN_CLIENT_KEY
        client_hash = self._unknown_key if is_unknown else self._hash_key(client_id)

        with self._lock:
            now = self._clock()
            cutoff = now - window
            scope_map = self._buckets[scope]
            special_map = self._special_buckets[scope]

            if is_unknown:
                target_map = special_map
                key = self._unknown_key
                limit = policy.unknown_max_requests
                timestamps = target_map.get(key)
                if timestamps is None:
                    timestamps = deque()
                    target_map[key] = timestamps
            elif client_hash in scope_map:
                target_map = scope_map
                key = client_hash
                limit = policy.max_requests
                timestamps = scope_map[key]
            else:
                # Full expired-bucket scan before deciding whether capacity is truly full.
                self._prune_map_expired(scope_map, cutoff)
                if len(scope_map) < self._max_clients_per_scope:
                    target_map = scope_map
                    key = client_hash
                    limit = policy.max_requests
                    timestamps = deque()
                    scope_map[key] = timestamps
                else:
                    # Do NOT evict active client buckets; share restrictive overflow bucket.
                    target_map = special_map
                    key = self._overflow_key
                    limit = policy.effective_overflow_max_requests
                    timestamps = target_map.get(key)
                    if timestamps is None:
                        timestamps = deque()
                        target_map[key] = timestamps

            while timestamps and timestamps[0] <= cutoff:
                timestamps.popleft()

            if len(timestamps) >= limit:
                oldest = timestamps[0]
                retry_after = max(1, math.ceil((oldest + window) - now))
                return False, retry_after

            timestamps.append(now)
            return True, 0


def execute_duckdb_with_timeout(
    db_path: Path,
    query_fn: Callable[[duckdb.DuckDBPyConnection], T],
    *,
    timeout_seconds: float = DEFAULT_QUERY_TIMEOUT_SECONDS,
    memory_limit: str = DEFAULT_DUCKDB_MEMORY_LIMIT,
    threads: int = DEFAULT_DUCKDB_THREADS,
) -> T:
    """Execute a read-only DuckDB query with resource bounds and race-free interruption."""
    if not math.isfinite(timeout_seconds) or timeout_seconds <= 0.0:
        raise ValueError("timeout_seconds must be a positive finite number.")

    con = duckdb.connect(str(db_path), read_only=True)
    state_lock = threading.Lock()
    finished = False
    timed_out = threading.Event()

    def _on_timeout() -> None:
        with state_lock:
            if finished:
                return
            timed_out.set()
            try:
                con.interrupt()
            except Exception:
                pass

    timer = threading.Timer(timeout_seconds, _on_timeout)
    timer.daemon = True
    try:
        con.execute(f"SET memory_limit='{memory_limit}'")
        con.execute(f"SET threads={int(threads)}")
        timer.start()
        result = query_fn(con)
        with state_lock:
            if timed_out.is_set():
                raise QueryTimeoutError("Query execution exceeded the allowed timeout.")
            finished = True
        return result
    except duckdb.InterruptException:
        raise QueryTimeoutError("Query execution exceeded the allowed timeout.") from None
    finally:
        with state_lock:
            finished = True
        timer.cancel()
        if timer.is_alive():
            timer.join(timeout=1.0)
        con.close()


def _terminate_and_reap_process(proc: multiprocessing.process.BaseProcess) -> bool:
    """Terminate (escalating to SIGKILL) and conclusively reap a child process."""
    if proc.is_alive():
        try:
            proc.terminate()
        except ProcessLookupError:
            pass
        proc.join(timeout=_RESEARCH_REAP_GRACE_SECONDS)
        if proc.is_alive():
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            proc.join(timeout=_RESEARCH_KILL_REAP_TIMEOUT_SECONDS)
    else:
        proc.join(timeout=_RESEARCH_KILL_REAP_TIMEOUT_SECONDS)
    return not proc.is_alive() and proc.exitcode is not None


def _research_child_worker(
    db_path_str: str,
    conn: multiprocessing.connection.Connection,
) -> None:
    """Execute untouched `run_research_query()` inside an isolated child process."""
    try:
        report = run_research_query(db_path=Path(db_path_str), report_path=None)
        payload = {
            "research_question": report.research_question,
            "clinical_codes": report.clinical_codes,
            "qualifying_patient_count": int(report.qualifying_patient_count),
            "verification_agreed": bool(report.verification_agreed),
            "verification_method": report.verification_method,
            "observational_disclaimer": report.observational_disclaimer,
            "pipeline_version": report.pipeline_version,
        }
        conn.send(payload)
    except Exception:
        try:
            conn.send({"_error": "RESEARCH_QUERY_FAILED"})
        except Exception:
            pass
        raise SystemExit(1)
    finally:
        try:
            conn.close()
        except Exception:
            pass


def run_research_with_timeout(
    db_path: Path,
    *,
    timeout_seconds: float = DEFAULT_QUERY_TIMEOUT_SECONDS,
    _worker_target: Any | None = None,
) -> dict[str, Any]:
    """Run `run_research_query()` in a killable `spawn` child process with hard deadline.

    Guarantees:
    - Does not modify `clintrace/research.py`.
    - Terminates and conclusively reaps the child process on timeout (`QueryTimeoutError`).
    - Fails closed (`ResearchTerminationError`) if termination/reaping cannot be confirmed.
    - Returns only minimal safe public research fields (never intermediate diagnostics,
      paths, or tracebacks).
    """
    if not math.isfinite(timeout_seconds) or timeout_seconds <= 0.0:
        raise ValueError("timeout_seconds must be a positive finite number.")

    ctx = multiprocessing.get_context("spawn")
    parent_conn, child_conn = ctx.Pipe(duplex=False)
    target = _worker_target or _research_child_worker
    proc: multiprocessing.process.BaseProcess | None = None
    termination_attempted = False
    child_stopped = True
    try:
        proc = ctx.Process(
            target=target,
            args=(str(db_path), child_conn),
            daemon=True,
        )
        child_stopped = False
        proc.start()
        child_conn.close()
        proc.join(timeout=float(timeout_seconds))

        if proc.is_alive():
            termination_attempted = True
            if not _terminate_and_reap_process(proc):
                raise ResearchTerminationError("Research worker could not be confirmed terminated.")
            child_stopped = True
            raise QueryTimeoutError("Research query exceeded the allowed timeout and was terminated.")

        termination_attempted = True
        if not _terminate_and_reap_process(proc):
            raise ResearchTerminationError("Research worker could not be confirmed reaped.")
        child_stopped = True

        if proc.exitcode != 0:
            raise ResearchExecutionError("Research query failed during isolated execution.")
        if not parent_conn.poll(0.1):
            raise ResearchExecutionError("Research query exited without returning a result.")
        payload = parent_conn.recv()
        if not isinstance(payload, dict) or "_error" in payload:
            raise ResearchExecutionError("Research query reported an execution failure.")
        return payload
    finally:
        if not child_stopped and proc is not None and proc.pid is not None and not termination_attempted:
            termination_attempted = True
            _terminate_and_reap_process(proc)
        try:
            child_conn.close()
        except Exception:
            pass
        try:
            parent_conn.close()
        except Exception:
            pass


def serialize_public_provenance(ledger: dict[str, Any]) -> dict[str, Any]:
    """Validate and project a provenance ledger to an explicit public allowlist.

    Never returns raw ledger JSON, `run_id`, raw filenames, filesystem paths, or extra keys.
    Defense in depth: suppresses `qualifying_patient_count` if below `min_cohort_size`.
    """
    try:
        validate_ledger(ledger)
    except Exception:
        raise PublicSerializationError("Provenance ledger failed validation.") from None

    rm = ledger["run_metadata"]
    ing = ledger["source_ingestion"]
    norm = ledger["normalization"]
    priv = ledger["privacy"]
    rv = ledger["research_verification"]
    pi = ledger["pipeline_integrity"]
    cfg = rm["non_secret_config"]
    metrics = norm["metrics"]

    output_fps = pi["output_artifact_fingerprints_sha256"]
    safe_output_fps = (
        {CLEAN_DB_ARTIFACT_LABEL: output_fps[CLEAN_DB_ARTIFACT_LABEL]}
        if isinstance(output_fps, dict) and CLEAN_DB_ARTIFACT_LABEL in output_fps
        else {}
    )

    min_cohort = int(rv["min_cohort_size"])
    raw_count = rv["qualifying_patient_count"]
    is_suppressed = bool(rv["suppressed"]) or (
        isinstance(raw_count, int) and not isinstance(raw_count, bool) and raw_count < min_cohort
    )
    safe_count = None if is_suppressed else raw_count

    metrics_out = (
        {
            "date_normalization_rows_by_table": dict(metrics["date_normalization_rows_by_table"]),
            "medication_exact_code_mapped_rows": int(metrics["medication_exact_code_mapped_rows"]),
            "medication_rule_cleaned_rows": int(metrics["medication_rule_cleaned_rows"]),
            "medication_ambiguous_brand_only_rows": int(metrics["medication_ambiguous_brand_only_rows"]),
            "unit_synonym_normalized_rows": int(metrics["unit_synonym_normalized_rows"]),
            "globulin_ambiguous_unit_flagged_rows": int(metrics["globulin_ambiguous_unit_flagged_rows"]),
            "egfr_distinct_definition_flagged_rows": int(metrics["egfr_distinct_definition_flagged_rows"]),
            "invalid_medication_stop_nulled_rows": int(metrics["invalid_medication_stop_nulled_rows"]),
            "invalid_condition_stop_nulled_rows": int(metrics["invalid_condition_stop_nulled_rows"]),
            "invalid_patient_deathdate_nulled_rows": int(metrics["invalid_patient_deathdate_nulled_rows"]),
            "literal_null_unit_coerced_rows": int(metrics["literal_null_unit_coerced_rows"]),
            "semantic_duplicate_variants_preserved": dict(metrics["semantic_duplicate_variants_preserved"]),
            "exact_duplicates_removed": int(metrics["exact_duplicates_removed"]),
        }
        if isinstance(metrics, dict)
        else {}
    )

    return {
        "schema_version": str(pi["ledger_schema_version"]),
        "overall_status": str(pi["overall_status"]),
        "pipeline_version": str(rm["pipeline_version"]),
        "generated_at_utc": str(rm["generated_at_utc"]),
        "completed_stages": list(pi["completed_stages"]),
        "failed_stage": pi["failed_stage"],
        "safe_error_category": pi["safe_error_category"],
        "fingerprints": {
            "config_sha256": rm["config_fingerprint_sha256"],
            "source_dataset_sha256": rm["source_dataset_fingerprint_sha256"],
            "output_artifacts_sha256": safe_output_fps,
        },
        "non_secret_config": {
            "pipeline_version": cfg["pipeline_version"],
            "min_cohort_size": int(cfg["min_cohort_size"]),
            "research_query_id": cfg["research_query_id"],
            "type_2_diabetes_snomed": cfg["type_2_diabetes_snomed"],
            "metformin_rxnorm": cfg["metformin_rxnorm"],
            "hba1c_loinc": cfg["hba1c_loinc"],
            "hba1c_unit": cfg["hba1c_unit"],
            "hba1c_strict_threshold": float(cfg["hba1c_strict_threshold"]),
            "min_adult_age": int(cfg["min_adult_age"]),
            "pseudonym_algorithm": cfg["pseudonym_algorithm"],
            "age_calculation_policy": cfg["age_calculation_policy"],
        },
        "ingestion_summary": {
            "stage_status": str(ing["stage_status"]),
            "conservation_checks_passed": bool(ing["conservation_checks_passed"]),
            "total_rows_read": ing["total_rows_read"],
            "total_rows_accepted": ing["total_rows_accepted"],
            "total_rows_rejected": ing["total_rows_rejected"],
            "files": [
                {
                    "table_name": str(f["table_name"]),
                    "schema_valid": bool(f["schema_valid"]),
                    "rows_read": int(f["rows_read"]),
                    "rows_accepted": int(f["rows_accepted"]),
                    "rows_rejected": int(f["rows_rejected"]),
                    "conservation_check_passed": bool(f["conservation_check_passed"]),
                    "rejection_counts_by_reason": dict(f["rejection_counts_by_reason"]),
                    "anomaly_counts_by_type": dict(f["anomaly_counts_by_type"]),
                }
                for f in ing.get("files", [])
            ],
        },
        "normalization_summary": {
            "stage_status": str(norm["stage_status"]),
            "conservation_checks_passed": bool(norm["conservation_checks_passed"]),
            "total_rows_in": norm["total_rows_in"],
            "total_rows_out": norm["total_rows_out"],
            "total_rows_rejected": norm["total_rows_rejected"],
            "tables": [
                {
                    "table_name": str(t["table_name"]),
                    "rows_in": int(t["rows_in"]),
                    "rows_out": int(t["rows_out"]),
                    "rows_rejected": int(t["rows_rejected"]),
                    "conservation_check_passed": bool(t["conservation_check_passed"]),
                    "rejection_counts": dict(t["rejection_counts"]),
                    "transformation_counts": dict(t["transformation_counts"]),
                }
                for t in norm.get("tables", [])
            ],
            "metrics": metrics_out,
        },
        "privacy_summary": {
            "stage_status": str(priv["stage_status"]),
            "classification": str(priv["classification"]),
            "is_anonymized": bool(priv["is_anonymized"]),
            "pseudonym_algorithm": str(priv["pseudonym_algorithm"]),
            "patients_pseudonymized": int(priv["patients_pseudonymized"]),
            "duplicate_pseudonyms_found": int(priv["duplicate_pseudonyms_found"]),
            "direct_identifier_columns_excluded_count": int(priv["direct_identifier_columns_excluded_count"]),
            "total_columns_excluded_across_tables_count": int(priv["total_columns_excluded_across_tables_count"]),
            "referential_integrity_passed": bool(priv["referential_integrity_passed"]),
            "schema_leakage_passed": bool(priv["schema_leakage_passed"]),
            "value_leakage_passed": bool(priv["value_leakage_passed"]),
            "secret_leakage_passed": bool(priv["secret_leakage_passed"]),
            "reproducibility_check_passed": bool(priv["reproducibility_check_passed"]),
            "min_cohort_size_policy": int(priv["min_cohort_size_policy"]),
            "table_reconciliation": [
                {
                    "norm_table": str(r["norm_table"]),
                    "norm_rows": int(r["norm_rows"]),
                    "clean_rows": int(r["clean_rows"]),
                    "matched": bool(r["matched"]),
                }
                for r in priv["table_reconciliation"]
            ],
        },
        "research_verification": {
            "stage_status": str(rv["stage_status"]),
            "query_id": str(rv["query_id"]),
            "pipeline_version": str(rv["pipeline_version"]),
            "sql_validation_status": str(rv["sql_validation_status"]),
            "independent_python_verification_status": str(rv["independent_python_verification_status"]),
            "methods_agreed": bool(rv["methods_agreed"]),
            "final_result_available": bool(rv["final_result_available"]) and not is_suppressed,
            "suppressed": is_suppressed,
            "qualifying_patient_count": safe_count,
            "min_cohort_size": min_cohort,
            "observational_disclaimer": str(rv["observational_disclaimer"]),
        },
        "integrity_note": str(pi["integrity_note"]),
    }


def serialize_public_sample_result(
    raw: dict[str, Any],
    *,
    min_cohort_size: int = MIN_COHORT_SIZE,
) -> dict[str, Any]:
    """Project `run_sample_pipeline()` output to an explicit safe public allowlist."""
    if not isinstance(raw, dict):
        raise PublicSerializationError("Sample pipeline result is malformed.")
    try:
        ledger_public = serialize_public_provenance(raw["provenance_ledger"])
        rr = raw["research_result"]
        ing = raw["ingestion_summary"]
        norm = raw["normalization_summary"]
        priv = raw["privacy_summary"]
    except PublicSerializationError:
        raise
    except (KeyError, TypeError):
        raise PublicSerializationError("Sample pipeline result is missing required fields.") from None

    effective_min = max(int(rr["min_cohort_size"]), int(min_cohort_size))
    raw_count = rr["qualifying_patient_count"]
    suppressed = bool(rr["suppressed"]) or (
        isinstance(raw_count, int) and not isinstance(raw_count, bool) and raw_count < effective_min
    )
    safe_count = None if suppressed else raw_count

    return {
        "run_mode": "SYNTHETIC_SAMPLE",
        "is_reference_dataset": False,
        "status": str(raw["status"]),
        "duration_seconds": round(float(raw["duration_seconds"]), 3),
        "privacy_key_source": "ephemeral_memory",
        "research_result": {
            "qualifying_patient_count": safe_count,
            "min_cohort_size": effective_min,
            "suppressed": suppressed,
            "methods_agreed": bool(rr["methods_agreed"]),
            "sql_validation_status": str(rr["sql_validation_status"]),
            "independent_python_verification_status": str(rr["independent_python_verification_status"]),
        },
        "ingestion_summary": {
            "total_rows_read": int(ing["total_rows_read"]),
            "total_rows_accepted": int(ing["total_rows_accepted"]),
            "total_rows_rejected": int(ing["total_rows_rejected"]),
            "conservation_checks_passed": bool(ing["conservation_checks_passed"]),
        },
        "normalization_summary": {
            "total_rows_in": int(norm["total_rows_in"]),
            "total_rows_out": int(norm["total_rows_out"]),
            "total_rows_rejected": int(norm["total_rows_rejected"]),
            "conservation_checks_passed": bool(norm["conservation_checks_passed"]),
            "invalid_medication_stop_nulled_rows": norm.get("invalid_medication_stop_nulled_rows"),
            "globulin_ambiguous_unit_flagged_rows": norm.get("globulin_ambiguous_unit_flagged_rows"),
            "literal_null_unit_coerced_rows": norm.get("literal_null_unit_coerced_rows"),
        },
        "privacy_summary": {
            "classification": str(priv["classification"]),
            "is_anonymized": bool(priv["is_anonymized"]),
            "pseudonym_algorithm": str(priv["pseudonym_algorithm"]),
            "patients_pseudonymized": int(priv["patients_pseudonymized"]),
            "duplicate_pseudonyms_found": int(priv["duplicate_pseudonyms_found"]),
            "table_reconciliation": [
                {
                    "norm_table": str(r["norm_table"]),
                    "norm_rows": int(r["norm_rows"]),
                    "clean_rows": int(r["clean_rows"]),
                    "matched": bool(r["matched"]),
                }
                for r in priv["table_reconciliation"]
            ],
        },
        "provenance_summary": ledger_public,
    }
