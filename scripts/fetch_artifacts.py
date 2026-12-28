#!/usr/bin/env python3
"""Download and verify CohortProof deployment artifacts from a private GitHub repository.

Configuration is supplied strictly through environment variables (no hardcoded repo names,
tokens, checksums, or artifact URLs):
    CLINTRACE_ARTIFACT_REPO       Private GitHub repository as "owner/name".
    CLINTRACE_ARTIFACT_REF        Immutable 40-char commit SHA (strongly preferred) or safe
                                  branch name (mutable; weaker reproducibility).
    CLINTRACE_ARTIFACT_TOKEN      GitHub fine-grained PAT with read-only Contents access.
    CLINTRACE_CLEAN_DB_SHA256     Expected 64-char hex SHA-256 of clintrace_clean.duckdb.
    CLINTRACE_PROVENANCE_SHA256   Expected 64-char hex SHA-256 of provenance_ledger.json.
    CLINTRACE_ARTIFACTS_DIR       Destination directory for verified artifacts.
    CLINTRACE_ARTIFACT_TIMEOUT_SECONDS  Optional request timeout (default 60s, max 300s).

Security properties:
- HTTPS only via https://api.github.com with `Authorization: Bearer <token>` and
  `Accept: application/vnd.github.raw+json`.
- Manual redirect handling: allows only HTTPS redirects to GitHub-controlled hosts and
  strips the `Authorization` header on any cross-host redirect.
- Streams bytes directly to per-artifact temporary files opened with O_NOFOLLOW | O_EXCL,
  hashes while streaming, enforces non-empty content and `hmac.compare_digest` SHA-256
  match, flushes and fsyncs, applies mode `0444`, stages backups of existing artifacts,
  and performs rollback-safe sequential `os.replace()` promotion of BOTH artifacts only
  after BOTH pass validation. Note: POSIX cannot atomically swap two distinct filenames in
  one syscall; if a hard kill (SIGKILL) or power loss occurs mid-promotion, re-running the
  downloader restores consistency.
- Sanitizes all failure exceptions with `from None` so neither `__cause__`, `__context__`,
  nor tracebacks retain raw HTTPX or OS exceptions containing tokens, URLs, or private paths.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import stat
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Final
from urllib.parse import quote, urlsplit

import httpx

GITHUB_API_BASE: Final[str] = "https://api.github.com"
ALLOWED_API_HOST: Final[str] = "api.github.com"
ALLOWED_REDIRECT_HOSTS: Final[frozenset[str]] = frozenset(
    {
        "api.github.com",
        "raw.githubusercontent.com",
        "objects.githubusercontent.com",
        "codeload.github.com",
    }
)
MAX_REDIRECTS: Final[int] = 3
DEFAULT_TIMEOUT_SECONDS: Final[float] = 60.0
MAX_TIMEOUT_SECONDS: Final[float] = 300.0
STREAM_CHUNK_BYTES: Final[int] = 65536
ARTIFACT_FILE_MODE: Final[int] = 0o444

CLEAN_DB_FILENAME: Final[str] = "clintrace_clean.duckdb"
PROVENANCE_FILENAME: Final[str] = "provenance_ledger.json"
ARTIFACT_FILENAMES: Final[tuple[str, str]] = (CLEAN_DB_FILENAME, PROVENANCE_FILENAME)

ENV_REPO: Final[str] = "CLINTRACE_ARTIFACT_REPO"
ENV_REF: Final[str] = "CLINTRACE_ARTIFACT_REF"
ENV_TOKEN: Final[str] = "CLINTRACE_ARTIFACT_TOKEN"
ENV_CLEAN_DB_SHA256: Final[str] = "CLINTRACE_CLEAN_DB_SHA256"
ENV_PROVENANCE_SHA256: Final[str] = "CLINTRACE_PROVENANCE_SHA256"
ENV_ARTIFACTS_DIR: Final[str] = "CLINTRACE_ARTIFACTS_DIR"
ENV_TIMEOUT_SECONDS: Final[str] = "CLINTRACE_ARTIFACT_TIMEOUT_SECONDS"

_REPO_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_COMMIT_SHA_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-fA-F]{40}$")
_BRANCH_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,127}$")
_SHA256_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-fA-F]{64}$")

_REPO_ROOT: Final[Path] = Path(__file__).resolve().parent.parent
_PROTECTED_SOURCE_DIRS: Final[tuple[Path, ...]] = tuple(
    (_REPO_ROOT / name).resolve()
    for name in ("clintrace", "dashboard", "scripts", "tests", "docs", ".git")
)


class ArtifactFetchError(RuntimeError):
    """Fail-closed exception carrying a stable, non-sensitive error code."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(f"[{code}] {message}")
        self.__cause__ = None
        self.__context__ = None
        self.__suppress_context__ = True


