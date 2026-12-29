"""Private encrypted result storage primitives (Phase 5)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
from typing import Protocol, runtime_checkable
from uuid import uuid4

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

_OBJECT_KEY = re.compile(r"^results/[0-9a-f]{32}\.enc$")
_ALLOWED_CONTENT_TYPES = frozenset(
    {"application/json", "text/csv", "application/vnd.apache.parquet"}
)
_NONCE_SIZE = 12
HARD_MAX_STORAGE_BYTES = 16 * 1024 * 1024  # 16 MiB safety ceiling
HARD_MAX_TTL_SECONDS = 7 * 24 * 3600       # 7 days safety ceiling


class StorageError(Exception):
    """Base redacted error for private result storage operations."""

    code: str = "STORAGE_ERROR"


class StorageLimitError(StorageError):
    code = "STORAGE_LIMIT_EXCEEDED"


class StorageNotFoundError(StorageError):
    code = "STORAGE_NOT_FOUND"


class StorageIntegrityError(StorageError):
    code = "STORAGE_INTEGRITY_FAILED"


class StorageConfigError(StorageError):
    code = "STORAGE_CONFIG_INVALID"


@dataclass(frozen=True)
class StoredArtifact:
    object_key: str
    sha256: str
    plaintext_bytes: int
    ciphertext_bytes: int
    content_type: str
    key_version: str
    expires_at: datetime


@runtime_checkable
class StorageStore(Protocol):
    async def put_encrypted(
        self,
        data: bytes,
        *,
        content_type: str,
        ttl_seconds: int,
        max_bytes: int,
        aad: bytes,
    ) -> StoredArtifact: ...

    async def get_decrypted(
        self,
        object_key: str,
        *,
        expected_sha256: str,
        aad: bytes,
    ) -> bytes: ...

    async def delete(self, object_key: str) -> None: ...

    async def purge_expired(self, now: datetime | None = None) -> int: ...


def _validate_key(object_key: str) -> str:
    if not isinstance(object_key, str) or not _OBJECT_KEY.fullmatch(object_key):
        raise StorageConfigError("Invalid opaque object key format.")
    return object_key


def _validate_encryption_key(key: bytes) -> None:
    if not isinstance(key, (bytes, bytearray)) or len(key) != 32:
        raise StorageConfigError("Result storage encryption key must be exactly 32 bytes.")


class LocalEncryptedStore:
    """Private filesystem AES-256-GCM store with strict path isolation and expiry metadata.

    Intended for local development, integration testing, and single-node workers.
    Never exposes public URLs; reads always require AAD matching (org_id, job_id, object_key)
    and a verified SHA-256 digest of the stored ciphertext.
    """

    def __init__(
        self,
        root_dir: str | Path,
        encryption_key: bytes,
        *,
        key_version: str = "aesgcm-v1",
    ) -> None:
        _validate_encryption_key(encryption_key)
        root = Path(root_dir)
        if not root.is_absolute():
            raise StorageConfigError("Result storage root_dir must be an absolute path.")
        root.mkdir(parents=True, exist_ok=True)
        self._root = root.resolve()
        self._results_dir = self._root / "results"
        self._results_dir.mkdir(exist_ok=True)
        self._key = bytes(encryption_key)
        self._key_version = key_version

    def _paths(self, object_key: str) -> tuple[Path, Path]:
        _validate_key(object_key)
        blob_path = self._root / object_key
        meta_path = blob_path.with_suffix(".meta.json")
        if blob_path.resolve().parent != self._results_dir:
            raise StorageConfigError("Object key resolved outside the storage directory.")
        if blob_path.is_symlink() or meta_path.is_symlink():
            raise StorageIntegrityError("Symlinks are forbidden inside result storage.")
        return blob_path, meta_path

    def _write_atomic(self, target: Path, payload: bytes) -> None:
        tmp = target.with_name(f".{target.name}.{uuid4().hex}.tmp")
        try:
            with open(tmp, "wb") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, target)
        finally:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass

    async def put_encrypted(
        self,
        data: bytes,
        *,
        content_type: str,
        ttl_seconds: int,
        max_bytes: int,
        aad: bytes,
    ) -> StoredArtifact:
        if not isinstance(data, (bytes, bytearray)):
            raise StorageConfigError("Payload must be bytes.")
        if content_type not in _ALLOWED_CONTENT_TYPES:
            raise StorageConfigError(f"Unsupported result content type: {content_type}")
        if isinstance(max_bytes, bool) or not isinstance(max_bytes, int) or not (1 <= max_bytes <= HARD_MAX_STORAGE_BYTES):
            raise StorageConfigError("max_bytes must be between 1 and 16 MiB.")
        if isinstance(ttl_seconds, bool) or not isinstance(ttl_seconds, int) or not (1 <= ttl_seconds <= HARD_MAX_TTL_SECONDS):
            raise StorageConfigError("ttl_seconds must be between 1 and 604800 seconds.")
        if not isinstance(aad, (bytes, bytearray)) or not aad:
            raise StorageConfigError("Non-empty AAD binding is required for encryption.")
        if len(data) > max_bytes:
            raise StorageLimitError(f"Result payload exceeds {max_bytes} bytes.")

        object_key = f"results/{uuid4().hex}.enc"
        blob_path, meta_path = self._paths(object_key)
        nonce = os.urandom(_NONCE_SIZE)
        bound_aad = bytes(aad) + b"|" + object_key.encode("ascii")
        ciphertext = nonce + AESGCM(self._key).encrypt(nonce, bytes(data), bound_aad)
        digest = hashlib.sha256(ciphertext).hexdigest()
        expires_at = datetime.now(timezone.utc) + timedelta(seconds=ttl_seconds)

        meta = {
            "sha256": digest,
            "plaintext_bytes": len(data),
            "ciphertext_bytes": len(ciphertext),
            "content_type": content_type,
            "key_version": self._key_version,
            "expires_at": expires_at.isoformat(),
        }
        self._write_atomic(blob_path, ciphertext)
        try:
            self._write_atomic(meta_path, json.dumps(meta, separators=(",", ":")).encode("utf-8"))
        except Exception:
            await self.delete(object_key)
            raise
        return StoredArtifact(
            object_key=object_key,
            sha256=digest,
            plaintext_bytes=len(data),
            ciphertext_bytes=len(ciphertext),
            content_type=content_type,
            key_version=self._key_version,
            expires_at=expires_at,
        )

    async def get_decrypted(
        self,
        object_key: str,
        *,
        expected_sha256: str,
        aad: bytes,
    ) -> bytes:
        if not isinstance(aad, (bytes, bytearray)) or not aad:
            raise StorageConfigError("Non-empty AAD binding is required for decryption.")
        blob_path, meta_path = self._paths(object_key)
        if not blob_path.is_file() or not meta_path.is_file():
            raise StorageNotFoundError("Result artifact unavailable.")
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            expires_at = datetime.fromisoformat(meta["expires_at"])
        except (ValueError, KeyError, OSError):
            raise StorageIntegrityError("Result artifact metadata is corrupted.") from None
        if expires_at <= datetime.now(timezone.utc):
            await self.delete(object_key)
            raise StorageNotFoundError("Result artifact expired.")

        ciphertext = blob_path.read_bytes()
        actual_sha256 = hashlib.sha256(ciphertext).hexdigest()
        if actual_sha256 != expected_sha256 or actual_sha256 != meta.get("sha256"):
            raise StorageIntegrityError("Result artifact checksum mismatch.")
        if len(ciphertext) < _NONCE_SIZE + 16:
            raise StorageIntegrityError("Result artifact ciphertext is truncated.")

        bound_aad = bytes(aad) + b"|" + object_key.encode("ascii")
        try:
            return AESGCM(self._key).decrypt(
                ciphertext[:_NONCE_SIZE], ciphertext[_NONCE_SIZE:], bound_aad
            )
        except InvalidTag:
            raise StorageIntegrityError("Result artifact authentication failed.") from None

    async def delete(self, object_key: str) -> None:
        blob_path, meta_path = self._paths(object_key)
        for path in (blob_path, meta_path):
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass

    async def purge_expired(self, now: datetime | None = None) -> int:
        cutoff = now if now is not None else datetime.now(timezone.utc)
        removed = 0
        for meta_path in list(self._results_dir.glob("*.meta.json")):
            stem = meta_path.name.removesuffix(".meta.json")
            object_key = f"results/{stem}.enc"
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
                expires_at = datetime.fromisoformat(meta["expires_at"])
            except (ValueError, KeyError, OSError):
                # Corrupt metadata entries are removed safely.
                await self.delete(object_key)
                removed += 1
                continue
            if expires_at <= cutoff:
                await self.delete(object_key)
                removed += 1
        return removed
