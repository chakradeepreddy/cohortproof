"""Checkpoint 10.2b tests: private GitHub artifact downloader & runtime pinning."""

from __future__ import annotations

import hashlib
import json
import os
import stat
import traceback
from pathlib import Path

import httpx
import pytest

from scripts import fetch_artifacts as fa

_FAKE_TOKEN = "ghp_SUPER_SECRET_TEST_TOKEN_9876543210"
_CLEAN_BYTES = b"DUCKDB_FAKE_CLEAN_CONTENT_" * 4096  # > 100 KB to test streaming chunks
_PROV_BYTES = json.dumps({"schema_version": "1.3.0", "status": "SUCCESS"}).encode("utf-8")
_CLEAN_SHA = hashlib.sha256(_CLEAN_BYTES).hexdigest()
_PROV_SHA = hashlib.sha256(_PROV_BYTES).hexdigest()
_COMMIT_SHA = "a1b2c3d4e5f6a7b8c9d0e1f2a3b4c5d6e7f8a9b0"


def _base_env(dest_dir: Path) -> dict[str, str]:
    return {
        fa.ENV_REPO: "example-org/private-artifacts",
        fa.ENV_REF: _COMMIT_SHA,
        fa.ENV_TOKEN: _FAKE_TOKEN,
        fa.ENV_CLEAN_DB_SHA256: _CLEAN_SHA,
        fa.ENV_PROVENANCE_SHA256: _PROV_SHA,
        fa.ENV_ARTIFACTS_DIR: str(dest_dir),
    }


def _residue_files(dest_dir: Path) -> list[Path]:
    if not dest_dir.exists():
        return []
    return [p for p in dest_dir.iterdir() if p.name.endswith(".tmp") or p.name.endswith(".bak")]


def _assert_sanitized_exception(exc: fa.ArtifactFetchError) -> None:
    """Assert raw causes/contexts and sensitive token/URL details are never retained."""
    assert exc.__cause__ is None
    assert exc.__context__ is None
    assert exc.__suppress_context__ is True
    tb_text = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
    assert _FAKE_TOKEN not in tb_text
    assert "api.github.com" not in tb_text
    assert _FAKE_TOKEN not in str(exc)


def _ok_transport(
    seen_headers: list[dict[str, str]] | None = None,
    seen_urls: list[str] | None = None,
    clean_bytes: bytes = _CLEAN_BYTES,
    prov_bytes: bytes = _PROV_BYTES,
) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        if seen_headers is not None:
            seen_headers.append(dict(request.headers))
        if seen_urls is not None:
            seen_urls.append(str(request.url))
        if request.url.path.endswith(fa.CLEAN_DB_FILENAME):
            return httpx.Response(200, content=clean_bytes)
        if request.url.path.endswith(fa.PROVENANCE_FILENAME):
            return httpx.Response(200, content=prov_bytes)
        return httpx.Response(404)

    return httpx.MockTransport(handler)


class _BrokenStream(httpx.SyncByteStream):
    def __init__(self, prefix: bytes) -> None:
        self._prefix = prefix

    def __iter__(self):
        yield self._prefix
        raise httpx.ReadError("simulated mid-stream reset")


def test_successful_download_of_both_artifacts_headers_and_mode_0444(tmp_path: Path) -> None:
    dest = tmp_path / "artifacts"
    seen_headers: list[dict[str, str]] = []
    seen_urls: list[str] = []
    cfg = fa.load_config(_base_env(dest))

    assert cfg.ref_type == "commit_sha"
    promoted = fa.fetch_artifacts(cfg, transport=_ok_transport(seen_headers, seen_urls))
    assert [a.filename for a in promoted] == [fa.CLEAN_DB_FILENAME, fa.PROVENANCE_FILENAME]
    assert promoted[0].sha256 == _CLEAN_SHA
    assert promoted[1].sha256 == _PROV_SHA

    # Verify authenticated GitHub API headers and token never in URL.
    assert len(seen_headers) == 2
    for hdrs, url in zip(seen_headers, seen_urls):
        assert hdrs.get("authorization") == f"Bearer {_FAKE_TOKEN}"
        assert hdrs.get("accept") == "application/vnd.github.raw+json"
        assert url.startswith("https://api.github.com/repos/example-org/private-artifacts/contents/")
        assert _FAKE_TOKEN not in url

    # Verify contents, mode 0444, and zero leftover .tmp files.
    clean_path = dest / fa.CLEAN_DB_FILENAME
    prov_path = dest / fa.PROVENANCE_FILENAME
    assert clean_path.read_bytes() == _CLEAN_BYTES
    assert prov_path.read_bytes() == _PROV_BYTES
    if os.name == "posix":
        assert stat.S_IMODE(clean_path.stat().st_mode) == 0o444
        assert stat.S_IMODE(prov_path.stat().st_mode) == 0o444
    assert _residue_files(dest) == []