@dataclass(frozen=True)
class ArtifactConfig:
    """Validated runtime configuration for private GitHub artifact retrieval."""

    repo: str
    ref: str
    ref_type: str  # "commit_sha" or "branch"
    token: str
    dest_dir: Path
    expected_sha256: dict[str, str]
    timeout_seconds: float


@dataclass(frozen=True)
class VerifiedArtifact:
    """Metadata for a downloaded, checksum-verified, atomically promoted artifact."""

    filename: str
    bytes_written: int
    sha256: str


@dataclass(frozen=True)
class _StagedArtifact:
    filename: str
    tmp_path: Path
    final_path: Path
    bytes_written: int
    sha256: str


def _require_env(env: Mapping[str, str], name: str) -> str:
    value = env.get(name)
    if value is None or not value.strip():
        raise ArtifactFetchError("CONFIG_MISSING", f"Required environment variable {name} is missing or empty.")
    return value


def _validate_repo(raw_repo: str) -> str:
    if raw_repo != raw_repo.strip() or not _REPO_RE.fullmatch(raw_repo):
        raise ArtifactFetchError("CONFIG_INVALID", f"{ENV_REPO} must be in valid owner/name format.")
    owner, name = raw_repo.split("/", 1)
    if owner in {".", ".."} or name in {".", ".."} or ".." in owner or ".." in name:
        raise ArtifactFetchError("CONFIG_INVALID", f"{ENV_REPO} contains disallowed path segments.")
    return raw_repo


def _validate_ref(raw_ref: str) -> tuple[str, str]:
    if raw_ref != raw_ref.strip():
        raise ArtifactFetchError("CONFIG_INVALID", f"{ENV_REF} must not contain leading or trailing whitespace.")
    if _COMMIT_SHA_RE.fullmatch(raw_ref):
        return raw_ref.lower(), "commit_sha"
    if (
        not _BRANCH_RE.fullmatch(raw_ref)
        or ".." in raw_ref
        or "//" in raw_ref
        or raw_ref.endswith("/")
        or raw_ref.endswith(".lock")
        or raw_ref.endswith(".")
    ):
        raise ArtifactFetchError(
            "CONFIG_INVALID",
            f"{ENV_REF} must be a 40-char hex commit SHA or valid branch name.",
        )
    return raw_ref, "branch"


def _validate_token(raw_token: str) -> str:
    if raw_token != raw_token.strip() or any(ch.isspace() for ch in raw_token):
        raise ArtifactFetchError("CONFIG_INVALID", f"{ENV_TOKEN} must not contain whitespace.")
    return raw_token


def _validate_sha256(raw_digest: str, env_name: str) -> str:
    if raw_digest != raw_digest.strip() or not _SHA256_RE.fullmatch(raw_digest):
        raise ArtifactFetchError("CONFIG_INVALID", f"{env_name} must be a 64-character hexadecimal SHA-256 digest.")
    return raw_digest.lower()


