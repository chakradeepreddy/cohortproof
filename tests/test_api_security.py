"""Phase 10.2c security, provenance endpoint, rate-limiting, timeout, and demo API tests."""

from __future__ import annotations

import asyncio
import copy
import datetime as dt
import json
import os
import threading
import time
from pathlib import Path

import duckdb
import httpx
import pytest
from fastapi.testclient import TestClient

from clintrace import api as api_mod
from clintrace.api import (
    ENV_CLEAN_DB_PATH,
    ENV_PROVENANCE_PATH,
    ENV_QUERY_TIMEOUT_SECONDS,
    ENV_TRUSTED_PROXY_CIDRS,
    ENV_TRUST_PROXY_HEADERS,
    create_app,
    get_default_app,
)
from clintrace.api_security import (
    MAX_PROVENANCE_BYTES,
    UNKNOWN_CLIENT_KEY,
    BoundedRateLimiter,
    QueryTimeoutError,
    RateLimitPolicy,
    ResearchTerminationError,
    execute_duckdb_with_timeout,
    parse_trusted_proxy_cidrs,
    resolve_client_ip,
    run_research_with_timeout,
    serialize_public_provenance,
)
from clintrace.config import PROJECT_ROOT
from clintrace.ingestion import run_ingestion
from clintrace.normalization import run_normalization
from clintrace.privacy import run_privacy_engine
from clintrace.provenance import build_provenance_ledger
from clintrace.research import run_research_query
from clintrace.sample_demo import (
    SamplePipelineBusyError,
    SamplePipelineExecutionError,
    SamplePipelineTerminationError,
    SamplePipelineTimeoutError,
    write_synthetic_sample_dataset,
)


def _build_synth_env(tmp_path: Path) -> tuple[Path, Path, dict]:
    """Run all real pipeline stages on the fixed synthetic cohort inside `tmp_path`."""
    in_dir = write_synthetic_sample_dataset(tmp_path / "input")
    out_dir = tmp_path / "outputs"
    out_dir.mkdir()
    stg_db = out_dir / "stg.duckdb"
    clean_db = out_dir / "clean.duckdb"
    ledger_path = out_dir / "provenance_ledger.json"

    run_ingestion(in_dir, stg_db, out_dir / "ingestion_report.json")
    run_normalization(stg_db, out_dir / "normalization_report.json")
    run_privacy_engine(
        stg_db,
        clean_db,
        report_path=out_dir / "privacy_report.json",
        secret_key=bytes.fromhex("33" * 32),
    )
    run_research_query(clean_db, out_dir / "research_report.json")
    ledger = build_provenance_ledger(
        outputs_dir=out_dir,
        input_dir=in_dir,
        clean_db_path=clean_db,
        ledger_path=ledger_path,
    )
    return clean_db, ledger_path, ledger


def _fake_request(
    client_host: str | None = "203.0.113.10",
    xff: str | list[str] | None = None,
):
    class _Client:
        def __init__(self, host: str) -> None:
            self.host = host

    class _Headers:
        def __init__(self, values: list[str]) -> None:
            self._values = values

        def get(self, key: str, default=None):
            if key.lower() == "x-forwarded-for" and self._values:
                return self._values[0]
            return default

        def getlist(self, key: str):
            if key.lower() == "x-forwarded-for":
                return list(self._values)
            return []

    xff_list: list[str]
    if xff is None:
        xff_list = []
    elif isinstance(xff, list):
        xff_list = xff
    else:
        xff_list = [xff]

    class _Req:
        def __init__(self) -> None:
            self.client = _Client(client_host) if client_host is not None else None
            self.headers = _Headers(xff_list)

    return _Req()


def _hanging_research_worker(db_path_str: str, conn) -> None:
    """Block past deadline so test proves timeout terminates and reaps the child."""
    marker = Path(db_path_str).parent / "research_pid.txt"
    marker.write_text(str(os.getpid()), encoding="utf-8")
    time.sleep(30.0)


def _is_pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


# ---------------------------------------------------------------------------
# 1. Database & environment configuration
# ---------------------------------------------------------------------------