@pytest.mark.parametrize(
    "missing_var",
    [
        fa.ENV_REPO,
        fa.ENV_REF,
        fa.ENV_TOKEN,
        fa.ENV_CLEAN_DB_SHA256,
        fa.ENV_PROVENANCE_SHA256,
        fa.ENV_ARTIFACTS_DIR,
    ],
)
def test_missing_or_empty_required_env_var_rejected(tmp_path: Path, missing_var: str) -> None:
    env = _base_env(tmp_path / "artifacts")
    env.pop(missing_var)
    with pytest.raises(fa.ArtifactFetchError) as exc_info:
        fa.load_config(env)
    assert exc_info.value.code == "CONFIG_MISSING"

    env[missing_var] = "   "
    with pytest.raises(fa.ArtifactFetchError) as exc_info2:
        fa.load_config(env)
    assert exc_info2.value.code == "CONFIG_MISSING"


@pytest.mark.parametrize(
    "bad_sha",
    [
        "abc123",
        "z" * 64,
        _CLEAN_SHA[:-1],
        _CLEAN_SHA + "0",
        f" {_CLEAN_SHA}",
    ],
)
def test_malformed_expected_sha256_rejected(tmp_path: Path, bad_sha: str) -> None:
    env = _base_env(tmp_path / "artifacts")
    env[fa.ENV_CLEAN_DB_SHA256] = bad_sha
    with pytest.raises(fa.ArtifactFetchError) as exc_info:
        fa.load_config(env)
    assert exc_info.value.code == "CONFIG_INVALID"


@pytest.mark.parametrize("status_code", [401, 403])
def test_auth_failure_returns_auth_failed_and_hides_token(tmp_path: Path, status_code: int) -> None:
    dest = tmp_path / "artifacts"
    cfg = fa.load_config(_base_env(dest))
    transport = httpx.MockTransport(lambda req: httpx.Response(status_code))
    with pytest.raises(fa.ArtifactFetchError) as exc_info:
        fa.fetch_artifacts(cfg, transport=transport)
    assert exc_info.value.code == "AUTH_FAILED"
    assert _FAKE_TOKEN not in str(exc_info.value)
    assert _residue_files(dest) == []


def test_http_404_returns_artifact_not_found(tmp_path: Path) -> None:
    dest = tmp_path / "artifacts"
    cfg = fa.load_config(_base_env(dest))
    transport = httpx.MockTransport(lambda req: httpx.Response(404))
    with pytest.raises(fa.ArtifactFetchError) as exc_info:
        fa.fetch_artifacts(cfg, transport=transport)
    assert exc_info.value.code == "ARTIFACT_NOT_FOUND"
    assert _residue_files(dest) == []


def test_connection_timeout_returns_download_timeout(tmp_path: Path) -> None:
    dest = tmp_path / "artifacts"
    cfg = fa.load_config(_base_env(dest))

    def handler(req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout(f"timeout reaching {req.url} with {_FAKE_TOKEN}")

    with pytest.raises(fa.ArtifactFetchError) as exc_info:
        fa.fetch_artifacts(cfg, transport=httpx.MockTransport(handler))
    assert exc_info.value.code == "DOWNLOAD_TIMEOUT"
    _assert_sanitized_exception(exc_info.value)
    assert _residue_files(dest) == []


def test_general_network_error_returns_download_failed(tmp_path: Path) -> None:
    dest = tmp_path / "artifacts"
    cfg = fa.load_config(_base_env(dest))

    def handler(req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"dns failure {_FAKE_TOKEN}")

    with pytest.raises(fa.ArtifactFetchError) as exc_info:
        fa.fetch_artifacts(cfg, transport=httpx.MockTransport(handler))
    assert exc_info.value.code == "DOWNLOAD_FAILED"
    _assert_sanitized_exception(exc_info.value)
    assert _residue_files(dest) == []


def test_empty_response_rejected_and_cleans_tmp(tmp_path: Path) -> None:
    dest = tmp_path / "artifacts"
    cfg = fa.load_config(_base_env(dest))
    with pytest.raises(fa.ArtifactFetchError) as exc_info:
        fa.fetch_artifacts(cfg, transport=_ok_transport(clean_bytes=b""))
    assert exc_info.value.code == "ARTIFACT_EMPTY"
    assert not (dest / fa.CLEAN_DB_FILENAME).exists()
    assert _residue_files(dest) == []


def test_checksum_mismatch_rejected_and_cleans_tmp(tmp_path: Path) -> None:
    dest = tmp_path / "artifacts"
    cfg = fa.load_config(_base_env(dest))
    with pytest.raises(fa.ArtifactFetchError) as exc_info:
        fa.fetch_artifacts(cfg, transport=_ok_transport(clean_bytes=b"CORRUPTED_BYTES"))
    assert exc_info.value.code == "CHECKSUM_MISMATCH"
    assert not (dest / fa.CLEAN_DB_FILENAME).exists()
    assert _residue_files(dest) == []


def test_interrupted_stream_rejected_and_cleans_tmp(tmp_path: Path) -> None:
    dest = tmp_path / "artifacts"
    cfg = fa.load_config(_base_env(dest))

    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=_BrokenStream(b"PARTIAL_BYTES_"))

    with pytest.raises(fa.ArtifactFetchError) as exc_info:
        fa.fetch_artifacts(cfg, transport=httpx.MockTransport(handler))
    assert exc_info.value.code == "DOWNLOAD_FAILED"
    _assert_sanitized_exception(exc_info.value)
    assert not (dest / fa.CLEAN_DB_FILENAME).exists()
    assert _residue_files(dest) == []