def _safe_resolve(path: Path, *, code: str, label: str) -> Path:
    err: ArtifactFetchError | None = None
    try:
        return path.resolve()
    except (OSError, RuntimeError):
        err = ArtifactFetchError(code, f"Could not resolve path for {label}.")
    raise err


def _safe_is_symlink(path: Path, *, code: str, label: str) -> bool:
    err: ArtifactFetchError | None = None
    try:
        return path.is_symlink()
    except OSError:
        err = ArtifactFetchError(code, f"Could not inspect symlink status for {label}.")
    raise err


def _safe_exists(path: Path, *, code: str, label: str) -> bool:
    err: ArtifactFetchError | None = None
    try:
        return path.exists()
    except OSError:
        err = ArtifactFetchError(code, f"Could not check existence for {label}.")
    raise err


def _safe_is_dir(path: Path, *, code: str, label: str) -> bool:
    err: ArtifactFetchError | None = None
    try:
        return path.is_dir()
    except OSError:
        err = ArtifactFetchError(code, f"Could not verify directory status for {label}.")
    raise err


def _safe_lstat(path: Path, *, code: str, label: str) -> os.stat_result:
    err: ArtifactFetchError | None = None
    try:
        return path.lstat()
    except OSError:
        err = ArtifactFetchError(code, f"Could not inspect file metadata for {label}.")
    raise err


def _validate_dest_dir(raw_dest: str) -> Path:
    if "\x00" in raw_dest:
        raise ArtifactFetchError("CONFIG_INVALID", f"{ENV_ARTIFACTS_DIR} contains invalid characters.")
    if raw_dest != raw_dest.strip():
        raise ArtifactFetchError("CONFIG_INVALID", f"{ENV_ARTIFACTS_DIR} must not have surrounding whitespace.")
    candidate = Path(raw_dest)
    if ".." in candidate.parts:
        raise ArtifactFetchError("CONFIG_INVALID", f"{ENV_ARTIFACTS_DIR} must not contain parent-directory traversal.")
    if _safe_is_symlink(candidate, code="CONFIG_INVALID", label=ENV_ARTIFACTS_DIR):
        raise ArtifactFetchError("CONFIG_INVALID", f"{ENV_ARTIFACTS_DIR} must not be a symlink.")
    if _safe_exists(candidate, code="CONFIG_INVALID", label=ENV_ARTIFACTS_DIR) and not _safe_is_dir(
        candidate, code="CONFIG_INVALID", label=ENV_ARTIFACTS_DIR
    ):
        raise ArtifactFetchError("CONFIG_INVALID", f"{ENV_ARTIFACTS_DIR} must reference a directory.")

    resolved = _safe_resolve(candidate, code="CONFIG_INVALID", label=ENV_ARTIFACTS_DIR)
    for protected in _PROTECTED_SOURCE_DIRS:
        if resolved == protected or resolved.is_relative_to(protected):
            raise ArtifactFetchError(
                "CONFIG_INVALID",
                f"{ENV_ARTIFACTS_DIR} must not point into repository source directories.",
            )
    return candidate


def _validate_timeout(env: Mapping[str, str]) -> float:
    raw = env.get(ENV_TIMEOUT_SECONDS)
    if raw is None or not raw.strip():
        return DEFAULT_TIMEOUT_SECONDS
    err: ArtifactFetchError | None = None
    try:
        timeout = float(raw)
    except ValueError:
        err = ArtifactFetchError("CONFIG_INVALID", f"{ENV_TIMEOUT_SECONDS} must be a positive number.")
    if err is not None:
        raise err
    if not (0.0 < timeout <= MAX_TIMEOUT_SECONDS):
        raise ArtifactFetchError(
            "CONFIG_INVALID",
            f"{ENV_TIMEOUT_SECONDS} must be greater than 0 and at most {int(MAX_TIMEOUT_SECONDS)}.",
        )
    return timeout


