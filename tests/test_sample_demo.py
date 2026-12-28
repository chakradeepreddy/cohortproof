"""Checkpoint 10.2a tests: synthetic sample generator, key isolation, and process isolation."""

from __future__ import annotations

import hashlib
import json
import os
import re
import signal
import threading
import time
from pathlib import Path

import duckdb
import pytest

from clintrace import sample_demo
from clintrace.config import PROJECT_ROOT
from clintrace.ingestion import run_ingestion
from clintrace.normalization import run_normalization
from clintrace.privacy import run_privacy_engine
from clintrace.provenance import validate_ledger
from clintrace.sample_demo import (
    SamplePipelineBusyError,
    SamplePipelineExecutionError,
    SamplePipelineTerminationError,
    SamplePipelineTimeoutError,
    run_sample_pipeline,
    write_synthetic_sample_dataset,
)


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _hanging_worker(run_dir_str: str, result_file_str: str) -> None:
    """Deliberately block past the deadline and write a marker PID."""
    marker = Path(run_dir_str) / "child_pid.txt"
    marker.write_text(str(os.getpid()), encoding="utf-8")
    time.sleep(30.0)


def _sigterm_ignoring_worker(run_dir_str: str, result_file_str: str) -> None:
    """Ignore SIGTERM so termination must escalate to SIGKILL."""
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    marker = Path(run_dir_str) / "child_pid.txt"
    marker.write_text(str(os.getpid()), encoding="utf-8")
    time.sleep(30.0)