def test_env_path_overrides_local_defaults_and_read_only_safety(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clean_db, ledger_path, _ = _build_synth_env(tmp_path)

    # Env overrides respected by get_default_app().
    monkeypatch.setenv(ENV_CLEAN_DB_PATH, str(clean_db))
    monkeypatch.setenv(ENV_PROVENANCE_PATH, str(ledger_path))
    monkeypatch.setenv(ENV_TRUST_PROXY_HEADERS, "true")
    monkeypatch.setenv(ENV_TRUSTED_PROXY_CIDRS, "10.0.0.0/8")
    monkeypatch.setenv(ENV_QUERY_TIMEOUT_SECONDS, "4.0")
    client = TestClient(get_default_app())

    h = client.get("/health")
    assert h.status_code == 200
    assert h.json()["database_mode"] == "read_only"
    assert str(tmp_path) not in json.dumps(h.json())

    # Local defaults still work when env vars are absent.
    for var in (
        ENV_CLEAN_DB_PATH,
        ENV_PROVENANCE_PATH,
        ENV_TRUST_PROXY_HEADERS,
        ENV_TRUSTED_PROXY_CIDRS,
        ENV_QUERY_TIMEOUT_SECONDS,
    ):
        monkeypatch.delenv(var, raising=False)
    if (PROJECT_ROOT / "outputs" / "clintrace_clean.duckdb").exists():
        default_client = TestClient(get_default_app())
        assert default_client.get("/health").status_code == 200

    # Database connection used by timeout helper is strictly read-only.
    with pytest.raises(duckdb.InvalidInputException):
        execute_duckdb_with_timeout(
            clean_db,
            lambda con: con.execute("CREATE TABLE must_fail (x INT)"),
            timeout_seconds=5.0,
        )

    # Symlink DB path and traversal env config rejected safely.
    sym_db = tmp_path / "sym.duckdb"
    sym_db.symlink_to(clean_db)
    with pytest.raises(ValueError, match="symlink"):
        create_app(db_path=sym_db)

    monkeypatch.setenv(ENV_CLEAN_DB_PATH, str(tmp_path / "a" / ".." / "clean.duckdb"))
    with pytest.raises(ValueError, match="traversal"):
        get_default_app()

    # Removed DB after startup -> /health returns safe 503 with no path leakage.
    monkeypatch.delenv(ENV_CLEAN_DB_PATH, raising=False)
    c_removed = TestClient(create_app(db_path=clean_db, provenance_path=ledger_path))
    clean_db.unlink()
    h_down = c_removed.get("/health")
    assert h_down.status_code == 503
    assert str(tmp_path) not in json.dumps(h_down.json())


# ---------------------------------------------------------------------------
# 2. Rate limiting & trusted-proxy IP handling
# ---------------------------------------------------------------------------


def test_rate_limiter_429_retry_after_unknown_bucket_hashing_and_lru_bound(
    tmp_path: Path,
) -> None:
    clean_db, ledger_path, _ = _build_synth_env(tmp_path)
    policies = {
        "aggregate": RateLimitPolicy(max_requests=3, window_seconds=60.0, unknown_max_requests=1),
        "research": RateLimitPolicy(max_requests=2, window_seconds=60.0, unknown_max_requests=1),
        "provenance": RateLimitPolicy(max_requests=2, window_seconds=60.0, unknown_max_requests=1),
        "demo": RateLimitPolicy(max_requests=1, window_seconds=60.0, unknown_max_requests=1),
    }
    limiter = BoundedRateLimiter(policies, max_clients_per_scope=5)
    client = TestClient(
        create_app(db_path=clean_db, provenance_path=ledger_path, rate_limiter=limiter),
        client=("203.0.113.10", 50000),
    )

    # First 3 requests pass; 4th receives 429 + Retry-After header.
    for _ in range(3):
        assert client.get("/aggregate/diagnoses").status_code == 200
    r4 = client.get("/aggregate/diagnoses")
    assert r4.status_code == 429
    assert int(r4.headers["retry-after"]) >= 1
    assert r4.json()["error"] == "RATE_LIMITED"

    # Plaintext client IP must never be stored in limiter state.
    stored = limiter.stored_keys("aggregate")
    assert len(stored) == 1
    assert "203.0.113.10" not in stored[0]
    assert "testclient" not in stored[0]
    assert "127.0.0.1" not in stored[0]
    assert len(stored[0]) == 64

    # Unknown clients share one conservative bucket.
    assert limiter.check("research", UNKNOWN_CLIENT_KEY)[0] is True
    assert limiter.check("research", UNKNOWN_CLIENT_KEY)[0] is False

    # Spoofed X-Forwarded-For ignored when trust_proxy_headers=False.
    req_spoof = _fake_request("198.51.100.5", xff="203.0.113.1, 203.0.113.2")
    assert resolve_client_ip(req_spoof, trust_proxy_headers=False) == "198.51.100.5"
    # Even when trust_proxy_headers=True, empty CIDRs or untrusted peer ignore XFF!
    trusted_cidrs = parse_trusted_proxy_cidrs("10.0.0.0/8, 100.64.0.0/10")
    assert resolve_client_ip(req_spoof, trust_proxy_headers=True, trusted_proxy_cidrs=()) == "198.51.100.5"
    assert (
        resolve_client_ip(req_spoof, trust_proxy_headers=True, trusted_proxy_cidrs=trusted_cidrs)
        == "198.51.100.5"
    )
    # Trusted peer with valid single header uses RIGHTMOST entry.
    req_trusted = _fake_request("10.0.0.1", xff="1.1.1.1, 198.51.100.42")
    assert (
        resolve_client_ip(req_trusted, trust_proxy_headers=True, trusted_proxy_cidrs=trusted_cidrs)
        == "198.51.100.42"
    )
    # Trusted peer with malformed rightmost entry does NOT fall back to 1.1.1.1!
    req_bad_right = _fake_request("10.0.0.1", xff="1.1.1.1, not-an-ip")
    assert (
        resolve_client_ip(req_bad_right, trust_proxy_headers=True, trusted_proxy_cidrs=trusted_cidrs)
        == UNKNOWN_CLIENT_KEY
    )
    # Trusted peer with missing or duplicate X-Forwarded-For returns UNKNOWN_CLIENT_KEY.
    req_missing_xff = _fake_request("10.0.0.1", xff=None)
    assert (
        resolve_client_ip(req_missing_xff, trust_proxy_headers=True, trusted_proxy_cidrs=trusted_cidrs)
        == UNKNOWN_CLIENT_KEY
    )
    req_multi_xff = _fake_request("10.0.0.1", xff=["198.51.100.1", "198.51.100.2"])
    assert (
        resolve_client_ip(req_multi_xff, trust_proxy_headers=True, trusted_proxy_cidrs=trusted_cidrs)
        == UNKNOWN_CLIENT_KEY
    )

    # Bounded memory: inserting 20 distinct clients caps tracked buckets at 5
    # and routes overflow into the single shared overflow bucket (total <= 7).
    for i in range(20):
        limiter.check("provenance", f"192.0.2.{i}")
    assert limiter.bucket_count("provenance") == 5
    assert limiter.total_bucket_count("provenance") <= 7


def test_rate_limiter_preserves_active_quotas_overflow_and_prunes_expired() -> None:
    now = [100.0]
    limiter = BoundedRateLimiter(
        {
            "aggregate": RateLimitPolicy(
                max_requests=2,
                window_seconds=60.0,
                unknown_max_requests=1,
                overflow_max_requests=1,
            )
        },
        max_clients_per_scope=3,
        clock=lambda: now[0],
    )

    # Client A exhausts quota at t=100; Clients B and C fill remaining tracked slots at t=120.
    assert limiter.check("aggregate", "192.0.2.1")[0] is True
    assert limiter.check("aggregate", "192.0.2.1")[0] is True
    assert limiter.check("aggregate", "192.0.2.1")[0] is False
    now[0] = 120.0
    assert limiter.check("aggregate", "192.0.2.2")[0] is True
    assert limiter.check("aggregate", "192.0.2.3")[0] is True

    # Flooding 10 new clients MUST NOT evict Client A or reset Client A's blocked quota!
    # Overflow clients share the restrictive overflow bucket (limit 1).
    assert limiter.check("aggregate", "192.0.2.100")[0] is True
    assert limiter.check("aggregate", "192.0.2.101")[0] is False
    assert limiter.check("aggregate", "192.0.2.102")[0] is False
    assert limiter.check("aggregate", "192.0.2.1")[0] is False
    assert limiter.bucket_count("aggregate") == 3
    assert limiter.total_bucket_count("aggregate") == 4  # 3 tracked + 1 overflow

    # Advance past Client A's window (t=165) while B & C (t=120) are still active.
    # Full scan prunes Client A even though B & C are later entries in the map.
    now[0] = 165.0
    # Touch Client A first? No — prune_expired() must find A regardless of access order!
    assert limiter.check("aggregate", "192.0.2.2")[0] is True  # B touched at t=165
    removed = limiter.prune_expired("aggregate")
    assert removed == 1  # Only Client A (t=100) expired; B, C, and overflow (t=120) remain active.
    assert limiter.bucket_count("aggregate") == 2  # B and C still active!

    # Now Client D can take the freed slot cleanly.
    assert limiter.check("aggregate", "192.0.2.4")[0] is True
    assert limiter.bucket_count("aggregate") == 3


def test_rate_limiter_spoofed_header_cannot_bypass_api_limit(tmp_path: Path) -> None:
    clean_db, ledger_path, _ = _build_synth_env(tmp_path)
    limiter = BoundedRateLimiter(
        {
            "aggregate": RateLimitPolicy(2, 60.0, 2),
            "research": RateLimitPolicy(2, 60.0, 2),
            "provenance": RateLimitPolicy(2, 60.0, 2),
            "demo": RateLimitPolicy(2, 60.0, 2),
        }
    )
    client = TestClient(
        create_app(
            db_path=clean_db,
            provenance_path=ledger_path,
            rate_limiter=limiter,
            trust_proxy_headers=False,
        )
    )
    assert client.get("/aggregate/diagnoses", headers={"X-Forwarded-For": "203.0.113.1"}).status_code == 200
    assert client.get("/aggregate/diagnoses", headers={"X-Forwarded-For": "203.0.113.2"}).status_code == 200
    blocked = client.get("/aggregate/diagnoses", headers={"X-Forwarded-For": "203.0.113.3"})
    assert blocked.status_code == 429


def test_rate_limiter_concurrent_requests_cannot_bypass_limit() -> None:
    limiter = BoundedRateLimiter(
        {"aggregate": RateLimitPolicy(max_requests=5, window_seconds=60.0, unknown_max_requests=5)}
    )
    barrier = threading.Barrier(20)
    outcomes: list[bool] = []
    lock = threading.Lock()

    def worker() -> None:
        barrier.wait(timeout=5.0)
        allowed, _ = limiter.check("aggregate", "203.0.113.99")
        with lock:
            outcomes.append(allowed)

    threads = [threading.Thread(target=worker) for _ in range(20)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5.0)

    assert outcomes.count(True) == 5
    assert outcomes.count(False) == 15


# ---------------------------------------------------------------------------
# 3. Query timeout & cleanup
# ---------------------------------------------------------------------------


def test_duckdb_query_timeout_interrupts_cleans_up_and_subsequent_queries_work(
    tmp_path: Path,
) -> None:
    clean_db, ledger_path, _ = _build_synth_env(tmp_path)
    threads_before = set(threading.enumerate())

    def slow_query(con: duckdb.DuckDBPyConnection):
        # Heavy cross join guarantees timeout interruption inside DuckDB.
        return con.execute(
            "SELECT COUNT(*) FROM range(50000) a CROSS JOIN range(50000) b"
        ).fetchone()

    with pytest.raises(QueryTimeoutError):
        execute_duckdb_with_timeout(clean_db, slow_query, timeout_seconds=0.05)

    # Give daemon thread a tiny moment if still unwinding; confirm no leaked timer thread.
    time.sleep(0.05)
    leaked_timers = [t for t in set(threading.enumerate()) - threads_before if isinstance(t, threading.Timer)]
    assert leaked_timers == []

    # Subsequent query succeeds normally.
    count = execute_duckdb_with_timeout(
        clean_db,
        lambda con: con.execute("SELECT COUNT(*) FROM clean_patients").fetchone()[0],
        timeout_seconds=5.0,
    )
    assert count == 18

    # API endpoint surfaces safe 504 QUERY_TIMEOUT with no SQL/paths/partial results.
    client = TestClient(create_app(db_path=clean_db, provenance_path=ledger_path))
    orig_exec = api_mod.execute_duckdb_with_timeout

    def _timeout_stub(*args, **kwargs):
        raise QueryTimeoutError("simulated timeout")

    api_mod.execute_duckdb_with_timeout = _timeout_stub
    try:
        resp = client.get("/aggregate/diagnoses")
    finally:
        api_mod.execute_duckdb_with_timeout = orig_exec
    assert resp.status_code == 504
    body = resp.json()
    assert body["error"] == "QUERY_TIMEOUT"
    assert "results" not in body
    assert "SELECT" not in json.dumps(body)
    assert str(tmp_path) not in json.dumps(body)


def test_execute_duckdb_timeout_completion_race_is_atomic(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clean_db, _, _ = _build_synth_env(tmp_path)
    orig_timer = threading.Timer

    # Case 1: Timer fires right before query_fn returns -> MUST raise QueryTimeoutError,
    # never returning the result even though DuckDB didn't raise InterruptException.
    captured_cb: list = []
    cancelled_flags: list[bool] = []

    class _ManualTimer:
        def __init__(self, interval: float, fn) -> None:
            self._fn = fn
            self.daemon = False
            self._cancelled = False
            captured_cb.append(fn)

        def start(self) -> None:
            pass

        def cancel(self) -> None:
            self._cancelled = True
            cancelled_flags.append(True)

        def is_alive(self) -> bool:
            return False

        def join(self, timeout: float | None = None) -> None:
            pass

    def _query_racing_timeout(con: duckdb.DuckDBPyConnection) -> int:
        # Deterministically fire timeout callback immediately before returning.
        captured_cb[-1]()
        return 123

    with monkeypatch.context() as m:
        m.setattr(threading, "Timer", _ManualTimer)
        with pytest.raises(QueryTimeoutError):
            execute_duckdb_with_timeout(clean_db, _query_racing_timeout, timeout_seconds=5.0)
    assert cancelled_flags

    # Case 2: Completion wins -> subsequent timer callback MUST NOT call con.interrupt().
    orig_connect = duckdb.connect
    interrupt_count = 0

    class _SpyConnection:
        def __init__(self, real_con: duckdb.DuckDBPyConnection) -> None:
            self._real = real_con

        def execute(self, *args, **kwargs):
            return self._real.execute(*args, **kwargs)

        def interrupt(self) -> None:
            nonlocal interrupt_count
            interrupt_count += 1
            self._real.interrupt()

        def close(self) -> None:
            self._real.close()

    with monkeypatch.context() as m:
        m.setattr(threading, "Timer", _ManualTimer)
        m.setattr(duckdb, "connect", lambda *a, **kw: _SpyConnection(orig_connect(*a, **kw)))
        result = execute_duckdb_with_timeout(clean_db, lambda con: 456, timeout_seconds=5.0)
        # Fire callback after completion transition.
        captured_cb[-1]()
    assert result == 456
    assert interrupt_count == 0

    # Case 3: Barrier-synchronized concurrent race (no arbitrary sleeps).
    for _ in range(50):
        barrier = threading.Barrier(2)
        iter_interrupts = 0
        fire_thread: list[threading.Thread] = []

        class _BarrierTimer:
            def __init__(self, interval: float, fn) -> None:
                self._fn = fn
                self.daemon = False

            def _run(self) -> None:
                barrier.wait(timeout=5.0)
                self._fn()

            def start(self) -> None:
                t = threading.Thread(target=self._run, daemon=True)
                fire_thread.append(t)
                t.start()

            def cancel(self) -> None:
                pass

            def is_alive(self) -> bool:
                return bool(fire_thread and fire_thread[-1].is_alive())

            def join(self, timeout: float | None = None) -> None:
                if fire_thread:
                    fire_thread[-1].join(timeout=timeout)

        class _IterSpyConnection:
            def __init__(self, real_con: duckdb.DuckDBPyConnection) -> None:
                self._real = real_con

            def execute(self, *args, **kwargs):
                return self._real.execute(*args, **kwargs)

            def interrupt(self) -> None:
                nonlocal iter_interrupts
                iter_interrupts += 1
                self._real.interrupt()

            def close(self) -> None:
                self._real.close()

        def _query_at_barrier(con: duckdb.DuckDBPyConnection) -> int:
            barrier.wait(timeout=5.0)
            return 789

        with monkeypatch.context() as m:
            m.setattr(threading, "Timer", _BarrierTimer)
            m.setattr(duckdb, "connect", lambda *a, **kw: _IterSpyConnection(orig_connect(*a, **kw)))
            try:
                val = execute_duckdb_with_timeout(clean_db, _query_at_barrier, timeout_seconds=5.0)
            except QueryTimeoutError:
                val = None

        # Strict atomic invariant: either timed out (no result) or returned 789 without interrupt.
        if val is not None:
            assert val == 789
            assert iter_interrupts == 0
    assert threading.Timer is orig_timer


def test_research_endpoint_process_timeout_reaps_child_and_fails_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clean_db, ledger_path, _ = _build_synth_env(tmp_path)
    marker = clean_db.parent / "research_pid.txt"

    # Real hanging child process is terminated and reaped on timeout.
    with pytest.raises(QueryTimeoutError):
        run_research_with_timeout(
            clean_db,
            timeout_seconds=1.5,
            _worker_target=_hanging_research_worker,
        )
    assert marker.exists()
    child_pid = int(marker.read_text(encoding="utf-8"))
    assert not _is_pid_alive(child_pid), "Timed-out research child PID must be gone."

    # Endpoint maps timeout -> 504 QUERY_TIMEOUT and termination failure -> 503 RESEARCH_UNAVAILABLE.
    client = TestClient(create_app(db_path=clean_db, provenance_path=ledger_path))

    def _timeout_stub(*args, **kwargs):
        raise QueryTimeoutError("timeout")

    def _unreaped_stub(*args, **kwargs):
        raise ResearchTerminationError("unreaped")

    with monkeypatch.context() as m:
        m.setattr(api_mod, "run_research_with_timeout", _timeout_stub)
        r504 = client.get("/research/metformin-hba1c")
    assert r504.status_code == 504
    assert r504.json()["error"] == "QUERY_TIMEOUT"
    assert str(tmp_path) not in json.dumps(r504.json())

    with monkeypatch.context() as m:
        m.setattr(api_mod, "run_research_with_timeout", _unreaped_stub)
        r503 = client.get("/research/metformin-hba1c")
    assert r503.status_code == 503
    assert r503.json()["error"] == "RESEARCH_UNAVAILABLE"
    assert str(tmp_path) not in json.dumps(r503.json())

    # Normal isolated research execution returns the verified count (12).
    r200 = client.get("/research/metformin-hba1c")
    assert r200.status_code == 200
    assert r200.json()["qualifying_patient_count"] == 12


# ---------------------------------------------------------------------------
# 4. GET /provenance
# ---------------------------------------------------------------------------


def test_provenance_endpoint_allowlist_missing_malformed_and_privacy(tmp_path: Path) -> None:
    clean_db, ledger_path, ledger = _build_synth_env(tmp_path)
    client = TestClient(create_app(db_path=clean_db, provenance_path=ledger_path))

    # Valid ledger -> explicit allowlist only (NOT raw ledger serialization).
    resp = client.get("/provenance")
    assert resp.status_code == 200
    body = resp.json()
    assert body["schema_version"] == "1.3.0"
    assert body["overall_status"] == "SUCCESS"
    assert body["research_verification"]["qualifying_patient_count"] == 12
    assert body["research_verification"]["methods_agreed"] is True
    assert "run_id" not in body
    assert "run_metadata" not in body
    assert "source_ingestion" not in body
    assert "filename" not in json.dumps(body)
    assert str(tmp_path) not in json.dumps(body)
    assert "PT_" not in json.dumps(body)

    # Missing ledger -> 503 PROVENANCE_UNAVAILABLE.
    c_missing = TestClient(create_app(db_path=clean_db, provenance_path=tmp_path / "missing.json"))
    r_miss = c_missing.get("/provenance")
    assert r_miss.status_code == 503
    assert r_miss.json()["error"] == "PROVENANCE_UNAVAILABLE"
    assert str(tmp_path) not in json.dumps(r_miss.json())

    # Symlink ledger -> 503 PROVENANCE_UNAVAILABLE.
    sym_ledger = tmp_path / "sym_ledger.json"
    sym_ledger.symlink_to(ledger_path)
    c_sym = TestClient(create_app(db_path=clean_db, provenance_path=sym_ledger))
    assert c_sym.get("/provenance").status_code == 503

    # Oversized ledger -> 500 PROVENANCE_INVALID.
    big_ledger = tmp_path / "big.json"
    big_ledger.write_bytes(b" " * (MAX_PROVENANCE_BYTES + 1))
    c_big = TestClient(create_app(db_path=clean_db, provenance_path=big_ledger))
    assert c_big.get("/provenance").status_code == 500

    # Malformed JSON -> 500 PROVENANCE_INVALID.
    bad_json = tmp_path / "bad.json"
    bad_json.write_text("{not-json", encoding="utf-8")
    c_bad = TestClient(create_app(db_path=clean_db, provenance_path=bad_json))
    r_bad = c_bad.get("/provenance")
    assert r_bad.status_code == 500
    assert r_bad.json()["error"] == "PROVENANCE_INVALID"
    assert str(tmp_path) not in json.dumps(r_bad.json())

    # Sensitive injected field rejected by validate_ledger() -> 500 PROVENANCE_INVALID.
    tampered = copy.deepcopy(ledger)
    tampered["patient_name"] = "LEAK_TEST_TOKEN"
    tampered_path = tmp_path / "tampered.json"
    tampered_path.write_text(json.dumps(tampered), encoding="utf-8")
    c_tampered = TestClient(create_app(db_path=clean_db, provenance_path=tampered_path))
    r_tamp = c_tampered.get("/provenance")
    assert r_tamp.status_code == 500
    assert "LEAK_TEST_TOKEN" not in json.dumps(r_tamp.json())

    # Defense in depth: suppressed count below threshold is never emitted.
    suppressed_ledger = copy.deepcopy(ledger)
    suppressed_ledger["research_verification"]["qualifying_patient_count"] = None
    suppressed_ledger["research_verification"]["suppressed"] = True
    suppressed_ledger["research_verification"]["final_result_available"] = False
    proj = serialize_public_provenance(suppressed_ledger)
    assert proj["research_verification"]["suppressed"] is True
    assert proj["research_verification"]["qualifying_patient_count"] is None


# ---------------------------------------------------------------------------
# 5. POST /demo/run-sample-pipeline
# ---------------------------------------------------------------------------


def test_demo_sample_pipeline_endpoint_real_run_and_input_rejection(tmp_path: Path) -> None:
    clean_db, ledger_path, _ = _build_synth_env(tmp_path)
    app = create_app(db_path=clean_db, provenance_path=ledger_path)

    # Rejects query params, JSON request bodies, and multipart uploads (using distinct valid IPs).
    assert TestClient(app, client=("203.0.113.1", 50001)).post(
        "/demo/run-sample-pipeline?sql=SELECT%201"
    ).status_code == 422
    assert TestClient(app, client=("203.0.113.2", 50002)).post(
        "/demo/run-sample-pipeline", json={"csv": "fake"}
    ).status_code == 422
    assert TestClient(app, client=("203.0.113.3", 50003)).post(
        "/demo/run-sample-pipeline",
        files={"file": ("patients.csv", b"Id\n1\n", "text/csv")},
    ).status_code == 422

    # Valid empty POST runs the real Phase 10.2a isolated child-process pipeline.
    resp = TestClient(app, client=("203.0.113.4", 50004)).post("/demo/run-sample-pipeline")
    assert resp.status_code == 200
    body = resp.json()
    assert body["run_mode"] == "SYNTHETIC_SAMPLE"
    assert body["is_reference_dataset"] is False
    assert body["status"] == "SUCCESS"
    assert body["privacy_key_source"] == "ephemeral_memory"
    assert body["research_result"]["qualifying_patient_count"] == 12
    assert body["research_result"]["min_cohort_size"] == 10
    assert body["research_result"]["methods_agreed"] is True
    assert "provenance_summary" in body
    assert "provenance_ledger" not in body

    blob = json.dumps(body)
    for forbidden in ("SAMPLE_PT_", "DemoFirst", "cp_sample_", "/Users/", str(tmp_path), "PT_"):
        assert forbidden not in blob


@pytest.mark.parametrize(
    "exc_to_raise,expected_status,expected_code",
    [
        (SamplePipelineBusyError("busy"), 409, "SAMPLE_RUN_BUSY"),
        (SamplePipelineTimeoutError("timeout"), 504, "SAMPLE_RUN_TIMEOUT"),
        (SamplePipelineTerminationError("unreaped"), 503, "SAMPLE_RUN_UNAVAILABLE"),
        (SamplePipelineExecutionError("failed"), 500, "SAMPLE_RUN_FAILED"),
    ],
)
def test_demo_sample_pipeline_error_mappings(
    tmp_path: Path,
    exc_to_raise: Exception,
    expected_status: int,
    expected_code: str,
) -> None:
    clean_db, ledger_path, _ = _build_synth_env(tmp_path)

    def _boom(*, timeout_seconds: float):
        raise exc_to_raise

    client = TestClient(
        create_app(db_path=clean_db, provenance_path=ledger_path, sample_runner=_boom)
    )
    resp = client.post("/demo/run-sample-pipeline")
    assert resp.status_code == expected_status
    assert resp.json()["error"] == expected_code
    assert str(tmp_path) not in json.dumps(resp.json())


def test_demo_endpoint_rejects_oversized_and_chunked_bodies_without_buffering(
    tmp_path: Path,
) -> None:
    clean_db, ledger_path, _ = _build_synth_env(tmp_path)
    app = create_app(db_path=clean_db, provenance_path=ledger_path)

    # 1) Oversized Content-Length rejected immediately without reading body.
    r_big = TestClient(app, client=("203.0.113.11", 50011)).post(
        "/demo/run-sample-pipeline",
        headers={"Content-Length": "999999999"},
    )
    assert r_big.status_code == 422
    assert r_big.json()["error"] == "REQUEST_BODY_NOT_ALLOWED"

    # 2) Malformed Content-Length rejected with 422.
    r_bad_cl = TestClient(app, client=("203.0.113.12", 50012)).post(
        "/demo/run-sample-pipeline",
        headers={"Content-Length": "not-a-number"},
    )
    assert r_bad_cl.status_code == 422
    assert r_bad_cl.json()["error"] == "REQUEST_BODY_NOT_ALLOWED"

    # 3) Chunked stream without Content-Length stops after first non-empty chunk!
    chunks_read = 0

    async def _exercise_chunked() -> tuple[int, dict]:
        nonlocal chunks_read

        async def _chunk_gen():
            nonlocal chunks_read
            for _ in range(100):
                chunks_read += 1
                yield b"X" * 1024

        transport = httpx.ASGITransport(app=app, client=("203.0.113.13", 50013))
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
            resp = await ac.post("/demo/run-sample-pipeline", content=_chunk_gen())
            return resp.status_code, resp.json()

    status, body = asyncio.run(_exercise_chunked())
    assert status == 422
    assert body["error"] == "REQUEST_BODY_NOT_ALLOWED"
    assert chunks_read <= 2, f"Expected early stop without buffering, read {chunks_read} chunks."


def test_demo_endpoint_offloads_to_threadpool_keeps_loop_responsive_and_single_flight(
    tmp_path: Path,
) -> None:
    clean_db, ledger_path, _ = _build_synth_env(tmp_path)
    started = threading.Event()
    release = threading.Event()
    lock = threading.Lock()
    starts = 0

    def _controlled_runner(*, timeout_seconds: float) -> dict:
        nonlocal starts
        if not lock.acquire(blocking=False):
            raise SamplePipelineBusyError("already running")
        try:
            starts += 1
            started.set()
            release.wait(timeout=5.0)
            raise SamplePipelineExecutionError("done")
        finally:
            lock.release()

    app = create_app(
        db_path=clean_db,
        provenance_path=ledger_path,
        sample_runner=_controlled_runner,
    )

    async def _run_concurrent():
        transport = httpx.ASGITransport(app=app, client=("203.0.113.20", 50020))
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
            first_task = asyncio.create_task(ac.post("/demo/run-sample-pipeline"))
            while not started.is_set():
                await asyncio.sleep(0.01)

            # While first demo run blocks inside worker thread:
            # 1) /health responds immediately (event loop NOT blocked).
            health_resp = await asyncio.wait_for(ac.get("/health"), timeout=2.0)
            # 2) Second demo POST from another IP gets 409 SAMPLE_RUN_BUSY (single-flight).
            t2 = httpx.ASGITransport(app=app, client=("203.0.113.21", 50021))
            async with httpx.AsyncClient(transport=t2, base_url="http://test") as ac2:
                second_resp = await asyncio.wait_for(
                    ac2.post("/demo/run-sample-pipeline"), timeout=2.0
                )

            release.set()
            first_resp = await asyncio.wait_for(first_task, timeout=5.0)
            return health_resp, second_resp, first_resp

    health_r, second_r, first_r = asyncio.run(_run_concurrent())
    assert health_r.status_code == 200
    assert second_r.status_code == 409
    assert second_r.json()["error"] == "SAMPLE_RUN_BUSY"
    assert first_r.status_code == 500
    assert starts == 1