def load_config(env: Mapping[str, str] | None = None) -> ArtifactConfig:
    """Read and strictly validate downloader configuration from environment variables."""
    source = os.environ if env is None else env
    repo = _validate_repo(_require_env(source, ENV_REPO))
    ref, ref_type = _validate_ref(_require_env(source, ENV_REF))
    token = _validate_token(_require_env(source, ENV_TOKEN))
    clean_sha = _validate_sha256(_require_env(source, ENV_CLEAN_DB_SHA256), ENV_CLEAN_DB_SHA256)
    prov_sha = _validate_sha256(_require_env(source, ENV_PROVENANCE_SHA256), ENV_PROVENANCE_SHA256)
    dest_dir = _validate_dest_dir(_require_env(source, ENV_ARTIFACTS_DIR))
    timeout_seconds = _validate_timeout(source)

    return ArtifactConfig(
        repo=repo,
        ref=ref,
        ref_type=ref_type,
        token=token,
        dest_dir=dest_dir,
        expected_sha256={
            CLEAN_DB_FILENAME: clean_sha,
            PROVENANCE_FILENAME: prov_sha,
        },
        timeout_seconds=timeout_seconds,
    )


def _validate_https_url(url: str, *, allowed_hosts: frozenset[str], token: str) -> str:
    """Validate HTTPS scheme, allowed host, absence of embedded credentials, and no token in URL."""
    if not url or any(ch.isspace() for ch in url):
        raise ArtifactFetchError("DOWNLOAD_FAILED", "Invalid artifact download URL.")
    if token and token in url:
        raise ArtifactFetchError("CONFIG_INVALID", "Authentication token must never appear in request URLs.")
    parts = urlsplit(url)
    if parts.scheme.lower() != "https":
        raise ArtifactFetchError("DOWNLOAD_FAILED", "Only HTTPS URLs are permitted for artifact downloads.")
    if parts.username is not None or parts.password is not None:
        raise ArtifactFetchError("DOWNLOAD_FAILED", "Embedded credentials in URLs are not permitted.")
    hostname = (parts.hostname or "").lower()
    if hostname not in allowed_hosts:
        raise ArtifactFetchError("DOWNLOAD_FAILED", "Redirect or target host is not in the GitHub allowlist.")
    if parts.port not in (None, 443):
        raise ArtifactFetchError("DOWNLOAD_FAILED", "Only standard HTTPS port 443 is permitted.")
    return url


def _build_artifact_url(config: ArtifactConfig, filename: str) -> str:
    if filename not in ARTIFACT_FILENAMES:
        raise ArtifactFetchError("CONFIG_INVALID", "Requested artifact name is not permitted.")
    encoded_ref = quote(config.ref, safe="")
    url = f"{GITHUB_API_BASE}/repos/{config.repo}/contents/{filename}?ref={encoded_ref}"
    return _validate_https_url(url, allowed_hosts=frozenset({ALLOWED_API_HOST}), token=config.token)


def _ensure_dest_dir(dest_dir: Path) -> None:
    if _safe_is_symlink(dest_dir, code="ARTIFACT_WRITE_FAILED", label="destination directory"):
        raise ArtifactFetchError("ARTIFACT_WRITE_FAILED", "Destination directory must not be a symlink.")
    err: ArtifactFetchError | None = None
    try:
        dest_dir.mkdir(parents=True, exist_ok=True, mode=0o755)
    except OSError:
        err = ArtifactFetchError("ARTIFACT_WRITE_FAILED", "Could not create artifact destination directory.")
    if err is not None:
        raise err
    if _safe_is_symlink(dest_dir, code="ARTIFACT_WRITE_FAILED", label="destination directory") or not _safe_is_dir(
        dest_dir, code="ARTIFACT_WRITE_FAILED", label="destination directory"
    ):
        raise ArtifactFetchError("ARTIFACT_WRITE_FAILED", "Destination path is not a safe directory.")


