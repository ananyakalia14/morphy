"""Unit tests for Phase 5 private encrypted result storage."""

import asyncio
from datetime import datetime, timedelta, timezone
import os

import pytest

from app.engine.results import (
    LocalEncryptedStore,
    StorageConfigError,
    StorageIntegrityError,
    StorageLimitError,
    StorageNotFoundError,
    StorageStore,
)


def test_encrypted_round_trip_no_plaintext_on_disk(tmp_path):
    key = os.urandom(32)
    aad = b"org-1:job-1"
    payload = b'{"columns":["name"],"rows":[["confidential-alice"]]}'

    async def scenario():
        store = LocalEncryptedStore(tmp_path, key)
        assert isinstance(store, StorageStore)
        art = await store.put_encrypted(
            payload,
            content_type="application/json",
            ttl_seconds=3600,
            max_bytes=1024,
            aad=aad,
        )
        assert art.object_key.startswith("results/") and art.object_key.endswith(".enc")
        assert art.plaintext_bytes == len(payload)
        assert art.ciphertext_bytes > len(payload)

        # Ciphertext on disk must not contain plaintext.
        raw_blob = (tmp_path / art.object_key).read_bytes()
        assert b"confidential-alice" not in raw_blob

        recovered = await store.get_decrypted(
            art.object_key, expected_sha256=art.sha256, aad=aad
        )
        assert recovered == payload

        # Idempotent delete.
        await store.delete(art.object_key)
        await store.delete(art.object_key)
        with pytest.raises(StorageNotFoundError):
            await store.get_decrypted(art.object_key, expected_sha256=art.sha256, aad=aad)

    asyncio.run(scenario())


def test_wrong_aad_wrong_key_and_tampered_ciphertext_fail(tmp_path):
    key1, key2 = os.urandom(32), os.urandom(32)
    aad1, aad2 = b"org-1:job-1", b"org-2:job-1"

    async def scenario():
        store1 = LocalEncryptedStore(tmp_path, key1)
        store2 = LocalEncryptedStore(tmp_path, key2)
        art = await store1.put_encrypted(
            b"secret,123\n",
            content_type="text/csv",
            ttl_seconds=300,
            max_bytes=1024,
            aad=aad1,
        )

        # Wrong AAD (cross-tenant/job replay) rejected.
        with pytest.raises(StorageIntegrityError):
            await store1.get_decrypted(art.object_key, expected_sha256=art.sha256, aad=aad2)

        # Wrong encryption key rejected.
        with pytest.raises(StorageIntegrityError):
            await store2.get_decrypted(art.object_key, expected_sha256=art.sha256, aad=aad1)

        # Wrong expected checksum rejected.
        with pytest.raises(StorageIntegrityError):
            await store1.get_decrypted(art.object_key, expected_sha256="0" * 64, aad=aad1)

        # Tampered ciphertext rejected.
        blob_path = tmp_path / art.object_key
        data = bytearray(blob_path.read_bytes())
        data[-1] ^= 0xFF
        blob_path.write_bytes(bytes(data))
        with pytest.raises(StorageIntegrityError):
            await store1.get_decrypted(art.object_key, expected_sha256=art.sha256, aad=aad1)

    asyncio.run(scenario())


def test_limits_validation_and_traversal_rejection(tmp_path):
    with pytest.raises(StorageConfigError):
        LocalEncryptedStore("relative/path", os.urandom(32))
    with pytest.raises(StorageConfigError):
        LocalEncryptedStore(tmp_path, b"short-key")

    async def scenario():
        store = LocalEncryptedStore(tmp_path, os.urandom(32))
        with pytest.raises(StorageLimitError):
            await store.put_encrypted(
                b"0123456789",
                content_type="text/csv",
                ttl_seconds=60,
                max_bytes=5,
                aad=b"org:job",
            )
        with pytest.raises(StorageConfigError):
            await store.put_encrypted(
                b"ok",
                content_type="text/html",
                ttl_seconds=60,
                max_bytes=100,
                aad=b"org:job",
            )
        with pytest.raises(StorageConfigError):
            await store.put_encrypted(
                b"ok",
                content_type="text/csv",
                ttl_seconds=0,
                max_bytes=100,
                aad=b"org:job",
            )
        for bad_key in ("../secret.enc", "results/../../evil.enc", "results/not-a-uuid.enc"):
            with pytest.raises(StorageConfigError):
                await store.get_decrypted(bad_key, expected_sha256="0" * 64, aad=b"a")

    asyncio.run(scenario())


def test_purge_expired_removes_only_expired_artifacts(tmp_path):
    async def scenario():
        store = LocalEncryptedStore(tmp_path, os.urandom(32))
        a1 = await store.put_encrypted(
            b"expired", content_type="text/csv", ttl_seconds=60, max_bytes=1024, aad=b"org:1"
        )
        a2 = await store.put_encrypted(
            b"fresh", content_type="text/csv", ttl_seconds=3600, max_bytes=1024, aad=b"org:2"
        )
        future = datetime.now(timezone.utc) + timedelta(seconds=120)
        removed = await store.purge_expired(now=future)
        assert removed == 1
        assert not (tmp_path / a1.object_key).exists()
        assert (tmp_path / a2.object_key).exists()
        assert await store.get_decrypted(a2.object_key, expected_sha256=a2.sha256, aad=b"org:2") == b"fresh"

    asyncio.run(scenario())
