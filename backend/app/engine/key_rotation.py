"""Atomic, idempotent encryption-key rotation helpers for MORPHY secrets.

Supports re-encrypting AES-256-GCM envelopes (database credentials, workspace
BYOK keys, and encrypted result artifacts) from ``old_key`` to ``new_key``
with strict Associated Authenticated Data (AAD) verification and zero plaintext
or key material in logs, exceptions, or return summaries.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import os
from typing import Callable

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from .job_auth import key_for


class KeyRotationError(ValueError):
    """Redacted error raised when key rotation validation or decryption fails."""


@dataclass(frozen=True, slots=True)
class RotationResult:
    ciphertext: bytes
    old_key_version: str
    new_key_version: str
    rotated: bool
    aad_sha256: str


def _validate_key(raw: bytes, label: str) -> None:
    if not isinstance(raw, (bytes, bytearray)) or len(raw) != 32:
        raise KeyRotationError(f"{label} must be exactly 32 bytes.")


def rotate_aesgcm_envelope(
    ciphertext: bytes,
    *,
    old_master_key: bytes,
    new_master_key: bytes,
    purpose_domain: bytes,
    aad: bytes,
    current_key_version: str,
    target_key_version: str,
) -> RotationResult:
    """Re-seal ``nonce || ct || tag`` under a new domain-derived AES-256-GCM key.

    Idempotent: if ``current_key_version == target_key_version`` and the bytes
    already decrypt under ``new_master_key``, returns ``rotated=False`` with
    the original ciphertext untouched.
    """
    _validate_key(old_master_key, "old_master_key")
    _validate_key(new_master_key, "new_master_key")
    if not isinstance(ciphertext, bytes) or len(ciphertext) < 28:
        raise KeyRotationError("Ciphertext envelope is malformed.")
    if not purpose_domain or not isinstance(purpose_domain, bytes):
        raise KeyRotationError("purpose_domain must be non-empty bytes.")
    if not isinstance(aad, bytes):
        raise KeyRotationError("aad must be bytes.")
    if not current_key_version or not target_key_version:
        raise KeyRotationError("Key versions must be non-empty strings.")

    aad_digest = hashlib.sha256(aad).hexdigest()
    new_subkey = key_for(new_master_key, purpose_domain)
    if current_key_version == target_key_version:
        try:
            AESGCM(new_subkey).decrypt(ciphertext[:12], ciphertext[12:], aad)
            return RotationResult(
                ciphertext=ciphertext,
                old_key_version=current_key_version,
                new_key_version=target_key_version,
                rotated=False,
                aad_sha256=aad_digest,
            )
        except InvalidTag:
            raise KeyRotationError("Ciphertext failed verification under target key.") from None

    old_subkey = key_for(old_master_key, purpose_domain)
    try:
        plaintext = AESGCM(old_subkey).decrypt(ciphertext[:12], ciphertext[12:], aad)
    except InvalidTag:
        raise KeyRotationError("Ciphertext failed decryption under old key or AAD mismatch.") from None

    nonce = os.urandom(12)
    new_ct = nonce + AESGCM(new_subkey).encrypt(nonce, plaintext, aad)
    # Self-verify immediately before returning rotated bytes.
    try:
        verified = AESGCM(new_subkey).decrypt(nonce, new_ct[12:], aad)
        if verified != plaintext:
            raise KeyRotationError("Post-rotation verification mismatch.")
    except InvalidTag:
        raise KeyRotationError("Post-rotation verification failed.") from None
    return RotationResult(
        ciphertext=new_ct,
        old_key_version=current_key_version,
        new_key_version=target_key_version,
        rotated=True,
        aad_sha256=aad_digest,
    )


def rotate_batch(
    records: list[dict[str, object]],
    *,
    old_master_key: bytes,
    new_master_key: bytes,
    purpose_domain: bytes,
    target_key_version: str,
    aad_builder: Callable[[dict[str, object]], bytes],
) -> tuple[list[RotationResult], dict[str, int]]:
    """Rotate a batch atomically in memory (raises on any single failure)."""
    results: list[RotationResult] = []
    rotated_count = 0
    skipped_count = 0
    for rec in records:
        res = rotate_aesgcm_envelope(
            bytes(rec["ciphertext"]),  # type: ignore[arg-type]
            old_master_key=old_master_key,
            new_master_key=new_master_key,
            purpose_domain=purpose_domain,
            aad=aad_builder(rec),
            current_key_version=str(rec["key_version"]),
            target_key_version=target_key_version,
        )
        results.append(res)
        if res.rotated:
            rotated_count += 1
        else:
            skipped_count += 1
    return results, {
        "total": len(results),
        "rotated": rotated_count,
        "skipped_already_current": skipped_count,
    }
