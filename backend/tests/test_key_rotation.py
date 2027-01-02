"""Tests for atomic, idempotent AES-256-GCM encryption-key rotation."""

import os

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
import pytest

from app.engine.job_auth import key_for
from app.engine.key_rotation import KeyRotationError, rotate_aesgcm_envelope, rotate_batch


def _seal(master: bytes, domain: bytes, plaintext: bytes, aad: bytes) -> bytes:
    nonce = os.urandom(12)
    return nonce + AESGCM(key_for(master, domain)).encrypt(nonce, plaintext, aad)


def _open(master: bytes, domain: bytes, ct: bytes, aad: bytes) -> bytes:
    return AESGCM(key_for(master, domain)).decrypt(ct[:12], ct[12:], aad)


def test_rotate_envelope_roundtrip_and_idempotency() -> None:
    old_key = os.urandom(32)
    new_key = os.urandom(32)
    domain = b"workspace-provider-secret"
    aad = b"org-1:groq:openai/gpt-oss-20b"
    secret = b"synthetic-api-key-value"
    ct = _seal(old_key, domain, secret, aad)

    rotated = rotate_aesgcm_envelope(
        ct,
        old_master_key=old_key,
        new_master_key=new_key,
        purpose_domain=domain,
        aad=aad,
        current_key_version="v1",
        target_key_version="v2",
    )
    assert rotated.rotated is True
    assert rotated.old_key_version == "v1"
    assert rotated.new_key_version == "v2"
    assert _open(new_key, domain, rotated.ciphertext, aad) == secret
    with pytest.raises(Exception):
        _open(old_key, domain, rotated.ciphertext, aad)

    # Idempotent re-run when already on target version
    noop = rotate_aesgcm_envelope(
        rotated.ciphertext,
        old_master_key=old_key,
        new_master_key=new_key,
        purpose_domain=domain,
        aad=aad,
        current_key_version="v2",
        target_key_version="v2",
    )
    assert noop.rotated is False
    assert noop.ciphertext == rotated.ciphertext


def test_rotate_rejects_bad_aad_or_key_without_leaking_plaintext() -> None:
    old_key = os.urandom(32)
    new_key = os.urandom(32)
    domain = b"workspace-provider-secret"
    secret = b"top-secret-synthetic-token"
    ct = _seal(old_key, domain, secret, b"aad-a")

    with pytest.raises(KeyRotationError) as exc:
        rotate_aesgcm_envelope(
            ct,
            old_master_key=old_key,
            new_master_key=new_key,
            purpose_domain=domain,
            aad=b"aad-b",
            current_key_version="v1",
            target_key_version="v2",
        )
    assert "top-secret-synthetic-token" not in str(exc.value)

    with pytest.raises(KeyRotationError):
        rotate_aesgcm_envelope(
            ct,
            old_master_key=b"short",
            new_master_key=new_key,
            purpose_domain=domain,
            aad=b"aad-a",
            current_key_version="v1",
            target_key_version="v2",
        )


def test_rotate_batch_mixed_versions() -> None:
    old_key = os.urandom(32)
    new_key = os.urandom(32)
    domain = b"cred-v1"
    records = [
        {"id": "1", "key_version": "v1", "ciphertext": _seal(old_key, domain, b"pw1", b"1")},
        {"id": "2", "key_version": "v2", "ciphertext": _seal(new_key, domain, b"pw2", b"2")},
    ]
    results, stats = rotate_batch(
        records,
        old_master_key=old_key,
        new_master_key=new_key,
        purpose_domain=domain,
        target_key_version="v2",
        aad_builder=lambda r: str(r["id"]).encode("utf-8"),
    )
    assert stats == {"total": 2, "rotated": 1, "skipped_already_current": 1}
    assert _open(new_key, domain, results[0].ciphertext, b"1") == b"pw1"
    assert _open(new_key, domain, results[1].ciphertext, b"2") == b"pw2"