def _is_pid_alive(pid: int) -> bool:
    """Return True if a process with `pid` still exists (running or unreaped zombie)."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _failing_worker(run_dir_str: str, result_file_str: str) -> None:
    marker = Path(run_dir_str) / "should_be_deleted.txt"
    marker.write_text("temp", encoding="utf-8")
    raise SystemExit(2)


def test_sample_pipeline_runs_all_five_stages_with_isolation_and_privacy(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Deliberately set a global env key — sample runner MUST ignore it completely.
    env_key_hex = "aa" * 32
    monkeypatch.setenv("CLINTRACE_PSEUDO_KEY", env_key_hex)

    ref_clean = PROJECT_ROOT / "outputs" / "clintrace_clean.duckdb"
    ref_ledger = PROJECT_ROOT / "outputs" / "provenance_ledger.json"
    ref_key = PROJECT_ROOT / "secrets" / "pseudonym.key"
    before_hashes = {
        p: _sha256(p) for p in (ref_clean, ref_ledger, ref_key) if p.exists()
    }

    before_tmp = set(Path(os.environ.get("TMPDIR", "/tmp")).glob("cp_sample_*"))
    result = run_sample_pipeline(timeout_seconds=20.0)
    after_tmp = set(Path(os.environ.get("TMPDIR", "/tmp")).glob("cp_sample_*"))
    assert after_tmp == before_tmp, "Temporary sample directory was not cleaned up."

    # Verify reference files untouched byte-for-byte.
    for p, digest in before_hashes.items():
        assert _sha256(p) == digest

    assert result["run_mode"] == "SYNTHETIC_SAMPLE"
    assert result["is_reference_dataset"] is False
    assert result["status"] == "SUCCESS"
    assert result["privacy_key_source"] == "ephemeral_memory"

    # At least 12 qualifying patients without weakening MIN_COHORT_SIZE=10.
    rr = result["research_result"]
    assert rr["qualifying_patient_count"] == 12
    assert rr["min_cohort_size"] == 10
    assert rr["suppressed"] is False
    assert rr["methods_agreed"] is True
    assert rr["sql_validation_status"] == "PASSED"
    assert rr["independent_python_verification_status"] == "PASSED"

    # Data-quality rejections & transformations genuinely exercised.
    ing = result["ingestion_summary"]
    assert ing["conservation_checks_passed"] is True
    assert ing["total_rows_rejected"] == 2  # 1 exact dup + 1 orphan FK

    norm = result["normalization_summary"]
    assert norm["conservation_checks_passed"] is True
    assert norm["total_rows_rejected"] == 2  # 1 wrong unit + 1 impossible date
    assert norm["invalid_medication_stop_nulled_rows"] == 1
    assert norm["globulin_ambiguous_unit_flagged_rows"] == 1
    assert norm["literal_null_unit_coerced_rows"] == 1

    priv = result["privacy_summary"]
    assert priv["classification"] == "pseudonymized"
    assert priv["is_anonymized"] is False
    assert priv["patients_pseudonymized"] == 18
    assert priv["duplicate_pseudonyms_found"] == 0
    assert len(priv["table_reconciliation"]) == 4

    # Returned provenance ledger passes strict v1.3.0 validation.
    validate_ledger(result["provenance_ledger"])

    # Zero sensitive tokens, raw sample IDs, pseudonyms, env key, or temp paths in payload.
    blob = json.dumps(result)
    for forbidden in (
        "SAMPLE_PT_", "SAMPLE_ORPHAN_999", "DemoFirst", "DemoLast",
        "900-00-", "SENC_", "SPAY_", "SDRV_", "SPSP_",
        "cp_sample_", "/Users/", env_key_hex, env_key_hex[:16], "PT_",
    ):
        assert forbidden not in blob, f"Unexpected token leaked: {forbidden}"
    assert re.search(r"PT_[0-9a-f]{32}", blob) is None


def test_secret_key_param_bypasses_env_var_and_key_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env_key_hex = "11" * 32
    monkeypatch.setenv("CLINTRACE_PSEUDO_KEY", env_key_hex)

    input_dir = write_synthetic_sample_dataset(tmp_path / "input")
    stg_db = tmp_path / "stg.duckdb"
    run_ingestion(input_dir, stg_db, None)
    run_normalization(stg_db, None)

    missing_key_file = tmp_path / "must_not_be_created.key"
    ephemeral_key = bytes.fromhex("22" * 32)
    clean_ephem = tmp_path / "clean_ephem.duckdb"
    rep_ephem = run_privacy_engine(
        staging_db_path=stg_db,
        clean_db_path=clean_ephem,
        key_path=missing_key_file,
        report_path=None,
        secret_key=ephemeral_key,
    )
    assert rep_ephem.key_source == "ephemeral_memory"
    assert not missing_key_file.exists(), "key_path must not be created when secret_key is supplied."

    # Run with secret_key=None -> preserves existing env override behavior.
    clean_env = tmp_path / "clean_env.duckdb"
    rep_env = run_privacy_engine(
        staging_db_path=stg_db,
        clean_db_path=clean_env,
        key_path=missing_key_file,
        report_path=None,
    )
    assert rep_env.key_source == "env_override"

    # Pseudonyms produced by ephemeral_key MUST differ from env key pseudonyms.
    c1 = duckdb.connect(str(clean_ephem), read_only=True)
    c2 = duckdb.connect(str(clean_env), read_only=True)
    try:
        ids1 = {r[0] for r in c1.execute("SELECT patient_pseudo_id FROM clean_patients").fetchall()}
        ids2 = {r[0] for r in c2.execute("SELECT patient_pseudo_id FROM clean_patients").fetchall()}
    finally:
        c1.close()
        c2.close()
    assert len(ids1) == 18 and len(ids2) == 18
    assert ids1.isdisjoint(ids2)

    # Short or non-bytes secret_key rejected safely.
    with pytest.raises(ValueError, match="32 bytes"):
        run_privacy_engine(stg_db, tmp_path / "bad.duckdb", report_path=None, secret_key=b"short")
    with pytest.raises(ValueError, match="bytes"):
        run_privacy_engine(stg_db, tmp_path / "bad2.duckdb", report_path=None, secret_key="notbytes")  # type: ignore[arg-type]


def test_hard_timeout_terminates_child_cleans_tmp_and_releases_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    before_tmp = set(Path(os.environ.get("TMPDIR", "/tmp")).glob("cp_sample_*"))
    events: list[str] = []
    captured: dict[str, int | Path | bool] = {}

    orig_terminate_and_reap = sample_demo._terminate_and_reap
    orig_rmtree = sample_demo.shutil.rmtree

    def spy_terminate_and_reap(proc):
        events.append("terminate_start")
        pid = proc.pid
        assert pid is not None
        captured["pid"] = pid
        captured["alive_before"] = _is_pid_alive(pid)
        orig_terminate_and_reap(proc)
        captured["exitcode"] = proc.exitcode
        captured["alive_after"] = _is_pid_alive(pid)
        captured["is_alive_after"] = proc.is_alive()
        events.append("terminate_done")

    def spy_rmtree(path, *args, **kwargs):
        pid = int(captured["pid"])
        marker = Path(path) / "child_pid.txt"
        captured["run_dir"] = Path(path)
        captured["marker_exists_before_rmtree"] = marker.exists()
        captured["marker_pid"] = int(marker.read_text(encoding="utf-8"))
        captured["pid_alive_at_rmtree"] = _is_pid_alive(pid)
        captured["lock_held_at_rmtree"] = sample_demo._SAMPLE_LOCK.locked()
        events.append("rmtree")
        return orig_rmtree(path, *args, **kwargs)

    with monkeypatch.context() as m:
        m.setattr(sample_demo, "_terminate_and_reap", spy_terminate_and_reap)
        m.setattr(sample_demo.shutil, "rmtree", spy_rmtree)

        t0 = time.monotonic()
        with pytest.raises(SamplePipelineTimeoutError):
            run_sample_pipeline(timeout_seconds=1.5, _worker_target=_hanging_worker)
        elapsed = time.monotonic() - t0
    assert elapsed < 6.0, "Child process was not terminated promptly."

    # Child PID matched marker file, was alive before timeout, and is conclusively gone.
    child_pid = int(captured["pid"])
    assert captured["alive_before"] is True
    assert captured["marker_exists_before_rmtree"] is True
    assert captured["marker_pid"] == child_pid
    assert captured["alive_after"] is False
    assert captured["is_alive_after"] is False
    assert captured["exitcode"] is not None
    assert not _is_pid_alive(child_pid), "Timed-out child PID must no longer exist."

    # Temp dir was removed strictly AFTER confirmed exit, while the lock was still held.
    assert events == ["terminate_start", "terminate_done", "rmtree"]
    assert captured["pid_alive_at_rmtree"] is False
    assert captured["lock_held_at_rmtree"] is True
    assert not Path(captured["run_dir"]).exists()
    after_tmp = set(Path(os.environ.get("TMPDIR", "/tmp")).glob("cp_sample_*"))
    assert after_tmp == before_tmp, "Temp dir must be removed after child termination."

    # Lock must be released after confirmed termination and cleanup so a real run succeeds.
    assert sample_demo._SAMPLE_LOCK.locked() is False
    result = run_sample_pipeline(timeout_seconds=20.0)
    assert result["status"] == "SUCCESS"
    assert sample_demo._SAMPLE_LOCK.locked() is False


def test_sigterm_ignoring_child_escalates_to_sigkill_and_reaps(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    before_tmp = set(Path(os.environ.get("TMPDIR", "/tmp")).glob("cp_sample_*"))
    captured: dict[str, int | bool | Path] = {}
    orig_terminate_and_reap = sample_demo._terminate_and_reap
    orig_rmtree = sample_demo.shutil.rmtree

    def spy_terminate_and_reap(proc):
        captured["pid"] = int(proc.pid)
        captured["alive_before"] = _is_pid_alive(int(proc.pid))
        orig_terminate_and_reap(proc)
        captured["exitcode"] = proc.exitcode
        captured["alive_after"] = _is_pid_alive(int(proc.pid))
        captured["is_alive_after"] = proc.is_alive()

    def spy_rmtree(path, *args, **kwargs):
        captured["pid_alive_at_rmtree"] = _is_pid_alive(int(captured["pid"]))
        captured["run_dir"] = Path(path)
        return orig_rmtree(path, *args, **kwargs)

    monkeypatch.setattr(sample_demo, "_REAP_GRACE_SECONDS", 0.3)
    monkeypatch.setattr(sample_demo, "_terminate_and_reap", spy_terminate_and_reap)
    monkeypatch.setattr(sample_demo.shutil, "rmtree", spy_rmtree)

    with pytest.raises(SamplePipelineTimeoutError):
        run_sample_pipeline(timeout_seconds=1.5, _worker_target=_sigterm_ignoring_worker)

    child_pid = int(captured["pid"])
    assert captured["alive_before"] is True
    assert captured["alive_after"] is False
    assert captured["is_alive_after"] is False
    assert captured["exitcode"] == -signal.SIGKILL
    assert captured["pid_alive_at_rmtree"] is False
    assert not _is_pid_alive(child_pid)
    assert not Path(captured["run_dir"]).exists()
    assert set(Path(os.environ.get("TMPDIR", "/tmp")).glob("cp_sample_*")) == before_tmp
    assert sample_demo._SAMPLE_LOCK.locked() is False


def test_unreaped_child_fails_closed_preserves_dir_and_holds_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    created_dirs: list[Path] = []
    orig_mkdtemp = sample_demo.tempfile.mkdtemp

    def spy_mkdtemp(*args, **kwargs):
        path = Path(orig_mkdtemp(*args, **kwargs))
        created_dirs.append(path)
        return str(path)

    class _StubbornProcess:
        def __init__(self, target, args, daemon):
            self.pid = 999999
            self.exitcode = None
            self.terminated = False
            self.killed = False

        def start(self):
            pass

        def join(self, timeout=None):
            pass

        def is_alive(self):
            return True

        def terminate(self):
            self.terminated = True

        def kill(self):
            self.killed = True

    class _FakeContext:
        def Process(self, target, args, daemon):
            return _StubbornProcess(target, args, daemon)

    monkeypatch.setattr(sample_demo.tempfile, "mkdtemp", spy_mkdtemp)
    monkeypatch.setattr(sample_demo.multiprocessing, "get_context", lambda method: _FakeContext())
    monkeypatch.setattr(sample_demo, "_REAP_GRACE_SECONDS", 0.05)
    monkeypatch.setattr(sample_demo, "_KILL_REAP_TIMEOUT_SECONDS", 0.05)

    try:
        with pytest.raises(SamplePipelineTerminationError):
            run_sample_pipeline(timeout_seconds=0.05)

        assert len(created_dirs) == 1
        assert created_dirs[0].exists(), "Temp dir must NOT be deleted if child cannot be reaped."
        assert sample_demo._SAMPLE_LOCK.locked() is True, "Lock must stay held if child cannot be reaped."
        with pytest.raises(SamplePipelineBusyError):
            run_sample_pipeline(timeout_seconds=0.05)
    finally:
        # Clean up test-only state so subsequent tests remain unaffected.
        for d in created_dirs:
            if d.exists():
                import shutil

                shutil.rmtree(d, ignore_errors=True)
        if sample_demo._SAMPLE_LOCK.locked():
            sample_demo._SAMPLE_LOCK.release()


def test_failed_child_cleans_tmp_and_raises_execution_error() -> None:
    before_tmp = set(Path(os.environ.get("TMPDIR", "/tmp")).glob("cp_sample_*"))
    with pytest.raises(SamplePipelineExecutionError):
        run_sample_pipeline(timeout_seconds=10.0, _worker_target=_failing_worker)
    after_tmp = set(Path(os.environ.get("TMPDIR", "/tmp")).glob("cp_sample_*"))
    assert after_tmp == before_tmp


def test_concurrency_lock_blocks_overlapping_runs() -> None:
    started = threading.Event()
    errors: list[Exception] = []
    results: list[dict] = []

    def first() -> None:
        started.set()
        try:
            run_sample_pipeline(timeout_seconds=0.6, _worker_target=_hanging_worker)
        except SamplePipelineTimeoutError as exc:
            errors.append(exc)

    def second() -> None:
        started.wait(timeout=2.0)
        time.sleep(0.1)
        try:
            results.append(run_sample_pipeline(timeout_seconds=5.0))
        except SamplePipelineBusyError as exc:
            errors.append(exc)

    t1 = threading.Thread(target=first)
    t2 = threading.Thread(target=second)
    t1.start()
    t2.start()
    t1.join(timeout=10.0)
    t2.join(timeout=10.0)

    assert len(results) == 0
    assert any(isinstance(e, SamplePipelineTimeoutError) for e in errors)
    assert any(isinstance(e, SamplePipelineBusyError) for e in errors)