def test_filesystem_error_sanitizes_exception_chain(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dest = tmp_path / "artifacts"
    cfg = fa.load_config(_base_env(dest))

    def _boom_open(*args, **kwargs):
        raise PermissionError(f"denied path {_FAKE_TOKEN} https://api.github.com/secret")

    monkeypatch.setattr(fa.os, "open", _boom_open)
    with pytest.raises(fa.ArtifactFetchError) as exc_info:
        fa.fetch_artifacts(cfg, transport=_ok_transport())
    assert exc_info.value.code == "ARTIFACT_WRITE_FAILED"
    _assert_sanitized_exception(exc_info.value)


def test_redirect_limit_missing_malformed_and_relative_locations_rejected(tmp_path: Path) -> None:
    dest = tmp_path / "artifacts"
    cfg = fa.load_config(_base_env(dest))

    # 1) Redirect limit exceeded.
    def _loop(req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            302,
            headers={"Location": "https://api.github.com/repos/a/b/contents/loop"},
        )

    with pytest.raises(fa.ArtifactFetchError) as exc_loop:
        fa.fetch_artifacts(cfg, transport=httpx.MockTransport(_loop))
    assert exc_loop.value.code == "DOWNLOAD_FAILED"
    assert _residue_files(dest) == []

    # 2) Missing Location header.
    with pytest.raises(fa.ArtifactFetchError) as exc_missing:
        fa.fetch_artifacts(cfg, transport=httpx.MockTransport(lambda req: httpx.Response(302)))
    assert exc_missing.value.code == "DOWNLOAD_FAILED"

    # 3) Malformed Location (whitespace / bad URL).
    with pytest.raises(fa.ArtifactFetchError) as exc_malformed:
        fa.fetch_artifacts(
            cfg,
            transport=httpx.MockTransport(
                lambda req: httpx.Response(302, headers={"Location": "https://api.github.com/bad path"})
            ),
        )
    assert exc_malformed.value.code == "DOWNLOAD_FAILED"

    # 4) Relative Location rejected.
    with pytest.raises(fa.ArtifactFetchError) as exc_rel:
        fa.fetch_artifacts(
            cfg,
            transport=httpx.MockTransport(
                lambda req: httpx.Response(302, headers={"Location": "/repos/a/b/contents/x"})
            ),
        )
    assert exc_rel.value.code == "DOWNLOAD_FAILED"


def test_second_artifact_404_preserves_both_existing_artifacts(tmp_path: Path) -> None:
    dest = tmp_path / "artifacts"
    cfg = fa.load_config(_base_env(dest))
    fa.fetch_artifacts(cfg, transport=_ok_transport())

    new_clean = b"NEW_VALID_CLEAN_FOR_404_TEST"
    env2 = _base_env(dest)
    env2[fa.ENV_CLEAN_DB_SHA256] = hashlib.sha256(new_clean).hexdigest()
    cfg2 = fa.load_config(env2)

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith(fa.CLEAN_DB_FILENAME):
            return httpx.Response(200, content=new_clean)
        return httpx.Response(404)

    with pytest.raises(fa.ArtifactFetchError) as exc_info:
        fa.fetch_artifacts(cfg2, transport=httpx.MockTransport(handler))
    assert exc_info.value.code == "ARTIFACT_NOT_FOUND"
    assert (dest / fa.CLEAN_DB_FILENAME).read_bytes() == _CLEAN_BYTES
    assert (dest / fa.PROVENANCE_FILENAME).read_bytes() == _PROV_BYTES
    assert _residue_files(dest) == []


def test_second_replace_failure_rolls_back_both_existing_artifacts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dest = tmp_path / "artifacts"
    cfg = fa.load_config(_base_env(dest))
    fa.fetch_artifacts(cfg, transport=_ok_transport())

    clean_path = dest / fa.CLEAN_DB_FILENAME
    prov_path = dest / fa.PROVENANCE_FILENAME
    orig_clean_ino = clean_path.stat().st_ino
    orig_prov_ino = prov_path.stat().st_ino

    new_clean = b"NEW_CLEAN_REPLACED_THEN_ROLLED_BACK"
    new_prov = b'{"schema_version":"1.3.0","status":"SUCCESS","n":2}'
    env2 = _base_env(dest)
    env2[fa.ENV_CLEAN_DB_SHA256] = hashlib.sha256(new_clean).hexdigest()
    env2[fa.ENV_PROVENANCE_SHA256] = hashlib.sha256(new_prov).hexdigest()
    cfg2 = fa.load_config(env2)

    orig_replace = os.replace
    calls: list[str] = []

    def fail_on_second_target(src, dst):
        dst_name = Path(dst).name
        calls.append(dst_name)
        if len(calls) == 2 and dst_name == fa.PROVENANCE_FILENAME:
            raise OSError(f"simulated replace failure {_FAKE_TOKEN} https://api.github.com/x")
        return orig_replace(src, dst)

    monkeypatch.setattr(fa.os, "replace", fail_on_second_target)
    with pytest.raises(fa.ArtifactFetchError) as exc_info:
        fa.fetch_artifacts(cfg2, transport=_ok_transport(clean_bytes=new_clean, prov_bytes=new_prov))
    assert exc_info.value.code == "ARTIFACT_WRITE_FAILED"
    _assert_sanitized_exception(exc_info.value)

    # First artifact was promoted then rolled back; both match original bytes & inodes.
    assert clean_path.read_bytes() == _CLEAN_BYTES
    assert prov_path.read_bytes() == _PROV_BYTES
    assert clean_path.stat().st_ino == orig_clean_ino
    assert prov_path.stat().st_ino == orig_prov_ino
    assert _residue_files(dest) == []


def test_rollback_when_neither_or_only_first_artifact_existed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    orig_replace = os.replace

    # Case A: Neither destination artifact existed initially.
    dest_none = tmp_path / "none"
    cfg_none = fa.load_config(_base_env(dest_none))
    calls_a: list[str] = []

    def fail_second_a(src, dst):
        calls_a.append(Path(dst).name)
        if len(calls_a) == 2:
            raise OSError("disk full on second replace")
        return orig_replace(src, dst)

    with monkeypatch.context() as m:
        m.setattr(fa.os, "replace", fail_second_a)
        with pytest.raises(fa.ArtifactFetchError) as exc_a:
            fa.fetch_artifacts(cfg_none, transport=_ok_transport())
    assert exc_a.value.code == "ARTIFACT_WRITE_FAILED"
    _assert_sanitized_exception(exc_a.value)
    assert not (dest_none / fa.CLEAN_DB_FILENAME).exists()
    assert not (dest_none / fa.PROVENANCE_FILENAME).exists()
    assert _residue_files(dest_none) == []

    # Case B: Only the first destination artifact existed initially.
    dest_one = tmp_path / "one"
    dest_one.mkdir()
    orig_clean_only = b"ORIGINAL_CLEAN_ONLY_BYTES"
    existing_clean = dest_one / fa.CLEAN_DB_FILENAME
    existing_clean.write_bytes(orig_clean_only)
    orig_ino = existing_clean.stat().st_ino
    cfg_one = fa.load_config(_base_env(dest_one))
    calls_b: list[str] = []

    def fail_second_b(src, dst):
        calls_b.append(Path(dst).name)
        if len(calls_b) == 2:
            raise OSError("permission error on second replace")
        return orig_replace(src, dst)

    with monkeypatch.context() as m:
        m.setattr(fa.os, "replace", fail_second_b)
        with pytest.raises(fa.ArtifactFetchError) as exc_b:
            fa.fetch_artifacts(cfg_one, transport=_ok_transport())
    assert exc_b.value.code == "ARTIFACT_WRITE_FAILED"
    _assert_sanitized_exception(exc_b.value)
    assert existing_clean.read_bytes() == orig_clean_only
    assert existing_clean.stat().st_ino == orig_ino
    assert not (dest_one / fa.PROVENANCE_FILENAME).exists()
    assert _residue_files(dest_one) == []


def test_incomplete_rollback_preserves_surviving_backup_without_deleting_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dest = tmp_path / "artifacts"
    cfg = fa.load_config(_base_env(dest))
    fa.fetch_artifacts(cfg, transport=_ok_transport())

    new_clean = b"NEW_CLEAN_LEFT_IN_PLACE_ON_ROLLBACK_FAIL"
    new_prov = b'{"schema_version":"1.3.0","status":"SUCCESS","n":3}'
    env2 = _base_env(dest)
    env2[fa.ENV_CLEAN_DB_SHA256] = hashlib.sha256(new_clean).hexdigest()
    env2[fa.ENV_PROVENANCE_SHA256] = hashlib.sha256(new_prov).hexdigest()
    cfg2 = fa.load_config(env2)

    orig_replace = os.replace
    orig_unlink = fa._remove_file_if_exists
    unlinked_paths: list[Path] = []
    calls: list[tuple[Path, Path]] = []

    def fail_second_and_rollback(src, dst):
        src_p = Path(src)
        dst_p = Path(dst)
        calls.append((src_p, dst_p))
        # Call 1: promote clintrace_clean.duckdb (succeeds).
        if len(calls) == 1:
            return orig_replace(src, dst)
        # Call 2: promote provenance_ledger.json (fails).
        if len(calls) == 2 and dst_p.name == fa.PROVENANCE_FILENAME:
            raise OSError(f"second promote failed {_FAKE_TOKEN} https://api.github.com/secret")
        # Call 3: restore clintrace_clean.duckdb from .bak (fails!).
        if src_p.name.endswith(".bak") and dst_p.name == fa.CLEAN_DB_FILENAME:
            raise OSError(f"restore failed {_FAKE_TOKEN} https://api.github.com/secret")
        return orig_replace(src, dst)

    def spy_unlink(path: Path) -> None:
        unlinked_paths.append(path)
        orig_unlink(path)

    with monkeypatch.context() as m:
        m.setattr(fa.os, "replace", fail_second_and_rollback)
        m.setattr(fa, "_remove_file_if_exists", spy_unlink)
        with pytest.raises(fa.ArtifactFetchError) as exc_info:
            fa.fetch_artifacts(cfg2, transport=_ok_transport(clean_bytes=new_clean, prov_bytes=new_prov))

    assert exc_info.value.code == "ARTIFACT_WRITE_FAILED"
    assert "incomplete" in str(exc_info.value).lower()
    assert "backup" in str(exc_info.value).lower()
    assert "preserved" in str(exc_info.value).lower()
    assert "rollback completed" not in str(exc_info.value).lower()
    _assert_sanitized_exception(exc_info.value)

    # The surviving recovery backup for clintrace_clean.duckdb MUST still exist with original bytes!
    bak_files = [p for p in dest.iterdir() if p.name.startswith(f".{fa.CLEAN_DB_FILENAME}.") and p.name.endswith(".bak")]
    assert len(bak_files) == 1
    assert bak_files[0].read_bytes() == _CLEAN_BYTES
    assert bak_files[0] not in unlinked_paths
    # All .tmp staging files must still be cleaned up.
    assert [p for p in dest.iterdir() if p.name.endswith(".tmp")] == []
    # Second artifact (never promoted) remains original bytes.
    assert (dest / fa.PROVENANCE_FILENAME).read_bytes() == _PROV_BYTES


def test_rollback_deletion_failure_reports_incomplete_rollback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dest = tmp_path / "none_delete_fail"
    cfg = fa.load_config(_base_env(dest))
    orig_replace = os.replace
    orig_unlink = Path.unlink
    replace_calls: list[str] = []

    def fail_second_replace(src, dst):
        dst_name = Path(dst).name
        replace_calls.append(dst_name)
        if len(replace_calls) == 2:
            raise OSError(f"second replace failed {_FAKE_TOKEN} https://api.github.com/secret")
        return orig_replace(src, dst)

    def fail_rollback_unlink(self: Path, missing_ok: bool = False) -> None:
        if self.name == fa.CLEAN_DB_FILENAME:
            raise PermissionError(f"unlink denied {self} {_FAKE_TOKEN} https://api.github.com/secret")
        orig_unlink(self, missing_ok=missing_ok)

    with monkeypatch.context() as m:
        m.setattr(fa.os, "replace", fail_second_replace)
        m.setattr(Path, "unlink", fail_rollback_unlink)
        with pytest.raises(fa.ArtifactFetchError) as exc_info:
            fa.fetch_artifacts(cfg, transport=_ok_transport())

    assert exc_info.value.code == "ARTIFACT_WRITE_FAILED"
    msg = str(exc_info.value).lower()
    assert "incomplete" in msg
    assert "rollback completed" not in msg
    assert str(tmp_path) not in str(exc_info.value)
    _assert_sanitized_exception(exc_info.value)
    # First destination remains present, confirming deletion failure was not ignored.
    assert (dest / fa.CLEAN_DB_FILENAME).exists()
    assert not (dest / fa.PROVENANCE_FILENAME).exists()
    assert _residue_files(dest) == []


def test_rollback_deletion_success_removes_new_dest_and_reports_completed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dest = tmp_path / "none_delete_ok"
    cfg = fa.load_config(_base_env(dest))
    orig_replace = os.replace
    replace_calls: list[str] = []

    def fail_second_replace(src, dst):
        replace_calls.append(Path(dst).name)
        if len(replace_calls) == 2:
            raise OSError(f"second replace failed {_FAKE_TOKEN} https://api.github.com/secret")
        return orig_replace(src, dst)

    with monkeypatch.context() as m:
        m.setattr(fa.os, "replace", fail_second_replace)
        with pytest.raises(fa.ArtifactFetchError) as exc_info:
            fa.fetch_artifacts(cfg, transport=_ok_transport())

    assert exc_info.value.code == "ARTIFACT_WRITE_FAILED"
    msg = str(exc_info.value).lower()
    assert "rollback completed" in msg
    assert "incomplete" not in msg
    assert str(tmp_path) not in str(exc_info.value)
    _assert_sanitized_exception(exc_info.value)
    assert not (dest / fa.CLEAN_DB_FILENAME).exists()
    assert not (dest / fa.PROVENANCE_FILENAME).exists()
    assert _residue_files(dest) == []


def test_filesystem_errors_in_path_resolve_and_staged_lstat_are_sanitized(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dest = tmp_path / "artifacts"
    orig_resolve = Path.resolve
    orig_lstat = Path.lstat

    # 1) Path.resolve() failure during destination validation.
    def boom_resolve(self: Path, *args, **kwargs):
        raise OSError(f"resolve denied {self} {_FAKE_TOKEN} https://api.github.com/secret")

    with monkeypatch.context() as m:
        m.setattr(Path, "resolve", boom_resolve)
        with pytest.raises(fa.ArtifactFetchError) as exc_res:
            fa.load_config(_base_env(dest))
    assert exc_res.value.code == "CONFIG_INVALID"
    assert str(tmp_path) not in str(exc_res.value)
    _assert_sanitized_exception(exc_res.value)

    # 2) Path.resolve() RuntimeError (symlink loop) during destination validation.
    def loop_resolve(self: Path, *args, **kwargs):
        raise RuntimeError(f"symlink loop {self} {_FAKE_TOKEN} https://api.github.com/secret")

    with monkeypatch.context() as m:
        m.setattr(Path, "resolve", loop_resolve)
        with pytest.raises(fa.ArtifactFetchError) as exc_loop:
            fa.load_config(_base_env(dest))
    assert exc_loop.value.code == "CONFIG_INVALID"
    assert str(tmp_path) not in str(exc_loop.value)
    _assert_sanitized_exception(exc_loop.value)

    # 3) Path.lstat() failure during staged-file validation inside _promote_staged_artifacts().
    cfg = fa.load_config(_base_env(dest))

    def boom_staged_lstat(self: Path, *args, **kwargs):
        if self.name.endswith(".tmp"):
            raise PermissionError(f"lstat denied {self} {_FAKE_TOKEN} https://api.github.com/secret")
        return orig_lstat(self, *args, **kwargs)

    with monkeypatch.context() as m:
        m.setattr(Path, "lstat", boom_staged_lstat)
        with pytest.raises(fa.ArtifactFetchError) as exc_lstat:
            fa.fetch_artifacts(cfg, transport=_ok_transport())
    assert exc_lstat.value.code == "ARTIFACT_WRITE_FAILED"
    assert str(tmp_path) not in str(exc_lstat.value)
    _assert_sanitized_exception(exc_lstat.value)
    assert _residue_files(dest) == []

    # Sanity check normal resolve/lstat still clean up backups on success.
    assert orig_resolve(dest).exists()
    fa.fetch_artifacts(cfg, transport=_ok_transport())
    assert _residue_files(dest) == []


def test_existing_valid_artifacts_preserved_when_second_artifact_fails(tmp_path: Path) -> None:
    dest = tmp_path / "artifacts"
    cfg = fa.load_config(_base_env(dest))

    # Seed valid existing artifacts first.
    fa.fetch_artifacts(cfg, transport=_ok_transport())
    clean_path = dest / fa.CLEAN_DB_FILENAME
    prov_path = dest / fa.PROVENANCE_FILENAME
    original_clean_inode = clean_path.stat().st_ino
    original_prov_inode = prov_path.stat().st_ino

    # Attempt update where FIRST artifact is valid new bytes, SECOND fails checksum.
    new_clean = b"NEW_VALID_CLEAN_ARTIFACT_BYTES"
    env2 = _base_env(dest)
    env2[fa.ENV_CLEAN_DB_SHA256] = hashlib.sha256(new_clean).hexdigest()
    cfg2 = fa.load_config(env2)

    with pytest.raises(fa.ArtifactFetchError) as exc_info:
        fa.fetch_artifacts(cfg2, transport=_ok_transport(clean_bytes=new_clean, prov_bytes=b"BAD_PROV"))
    assert exc_info.value.code == "CHECKSUM_MISMATCH"

    # Both existing artifacts must remain completely untouched (atomic two-artifact promotion).
    assert clean_path.read_bytes() == _CLEAN_BYTES
    assert prov_path.read_bytes() == _PROV_BYTES
    assert clean_path.stat().st_ino == original_clean_inode
    assert prov_path.stat().st_ino == original_prov_inode
    assert _residue_files(dest) == []


def test_atomic_replace_occurs_only_after_both_checksums_pass(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dest = tmp_path / "artifacts"
    cfg = fa.load_config(_base_env(dest))
    replaced: list[str] = []
    orig_replace = os.replace

    def spy_replace(src, dst):
        replaced.append(Path(dst).name)
        return orig_replace(src, dst)

    monkeypatch.setattr(fa.os, "replace", spy_replace)
    fa.fetch_artifacts(cfg, transport=_ok_transport())
    assert replaced == [fa.CLEAN_DB_FILENAME, fa.PROVENANCE_FILENAME]

    # When second fails, os.replace must NOT be called even for the first artifact.
    replaced.clear()
    with pytest.raises(fa.ArtifactFetchError) as exc_info:
        fa.fetch_artifacts(cfg, transport=_ok_transport(prov_bytes=b"WRONG"))
    assert exc_info.value.code == "CHECKSUM_MISMATCH"
    assert replaced == []


@pytest.mark.parametrize(
    "bad_url",
    [
        "http://api.github.com/repos/a/b/contents/clintrace_clean.duckdb",
        "http://raw.githubusercontent.com/a/b/main/file",
        "https://evil.example.com/steal",
        "https://169.254.169.254/latest/meta-data/",
        "https://user:pass@api.github.com/repos/a/b/contents/x",
        f"https://api.github.com/repos/a/b/contents/x?token={_FAKE_TOKEN}",
        "https://api.github.com:8443/repos/a/b/contents/x",
    ],
)
def test_validate_https_url_and_unsafe_redirects_rejected(tmp_path: Path, bad_url: str) -> None:
    with pytest.raises(fa.ArtifactFetchError) as exc_info:
        fa._validate_https_url(bad_url, allowed_hosts=fa.ALLOWED_REDIRECT_HOSTS, token=_FAKE_TOKEN)
    assert exc_info.value.code in {"DOWNLOAD_FAILED", "CONFIG_INVALID"}
    assert _FAKE_TOKEN not in str(exc_info.value)

    dest = tmp_path / "artifacts"
    cfg = fa.load_config(_base_env(dest))
    transport = httpx.MockTransport(lambda req: httpx.Response(302, headers={"Location": bad_url}))
    with pytest.raises(fa.ArtifactFetchError) as redir_exc:
        fa.fetch_artifacts(cfg, transport=transport)
    assert redir_exc.value.code in {"DOWNLOAD_FAILED", "CONFIG_INVALID"}
    assert _FAKE_TOKEN not in str(redir_exc.value)
    assert _residue_files(dest) == []


def test_allowed_cross_host_redirect_strips_authorization_header(tmp_path: Path) -> None:
    dest = tmp_path / "artifacts"
    cfg = fa.load_config(_base_env(dest))
    auth_seen_on_cdn: list[str | None] = []

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.host == "api.github.com":
            name = Path(req.url.path).name
            return httpx.Response(
                302,
                headers={"Location": f"https://objects.githubusercontent.com/bucket/{name}"},
            )
        if req.url.host == "objects.githubusercontent.com":
            auth_seen_on_cdn.append(req.headers.get("authorization"))
            if req.url.path.endswith(fa.CLEAN_DB_FILENAME):
                return httpx.Response(200, content=_CLEAN_BYTES)
            return httpx.Response(200, content=_PROV_BYTES)
        return httpx.Response(404)

    fa.fetch_artifacts(cfg, transport=httpx.MockTransport(handler))
    assert auth_seen_on_cdn == [None, None]
    assert (dest / fa.CLEAN_DB_FILENAME).read_bytes() == _CLEAN_BYTES
    assert (dest / fa.PROVENANCE_FILENAME).read_bytes() == _PROV_BYTES


def test_symlink_path_traversal_and_repo_source_dirs_rejected(tmp_path: Path) -> None:
    real_dir = tmp_path / "real"
    real_dir.mkdir()
    symlink_dir = tmp_path / "sym_dir"
    symlink_dir.symlink_to(real_dir)

    # Symlink destination dir rejected.
    env_sym = _base_env(symlink_dir)
    with pytest.raises(fa.ArtifactFetchError) as exc1:
        fa.load_config(env_sym)
    assert exc1.value.code == "CONFIG_INVALID"

    # Path traversal rejected.
    env_trav = _base_env(tmp_path / "safe" / ".." / "escape")
    with pytest.raises(fa.ArtifactFetchError) as exc2:
        fa.load_config(env_trav)
    assert exc2.value.code == "CONFIG_INVALID"

    # Repository tracked source directories rejected.
    repo_root = Path(__file__).resolve().parent.parent
    for protected in ("clintrace", "dashboard", "scripts", "tests", "docs"):
        env_src = _base_env(repo_root / protected)
        with pytest.raises(fa.ArtifactFetchError) as exc3:
            fa.load_config(env_src)
        assert exc3.value.code == "CONFIG_INVALID"

    # Symlink destination file inside an otherwise valid dir rejected without modifying target.
    dest = tmp_path / "artifacts"
    dest.mkdir()
    victim = tmp_path / "victim.txt"
    victim.write_bytes(b"KEEP_ME")
    (dest / fa.CLEAN_DB_FILENAME).symlink_to(victim)
    cfg = fa.load_config(_base_env(dest))
    with pytest.raises(fa.ArtifactFetchError) as exc4:
        fa.fetch_artifacts(cfg, transport=_ok_transport())
    assert exc4.value.code == "ARTIFACT_WRITE_FAILED"
    assert victim.read_bytes() == b"KEEP_ME"
    assert _residue_files(dest) == []


def test_cli_main_never_leaks_token_and_warns_on_mutable_branch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    dest = tmp_path / "artifacts"
    env = _base_env(dest)
    env[fa.ENV_REF] = "main"
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(fa, "fetch_artifacts", lambda cfg: [
        fa.VerifiedArtifact(fa.CLEAN_DB_FILENAME, len(_CLEAN_BYTES), _CLEAN_SHA),
        fa.VerifiedArtifact(fa.PROVENANCE_FILENAME, len(_PROV_BYTES), _PROV_SHA),
    ])

    rc = fa.main()
    captured = capsys.readouterr()
    assert rc == 0
    assert "MUTABLE_REF" in captured.err
    assert _FAKE_TOKEN not in captured.out
    assert _FAKE_TOKEN not in captured.err
    payload = json.loads(captured.out)
    assert payload["status"] == "OK"
    assert payload["ref_type"] == "branch"

    # Error path must also never leak token or private paths.
    def _boom(cfg):
        raise fa.ArtifactFetchError("AUTH_FAILED", "Authentication failed while fetching clintrace_clean.duckdb.")

    monkeypatch.setattr(fa, "fetch_artifacts", _boom)
    rc2 = fa.main()
    captured2 = capsys.readouterr()
    assert rc2 == 1
    assert "AUTH_FAILED" in captured2.err
    assert _FAKE_TOKEN not in captured2.out
    assert _FAKE_TOKEN not in captured2.err
    assert str(tmp_path) not in captured2.out
    assert str(tmp_path) not in captured2.err

