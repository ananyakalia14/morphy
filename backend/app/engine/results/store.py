"""Private encrypted result storage contract aligned with PR #45 (P4-01 / P5-02).

Matches docs/P4-05-job-storage-contract.md and migrations/010_query_jobs_result_manifests.sql:
- Canonical lowercase UUID object keys: results/<uuid>.enc (caller-preallocated, never overwritten).
- Canonical UTF-8 JSON AAD: ["morphy-result-v1", org_uuid, job_uuid, object_key, lease_epoch].
- AES-256-GCM random 96-bit nonce; wire format nonce(12) || ciphertext || tag(16).
- Independent SHA-256 digests of exact plaintext and complete encrypted blob.
- 10 MiB plaintext ceiling (10 MiB + 28 B ciphertext ceiling), 24h max retention TTL.
- Bounded metadata and ciphertext reads; strict symlink/reparse-point containment.
- Explicit deletion errors (only missing file is idempotent).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import errno
import hashlib
import json
import os
from pathlib import Path
import re
import stat
from typing import Mapping, Protocol, runtime_checkable
from uuid import UUID, uuid4

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

OBJECT_KEY_RE = re.compile(
    r"^results/[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\.enc$"
)
ALLOWED_CONTENT_TYPES = frozenset(
    {"application/json", "text/csv", "application/vnd.apache.parquet"}
)
NONCE_SIZE = 12
TAG_SIZE = 16
CIPHERTEXT_OVERHEAD = NONCE_SIZE + TAG_SIZE  # 28 bytes
HARD_MAX_PLAINTEXT_BYTES = 10 * 1024 * 1024  # 10 MiB
HARD_MAX_CIPHERTEXT_BYTES = HARD_MAX_PLAINTEXT_BYTES + CIPHERTEXT_OVERHEAD
HARD_MAX_TTL_SECONDS = 24 * 3600             # 24 hours
MAX_METADATA_BYTES = 4096
_REPARSE_ATTR = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)


class StorageError(Exception):
    """Base redacted error for private result storage operations."""

    code: str = "STORAGE_ERROR"


class StorageLimitError(StorageError):
    code = "STORAGE_LIMIT_EXCEEDED"


class StorageNotFoundError(StorageError):
    code = "STORAGE_NOT_FOUND"


class StorageConflictError(StorageError):
    code = "STORAGE_OBJECT_EXISTS"


class StorageIntegrityError(StorageError):
    code = "STORAGE_INTEGRITY_FAILED"


class StorageConfigError(StorageError):
    code = "STORAGE_CONFIG_INVALID"


@dataclass(frozen=True)
class StoredArtifact:
    object_key: str
    plaintext_sha256: str
    ciphertext_sha256: str
    plaintext_bytes: int
    ciphertext_bytes: int
    content_type: str
    key_version: str
    expires_at: datetime


@dataclass(frozen=True)
class CleanupReport:
    deleted_keys: list[str] = field(default_factory=list)
    skipped_active: list[str] = field(default_factory=list)
    errors: dict[str, str] = field(default_factory=dict)


@runtime_checkable
class StorageStore(Protocol):
    async def put_encrypted(
        self,
        data: bytes,
        *,
        object_key: str,
        content_type: str,
        ttl_seconds: int,
        max_bytes: int,
        aad: bytes,
    ) -> StoredArtifact: ...

    async def get_decrypted(
        self,
        object_key: str,
        *,
        expected_plaintext_sha256: str,
        expected_ciphertext_sha256: str,
        key_version: str,
        aad: bytes,
    ) -> bytes: ...

    async def exists(self, object_key: str) -> bool: ...

    async def delete(self, object_key: str) -> None: ...

    async def list_object_keys(self) -> list[str]: ...

    async def purge_expired_or_orphans(
        self,
        *,
        committed_keys: frozenset[str],
        active_keys: frozenset[str],
        min_orphan_age_seconds: int = 300,
        now: datetime | None = None,
    ) -> CleanupReport: ...


def allocate_object_key() -> str:
    """Allocate a fresh canonical lowercase UUID object key for one job attempt."""
    return f"results/{str(uuid4()).lower()}.enc"


def build_result_aad(
    org_id: UUID | str,
    job_id: UUID | str,
    object_key: str,
    lease_epoch: int,
) -> bytes:
    """Build exact canonical UTF-8 JSON AAD per docs/P4-05-job-storage-contract.md."""
    org_uuid = str(UUID(str(org_id))).lower()
    job_uuid = str(UUID(str(job_id))).lower()
    validate_object_key(object_key)
    if isinstance(lease_epoch, bool) or not isinstance(lease_epoch, int) or lease_epoch <= 0:
        raise StorageConfigError("lease_epoch must be a positive integer.")
    canonical = json.dumps(
        ["morphy-result-v1", org_uuid, job_uuid, object_key, lease_epoch],
        separators=(",", ":"),
        ensure_ascii=True,
    )
    return canonical.encode("utf-8")


def validate_object_key(object_key: str) -> str:
    if not isinstance(object_key, str) or not OBJECT_KEY_RE.fullmatch(object_key):
        raise StorageConfigError("Invalid canonical UUID object key format.")
    return object_key


def _validate_encryption_key(key: bytes) -> None:
    if not isinstance(key, (bytes, bytearray)) or len(key) != 32:
        raise StorageConfigError("Result storage encryption key must be exactly 32 bytes.")


def _validate_sha256_hex(digest: str, label: str) -> None:
    if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise StorageIntegrityError(f"Invalid {label} digest format.")


def _is_symlink_or_reparse(path: Path) -> bool:
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return False
    if stat.S_ISLNK(info.st_mode):
        return True
    attrs = getattr(info, "st_file_attributes", 0)
    if attrs & _REPARSE_ATTR:
        return True
    return False


def _read_bounded(path: Path, max_bytes: int, label: str) -> bytes:
    if _is_symlink_or_reparse(path):
        raise StorageIntegrityError(f"Symlinks or reparse points are forbidden ({label}).")
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        raise StorageNotFoundError(f"Result artifact {label} unavailable.") from None
    except OSError as error:
        if error.errno == errno.ELOOP:
            raise StorageIntegrityError(f"Symlink blocked while reading {label}.") from None
        raise StorageError(f"Unable to open {label}.") from None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise StorageIntegrityError(f"{label} is not a regular file.")
        if st.st_size > max_bytes:
            raise StorageLimitError(f"{label} exceeds {max_bytes} bytes.")
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, min(65536, max_bytes - total + 1))
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise StorageLimitError(f"{label} exceeds {max_bytes} bytes.")
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        os.close(fd)


class LocalEncryptedStore:
    """Private filesystem AES-256-GCM store aligned with the PR #45 manifest contract.

    Never generates object keys internally, never overwrites existing artifacts,
    never silently swallows deletion failures, and rejects symlinks/reparse points.
    """

    def __init__(
        self,
        root_dir: str | Path,
        encryption_key: bytes | None = None,
        *,
        key_version: str = "aesgcm-v1",
        keys: Mapping[str, bytes] | None = None,
    ) -> None:
        if not isinstance(key_version, str) or not (1 <= len(key_version) <= 64):
            raise StorageConfigError("key_version must be 1 to 64 characters.")
        keyring: dict[str, bytes] = {}
        if keys is not None:
            for ver, val in keys.items():
                if not isinstance(ver, str) or not (1 <= len(ver) <= 64):
                    raise StorageConfigError("All key versions must be 1 to 64 characters.")
                _validate_encryption_key(val)
                keyring[ver] = bytes(val)
        if encryption_key is not None:
            _validate_encryption_key(encryption_key)
            keyring[key_version] = bytes(encryption_key)
        if key_version not in keyring:
            raise StorageConfigError("Active key_version must be present in the keyring.")

        root = Path(root_dir)
        if not root.is_absolute():
            raise StorageConfigError("Result storage root_dir must be an absolute path.")
        if _is_symlink_or_reparse(root):
            raise StorageIntegrityError("Storage root_dir must not be a symlink or reparse point.")
        root.mkdir(parents=True, exist_ok=True)
        resolved_root = root.resolve()
        results_dir = resolved_root / "results"
        if _is_symlink_or_reparse(results_dir):
            raise StorageIntegrityError("Storage results directory must not be a symlink or reparse point.")
        results_dir.mkdir(exist_ok=True)
        if results_dir.resolve().parent != resolved_root:
            raise StorageIntegrityError("Storage results directory escaped root_dir.")

        self._root = resolved_root
        self._results_dir = results_dir.resolve()
        self._keys = keyring
        self._key_version = key_version

    def _assert_container_safe(self) -> None:
        if _is_symlink_or_reparse(self._root) or _is_symlink_or_reparse(self._results_dir):
            raise StorageIntegrityError("Storage directory became a symlink or reparse point.")

    def _paths(self, object_key: str) -> tuple[Path, Path]:
        validate_object_key(object_key)
        self._assert_container_safe()
        blob_path = self._root / object_key
        meta_path = blob_path.with_suffix(".meta.json")
        if _is_symlink_or_reparse(blob_path) or _is_symlink_or_reparse(meta_path):
            raise StorageIntegrityError("Symlinks or reparse points are forbidden inside result storage.")
        if blob_path.resolve().parent != self._results_dir or meta_path.resolve().parent != self._results_dir:
            raise StorageConfigError("Object key resolved outside the storage directory.")
        return blob_path, meta_path

    def _write_exclusive_atomic(self, target: Path, payload: bytes) -> None:
        """Write to a temp file, fsync, and link exclusively so overwrites never occur."""
        self._assert_container_safe()
        tmp = target.with_name(f".{target.name}.{uuid4().hex}.tmp")
        flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(tmp, flags, 0o600)
            try:
                view = memoryview(payload)
                written = 0
                while written < len(payload):
                    n = os.write(fd, view[written:])
                    if n <= 0:
                        raise StorageError("Short write while persisting artifact.")
                    written += n
                os.fsync(fd)
            finally:
                os.close(fd)
            try:
                os.link(tmp, target)
            except FileExistsError:
                raise StorageConflictError("Result object key already exists; overwrites are forbidden.") from None
        finally:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass

    async def put_encrypted(
        self,
        data: bytes,
        *,
        object_key: str,
        content_type: str,
        ttl_seconds: int,
        max_bytes: int,
        aad: bytes,
    ) -> StoredArtifact:
        if not isinstance(data, (bytes, bytearray)):
            raise StorageConfigError("Payload must be bytes.")
        if content_type not in ALLOWED_CONTENT_TYPES:
            raise StorageConfigError(f"Unsupported result content type: {content_type}")
        if (
            isinstance(max_bytes, bool)
            or not isinstance(max_bytes, int)
            or not (1 <= max_bytes <= HARD_MAX_PLAINTEXT_BYTES)
        ):
            raise StorageConfigError("max_bytes must be between 1 and 10 MiB.")
        if (
            isinstance(ttl_seconds, bool)
            or not isinstance(ttl_seconds, int)
            or not (1 <= ttl_seconds <= HARD_MAX_TTL_SECONDS)
        ):
            raise StorageConfigError("ttl_seconds must be between 1 and 86400 seconds.")
        if not isinstance(aad, (bytes, bytearray)) or not aad:
            raise StorageConfigError("Non-empty canonical AAD binding is required.")
        if len(data) > max_bytes or len(data) > HARD_MAX_PLAINTEXT_BYTES:
            raise StorageLimitError(f"Result payload exceeds {min(max_bytes, HARD_MAX_PLAINTEXT_BYTES)} bytes.")

        blob_path, meta_path = self._paths(object_key)
        if blob_path.exists() or meta_path.exists():
            raise StorageConflictError("Result object key already exists; overwrites are forbidden.")

        plaintext = bytes(data)
        plaintext_sha256 = hashlib.sha256(plaintext).hexdigest()
        nonce = os.urandom(NONCE_SIZE)
        active_key = self._keys[self._key_version]
        ciphertext = nonce + AESGCM(active_key).encrypt(nonce, plaintext, bytes(aad))
        if len(ciphertext) != len(plaintext) + CIPHERTEXT_OVERHEAD:
            raise StorageIntegrityError("Unexpected encrypted artifact length.")
        if len(ciphertext) > HARD_MAX_CIPHERTEXT_BYTES:
            raise StorageLimitError("Encrypted artifact exceeds ciphertext ceiling.")
        ciphertext_sha256 = hashlib.sha256(ciphertext).hexdigest()
        expires_at = datetime.now(timezone.utc) + timedelta(seconds=ttl_seconds)

        meta = {
            "plaintext_sha256": plaintext_sha256,
            "ciphertext_sha256": ciphertext_sha256,
            "plaintext_bytes": len(plaintext),
            "ciphertext_bytes": len(ciphertext),
            "content_type": content_type,
            "key_version": self._key_version,
            "expires_at": expires_at.isoformat(),
        }
        meta_bytes = json.dumps(meta, separators=(",", ":")).encode("utf-8")
        if len(meta_bytes) > MAX_METADATA_BYTES:
            raise StorageLimitError("Artifact metadata exceeds maximum allowed size.")

        self._write_exclusive_atomic(blob_path, ciphertext)
        try:
            self._write_exclusive_atomic(meta_path, meta_bytes)
        except Exception:
            try:
                await self.delete(object_key)
            except StorageError:
                pass
            raise

        return StoredArtifact(
            object_key=object_key,
            plaintext_sha256=plaintext_sha256,
            ciphertext_sha256=ciphertext_sha256,
            plaintext_bytes=len(plaintext),
            ciphertext_bytes=len(ciphertext),
            content_type=content_type,
            key_version=self._key_version,
            expires_at=expires_at,
        )

    async def get_decrypted(
        self,
        object_key: str,
        *,
        expected_plaintext_sha256: str,
        expected_ciphertext_sha256: str,
        key_version: str,
        aad: bytes,
    ) -> bytes:
        _validate_sha256_hex(expected_plaintext_sha256, "plaintext_sha256")
        _validate_sha256_hex(expected_ciphertext_sha256, "ciphertext_sha256")
        if not isinstance(aad, (bytes, bytearray)) or not aad:
            raise StorageConfigError("Non-empty canonical AAD binding is required.")
        if key_version not in self._keys:
            raise StorageIntegrityError("Unknown result encryption key_version.")

        blob_path, meta_path = self._paths(object_key)
        meta_raw = _read_bounded(meta_path, MAX_METADATA_BYTES, "metadata")
        try:
            meta = json.loads(meta_raw.decode("utf-8"))
            expires_at = datetime.fromisoformat(meta["expires_at"])
        except (ValueError, KeyError, UnicodeDecodeError):
            raise StorageIntegrityError("Result artifact metadata is corrupted.") from None
        if expires_at <= datetime.now(timezone.utc):
            raise StorageNotFoundError("Result artifact expired.")
        if meta.get("key_version") != key_version:
            raise StorageIntegrityError("Result artifact key_version mismatch.")

        ciphertext = _read_bounded(blob_path, HARD_MAX_CIPHERTEXT_BYTES, "ciphertext")
        actual_cipher_sha = hashlib.sha256(ciphertext).hexdigest()
        if (
            actual_cipher_sha != expected_ciphertext_sha256
            or actual_cipher_sha != meta.get("ciphertext_sha256")
        ):
            raise StorageIntegrityError("Result artifact ciphertext checksum mismatch.")
        if len(ciphertext) < CIPHERTEXT_OVERHEAD:
            raise StorageIntegrityError("Result artifact ciphertext is truncated.")

        try:
            plaintext = AESGCM(self._keys[key_version]).decrypt(
                ciphertext[:NONCE_SIZE], ciphertext[NONCE_SIZE:], bytes(aad)
            )
        except InvalidTag:
            raise StorageIntegrityError("Result artifact GCM authentication failed.") from None

        actual_plain_sha = hashlib.sha256(plaintext).hexdigest()
        if (
            actual_plain_sha != expected_plaintext_sha256
            or actual_plain_sha != meta.get("plaintext_sha256")
        ):
            raise StorageIntegrityError("Result artifact plaintext checksum mismatch.")
        if len(plaintext) > HARD_MAX_PLAINTEXT_BYTES:
            raise StorageLimitError("Decrypted artifact exceeds 10 MiB ceiling.")
        return plaintext

    async def exists(self, object_key: str) -> bool:
        blob_path, meta_path = self._paths(object_key)
        return blob_path.is_file() or meta_path.is_file()

    async def delete(self, object_key: str) -> None:
        """Delete blob + metadata. Only FileNotFoundError is treated as idempotent."""
        blob_path, meta_path = self._paths(object_key)
        errors: list[str] = []
        for path in (blob_path, meta_path):
            try:
                path.unlink()
            except FileNotFoundError:
                continue
            except OSError as error:
                errors.append(type(error).__name__)
        if errors:
            raise StorageError(f"Failed to delete result artifact ({', '.join(errors)}).")

    async def list_object_keys(self) -> list[str]:
        self._assert_container_safe()
        keys: set[str] = set()
        for entry in os.scandir(self._results_dir):
            name = entry.name
            if name.endswith(".enc"):
                candidate = f"results/{name}"
            elif name.endswith(".meta.json"):
                candidate = f"results/{name.removesuffix('.meta.json')}.enc"
            else:
                continue
            if OBJECT_KEY_RE.fullmatch(candidate):
                keys.add(candidate)
        return sorted(keys)

    async def purge_expired_or_orphans(
        self,
        *,
        committed_keys: frozenset[str],
        active_keys: frozenset[str],
        min_orphan_age_seconds: int = 300,
        now: datetime | None = None,
    ) -> CleanupReport:
        """Safely purge expired or unreferenced orphan objects without touching active/committed ones."""
        if (
            isinstance(min_orphan_age_seconds, bool)
            or not isinstance(min_orphan_age_seconds, int)
            or min_orphan_age_seconds < 0
        ):
            raise StorageConfigError("min_orphan_age_seconds must be a non-negative integer.")
        cutoff = now if now is not None else datetime.now(timezone.utc)
        report = CleanupReport()

        for object_key in await self.list_object_keys():
            if object_key in active_keys:
                report.skipped_active.append(object_key)
                continue
            if object_key in committed_keys:
                continue
            try:
                blob_path, meta_path = self._paths(object_key)
                should_delete = False
                if meta_path.is_file():
                    try:
                        meta = json.loads(
                            _read_bounded(meta_path, MAX_METADATA_BYTES, "metadata").decode("utf-8")
                        )
                        expires_at = datetime.fromisoformat(meta["expires_at"])
                        if expires_at <= cutoff:
                            should_delete = True
                        else:
                            age = (cutoff - datetime.fromtimestamp(meta_path.stat().st_mtime, tz=timezone.utc)).total_seconds()
                            should_delete = age >= min_orphan_age_seconds
                    except (ValueError, KeyError, UnicodeDecodeError, StorageIntegrityError, StorageLimitError):
                        should_delete = True
                elif blob_path.is_file():
                    age = (cutoff - datetime.fromtimestamp(blob_path.stat().st_mtime, tz=timezone.utc)).total_seconds()
                    should_delete = age >= min_orphan_age_seconds

                if should_delete:
                    await self.delete(object_key)
                    report.deleted_keys.append(object_key)
            except StorageError as error:
                report.errors[object_key] = error.code
        return report