def _open_temp_file(dest_dir: Path, filename: str) -> tuple[Path, int]:
    tmp_name = f".{filename}.{secrets.token_hex(8)}.tmp"
    tmp_path = dest_dir / tmp_name
    tmp_resolved = _safe_resolve(tmp_path, code="ARTIFACT_WRITE_FAILED", label=f"staging path for {filename}")
    dest_resolved = _safe_resolve(dest_dir, code="ARTIFACT_WRITE_FAILED", label="destination directory")
    if tmp_resolved.parent != dest_resolved:
        raise ArtifactFetchError("ARTIFACT_WRITE_FAILED", "Temporary file path escaped destination directory.")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd: int | None = None
    err: ArtifactFetchError | None = None
    try:
        fd = os.open(tmp_path, flags, 0o600)
    except OSError:
        err = ArtifactFetchError("ARTIFACT_WRITE_FAILED", f"Could not create temporary file for {filename}.")
    if err is not None or fd is None:
        raise err or ArtifactFetchError("ARTIFACT_WRITE_FAILED", f"Could not create temporary file for {filename}.")
    return tmp_path, fd


def _remove_file_if_exists(path: Path) -> None:
    try:
        if path.exists() or path.is_symlink():
            path.unlink()
    except OSError:
        # Best-effort cleanup of a failed temporary file; original error takes precedence.
        pass


def _remove_file_strict(path: Path) -> None:
    """Strictly remove a newly promoted rollback target; raises OSError if deletion fails."""
    path.unlink(missing_ok=True)


def _fsync_directory(dest_dir: Path) -> None:
    if not hasattr(os, "O_RDONLY") or not hasattr(os, "fsync"):
        return
    try:
        dir_fd = os.open(dest_dir, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(dir_fd)
    except OSError:
        pass
    finally:
        os.close(dir_fd)


def _download_single_to_staging(
    client: httpx.Client,
    config: ArtifactConfig,
    filename: str,
) -> _StagedArtifact:
    if filename not in ARTIFACT_FILENAMES:
        raise ArtifactFetchError("CONFIG_INVALID", "Requested artifact name is not permitted.")
    final_path = config.dest_dir / filename
    dest_resolved = _safe_resolve(config.dest_dir, code="ARTIFACT_WRITE_FAILED", label="destination directory")
    final_resolved = _safe_resolve(final_path, code="ARTIFACT_WRITE_FAILED", label=filename)
    if (
        _safe_is_symlink(final_path, code="ARTIFACT_WRITE_FAILED", label=filename)
        or final_resolved.parent != dest_resolved
    ):
        raise ArtifactFetchError("ARTIFACT_WRITE_FAILED", f"Unsafe destination target for {filename}.")

    url = _build_artifact_url(config, filename)
    expected_sha = config.expected_sha256[filename]
    api_headers = {
        "Authorization": f"Bearer {config.token}",
        "Accept": "application/vnd.github.raw+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    redirect_headers = {
        "Accept": "application/octet-stream",
    }

    current_url = url
    current_headers = api_headers
    redirects_followed = 0
    tmp_path: Path | None = None

    while True:
        deferred_error: ArtifactFetchError | None = None
        try:
            with client.stream("GET", current_url, headers=current_headers) as response:
                status = response.status_code
                if status in (301, 302, 303, 307, 308):
                    redirects_followed += 1
                    if redirects_followed > MAX_REDIRECTS:
                        raise ArtifactFetchError("DOWNLOAD_FAILED", f"Too many redirects while fetching {filename}.")
                    location = response.headers.get("location")
                    if not location:
                        raise ArtifactFetchError("DOWNLOAD_FAILED", f"Redirect missing location header for {filename}.")
                    next_url = _validate_https_url(
                        location,
                        allowed_hosts=ALLOWED_REDIRECT_HOSTS,
                        token=config.token,
                    )
                    next_host = (urlsplit(next_url).hostname or "").lower()
                    current_url = next_url
                    current_headers = api_headers if next_host == ALLOWED_API_HOST else redirect_headers
                    continue

                if status in (401, 403):
                    raise ArtifactFetchError("AUTH_FAILED", f"Authentication failed while fetching {filename}.")
                if status == 404:
                    raise ArtifactFetchError("ARTIFACT_NOT_FOUND", f"Artifact {filename} was not found.")
                if status != 200:
                    raise ArtifactFetchError("DOWNLOAD_FAILED", f"Unexpected HTTP status {status} for {filename}.")

                tmp_path, fd = _open_temp_file(config.dest_dir, filename)
                hasher = hashlib.sha256()
                bytes_written = 0
                stream_error: ArtifactFetchError | None = None
                try:
                    with os.fdopen(fd, "wb") as handle:
                        for chunk in response.iter_bytes(chunk_size=STREAM_CHUNK_BYTES):
                            if not chunk:
                                continue
                            handle.write(chunk)
                            hasher.update(chunk)
                            bytes_written += len(chunk)
                        handle.flush()
                        os.fsync(handle.fileno())
                except httpx.TimeoutException:
                    stream_error = ArtifactFetchError("DOWNLOAD_TIMEOUT", f"Timed out while streaming {filename}.")
                except httpx.HTTPError:
                    stream_error = ArtifactFetchError("DOWNLOAD_FAILED", f"Stream interrupted while fetching {filename}.")
                except OSError:
                    stream_error = ArtifactFetchError("ARTIFACT_WRITE_FAILED", f"Failed writing temporary file for {filename}.")
                if stream_error is not None:
                    _remove_file_if_exists(tmp_path)
                    raise stream_error

                if bytes_written == 0:
                    _remove_file_if_exists(tmp_path)
                    raise ArtifactFetchError("ARTIFACT_EMPTY", f"Downloaded artifact {filename} is empty.")

                actual_sha = hasher.hexdigest().lower()
                if not hmac.compare_digest(actual_sha, expected_sha):
                    _remove_file_if_exists(tmp_path)
                    raise ArtifactFetchError("CHECKSUM_MISMATCH", f"SHA-256 verification failed for {filename}.")

                chmod_error: ArtifactFetchError | None = None
                try:
                    os.chmod(tmp_path, ARTIFACT_FILE_MODE)
                except OSError:
                    chmod_error = ArtifactFetchError("ARTIFACT_WRITE_FAILED", f"Failed setting file mode for {filename}.")
                if chmod_error is not None:
                    _remove_file_if_exists(tmp_path)
                    raise chmod_error

                return _StagedArtifact(
                    filename=filename,
                    tmp_path=tmp_path,
                    final_path=final_path,
                    bytes_written=bytes_written,
                    sha256=actual_sha,
                )
        except ArtifactFetchError as exc:
            deferred_error = exc
        except httpx.TimeoutException:
            deferred_error = ArtifactFetchError("DOWNLOAD_TIMEOUT", f"Timed out connecting while fetching {filename}.")
        except httpx.HTTPError:
            deferred_error = ArtifactFetchError("DOWNLOAD_FAILED", f"Network error while fetching {filename}.")

        if deferred_error is not None:
            if tmp_path is not None:
                _remove_file_if_exists(tmp_path)
            deferred_error.__cause__ = None
            deferred_error.__context__ = None
            deferred_error.__suppress_context__ = True
            raise deferred_error


def _create_backup(dest_dir: Path, final_path: Path, filename: str) -> Path:
    """Create a same-directory backup preserving the existing file's bytes and mode."""
    backup_path = dest_dir / f".{filename}.{secrets.token_hex(8)}.bak"
    dest_resolved = _safe_resolve(dest_dir, code="ARTIFACT_WRITE_FAILED", label="destination directory")
    backup_resolved = _safe_resolve(backup_path, code="ARTIFACT_WRITE_FAILED", label=f"backup for {filename}")
    if backup_resolved.parent != dest_resolved:
        raise ArtifactFetchError("ARTIFACT_WRITE_FAILED", f"Unsafe backup path for {filename}.")
    try:
        # Hard link is instant, zero-copy, and preserves the original inode and mode.
        os.link(final_path, backup_path)
        return backup_path
    except OSError:
        pass

    # Fallback: safe copy opened with O_NOFOLLOW | O_EXCL if hard links are unsupported.
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    backup_err: ArtifactFetchError | None = None
    try:
        mode = stat.S_IMODE(_safe_lstat(final_path, code="ARTIFACT_WRITE_FAILED", label=filename).st_mode)
        in_flags = os.O_RDONLY | (getattr(os, "O_NOFOLLOW", 0))
        in_fd = os.open(final_path, in_flags)
        out_fd = os.open(backup_path, flags, 0o600)
        try:
            with os.fdopen(in_fd, "rb") as src, os.fdopen(out_fd, "wb") as dst:
                while True:
                    chunk = src.read(STREAM_CHUNK_BYTES)
                    if not chunk:
                        break
                    dst.write(chunk)
                dst.flush()
                os.fsync(dst.fileno())
        except OSError:
            _remove_file_if_exists(backup_path)
            raise
        os.chmod(backup_path, mode)
        return backup_path
    except ArtifactFetchError as exc:
        _remove_file_if_exists(backup_path)
        backup_err = exc
    except OSError:
        _remove_file_if_exists(backup_path)
        backup_err = ArtifactFetchError("ARTIFACT_WRITE_FAILED", f"Failed backing up existing {filename}.")
    raise backup_err


def _promote_staged_artifacts(dest_dir: Path, staged: list[_StagedArtifact]) -> list[VerifiedArtifact]:
    """Promote both staged artifacts with rollback if either replacement fails.

    This is rollback-safe across two sequential `os.replace()` calls (not a single
    OS-level multi-file atomic syscall). Backups are deleted ONLY after the entire
    promotion succeeds or after rollback confirms prior artifacts were restored.
    If restoring any prior artifact fails, its backup is preserved on disk as
    recovery material and `ARTIFACT_WRITE_FAILED` is raised with an incomplete-rollback
    message.
    """
    backups: dict[str, Path] = {}
    existed_before: dict[str, bool] = {}
    promoted_items: list[_StagedArtifact] = []
    preserve_backups: set[str] = set()
    try:
        dest_resolved = _safe_resolve(dest_dir, code="ARTIFACT_WRITE_FAILED", label="destination directory")
        # Step 1: Validate targets/staged files and back up any existing destination files.
        for item in staged:
            final_resolved = _safe_resolve(item.final_path, code="ARTIFACT_WRITE_FAILED", label=item.filename)
            if (
                _safe_is_symlink(item.final_path, code="ARTIFACT_WRITE_FAILED", label=item.filename)
                or final_resolved.parent != dest_resolved
            ):
                raise ArtifactFetchError("ARTIFACT_WRITE_FAILED", f"Unsafe destination target for {item.filename}.")
            st = _safe_lstat(item.tmp_path, code="ARTIFACT_WRITE_FAILED", label=f"staged {item.filename}")
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
                raise ArtifactFetchError("ARTIFACT_WRITE_FAILED", f"Staged artifact {item.filename} is invalid.")
            if _safe_exists(item.final_path, code="ARTIFACT_WRITE_FAILED", label=item.filename):
                target_st = _safe_lstat(item.final_path, code="ARTIFACT_WRITE_FAILED", label=item.filename)
                if not stat.S_ISREG(target_st.st_mode):
                    raise ArtifactFetchError("ARTIFACT_WRITE_FAILED", f"Existing target {item.filename} is not a regular file.")
                existed_before[item.filename] = True
                backups[item.filename] = _create_backup(dest_dir, item.final_path, item.filename)
            else:
                existed_before[item.filename] = False

        # Step 2: Sequentially replace targets; roll back ALL prior replacements on failure.
        for item in staged:
            replace_err: ArtifactFetchError | None = None
            try:
                os.replace(item.tmp_path, item.final_path)
            except OSError:
                rollback_failed = False
                for prior in reversed(promoted_items):
                    try:
                        if existed_before.get(prior.filename, False) and prior.filename in backups:
                            os.replace(backups[prior.filename], prior.final_path)
                            # Backup was consumed by restoring the original file.
                            backups.pop(prior.filename, None)
                        else:
                            _remove_file_strict(prior.final_path)
                    except OSError:
                        rollback_failed = True
                        if prior.filename in backups:
                            # Never delete the only surviving copy of an original artifact.
                            preserve_backups.add(prior.filename)
                if not rollback_failed:
                    msg = f"Failed promoting verified {item.filename}; rollback completed."
                elif preserve_backups:
                    msg = (
                        f"Failed promoting verified {item.filename}; rollback was incomplete "
                        "and recoverable backup file was preserved."
                    )
                else:
                    msg = f"Failed promoting verified {item.filename}; rollback was incomplete."
                replace_err = ArtifactFetchError("ARTIFACT_WRITE_FAILED", msg)
            if replace_err is not None:
                raise replace_err
            promoted_items.append(item)

        _fsync_directory(dest_dir)
        return [
            VerifiedArtifact(
                filename=item.filename,
                bytes_written=item.bytes_written,
                sha256=item.sha256,
            )
            for item in staged
        ]
    finally:
        for name, backup_path in backups.items():
            if name in preserve_backups:
                continue
            _remove_file_if_exists(backup_path)
        _fsync_directory(dest_dir)


def fetch_artifacts(
    config: ArtifactConfig,
    *,
    transport: httpx.BaseTransport | None = None,
) -> list[VerifiedArtifact]:
    """Download, verify, and rollback-safely promote both deployment artifacts.

    Both artifacts are fully downloaded, hashed, checked for non-empty content,
    fsynced, and chmodded to `0444` inside temporary files BEFORE either destination
    file is replaced. Backups are created before promotion so a failure on the second
    replacement rolls back the first. Note: sequential `os.replace()` calls are
    rollback-safe on application errors, not a single multi-file OS atomic transaction.
    """
    _ensure_dest_dir(config.dest_dir)
    staged: list[_StagedArtifact] = []
    client = httpx.Client(
        timeout=httpx.Timeout(config.timeout_seconds),
        follow_redirects=False,
        transport=transport,
    )
    try:
        try:
            for filename in ARTIFACT_FILENAMES:
                staged.append(_download_single_to_staging(client, config, filename))
        finally:
            client.close()

        return _promote_staged_artifacts(config.dest_dir, staged)
    finally:
        for item in staged:
            _remove_file_if_exists(item.tmp_path)


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for startup artifact retrieval."""
    del argv
    try:
        config = load_config()
        if config.ref_type == "branch":
            print(
                json.dumps(
                    {
                        "status": "WARNING",
                        "code": "MUTABLE_REF",
                        "message": "Using a mutable branch reference; an immutable 40-char commit SHA is preferred.",
                    }
                ),
                file=sys.stderr,
            )
        artifacts = fetch_artifacts(config)
    except ArtifactFetchError as exc:
        print(
            json.dumps({"status": "ERROR", "code": exc.code, "message": str(exc)}),
            file=sys.stderr,
        )
        return 1

    print(
        json.dumps(
            {
                "status": "OK",
                "ref_type": config.ref_type,
                "artifacts": [
                    {
                        "filename": item.filename,
                        "bytes": item.bytes_written,
                        "sha256": item.sha256,
                    }
                    for item in artifacts
                ],
            }
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

