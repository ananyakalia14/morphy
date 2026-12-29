"""Regression tests for PR #45-aligned private encrypted result storage."""

import asyncio
from datetime import datetime, timedelta, timezone
import hashlib
import os
from unittest.mock import patch
from uuid import uuid4

import pytest

from app.engine.results import (
    CIPHERTEXT_OVERHEAD,
    HARD_MAX_PLAINTEXT_BYTES,
    HARD_MAX_TTL_SECONDS,
    MAX_METADATA_BYTES,
    LocalEncryptedStore,
    StorageConfigError,
    StorageConflictError,
    StorageError,
    StorageIntegrityError,
    StorageLimitError,
    StorageNotFoundError,
    StorageStore,
    allocate_object_key,
    build_result_aad,
)


def test_canonical_object_key_and_aad_format():
    org_id, job_id = uuid4(), uuid4()
    key = allocate_object_key()
    assert key.startswith("results/") and key.endswith(".enc")
    assert key == key.lower()
    aad = build_result_aad(org_id, job_id, key, 2)
    assert aad == (
        f'["morphy-result-v1","{str(org_id).lower()}","{str(job_id).lower()}","{key}",2]'
    ).encode("utf-8")

    with pytest.raises(StorageConfigError):
        build_result_aad(org_id, job_id, key, 0)
    with pytest.raises(StorageConfigError):
        build_result_aad(org_id, job_id, key, True)
    with pytest.raises(StorageConfigError):
        build_result_aad(org_id, job_id, "results/not-a-uuid.enc", 1)


def test_encrypted_round_trip_independent_digests_and_key_rotation(tmp_path):
    key_v1, key_v2 = os.urandom(32), os.urandom(32)
    org_id, job_id = uuid4(), uuid4()
    object_key = allocate_object_key()
    aad = build_result_aad(org_id, job_id, object_key, 1)
    payload = b'{"columns":["name"],"rows":[["confidential-alice"]]}'

    async def scenario():
        store_v1 = LocalEncryptedStore(tmp_path, key_v1, key_version="v1")
        assert isinstance(store_v1, StorageStore)
        art = await store_v1.put_encrypted(
            payload,
            object_key=object_key,
            content_type="application/json",
            ttl_seconds=3600,
            max_bytes=HARD_MAX_PLAINTEXT_BYTES,
            aad=aad,
        )
        assert art.object_key == object_key
        assert art.key_version == "v1"
        assert art.plaintext_bytes == len(payload)
        assert art.ciphertext_bytes == len(payload) + CIPHERTEXT_OVERHEAD
        assert art.plaintext_sha256 == hashlib.sha256(payload).hexdigest()
        raw_blob = (tmp_path / object_key).read_bytes()
        assert b"confidential-alice" not in raw_blob
        assert art.ciphertext_sha256 == hashlib.sha256(raw_blob).hexdigest()

        # Key rotation: store configured with v2 active can still decrypt v1 artifacts.
        store_v2 = LocalEncryptedStore(
            tmp_path, key_version="v2", keys={"v1": key_v1, "v2": key_v2}
        )
        recovered = await store_v2.get_decrypted(
            object_key,
            expected_plaintext_sha256=art.plaintext_sha256,
            expected_ciphertext_sha256=art.ciphertext_sha256,
            key_version="v1",
            aad=aad,
        )
        assert recovered == payload

        # Overwrite with same object key is strictly forbidden.
        with pytest.raises(StorageConflictError):
            await store_v1.put_encrypted(
                b"overwrite",
                object_key=object_key,
                content_type="application/json",
                ttl_seconds=60,
                max_bytes=1024,
                aad=aad,
            )

        # Idempotent delete on missing file.
        await store_v2.delete(object_key)
        await store_v2.delete(object_key)
        with pytest.raises(StorageNotFoundError):
            await store_v2.get_decrypted(
                object_key,
                expected_plaintext_sha256=art.plaintext_sha256,
                expected_ciphertext_sha256=art.ciphertext_sha256,
                key_version="v1",
                aad=aad,
            )

    asyncio.run(scenario())


def test_wrong_aad_epoch_key_and_tampered_digests_fail(tmp_path):
    key1, key2 = os.urandom(32), os.urandom(32)
    org_id, job_id = uuid4(), uuid4()
    obj = allocate_object_key()
    aad_e1 = build_result_aad(org_id, job_id, obj, 1)
    aad_e2 = build_result_aad(org_id, job_id, obj, 2)

    async def scenario():
        store1 = LocalEncryptedStore(tmp_path, key1, key_version="v1")
        store2 = LocalEncryptedStore(tmp_path, key2, key_version="v1")
        art = await store1.put_encrypted(
            b"secret,123\n",
            object_key=obj,
            content_type="text/csv",
            ttl_seconds=300,
            max_bytes=1024,
            aad=aad_e1,
        )

        # Wrong lease epoch in AAD rejected.
        with pytest.raises(StorageIntegrityError):
            await store1.get_decrypted(
                obj,
                expected_plaintext_sha256=art.plaintext_sha256,
                expected_ciphertext_sha256=art.ciphertext_sha256,
                key_version="v1",
                aad=aad_e2,
            )

        # Wrong key rejected.
        with pytest.raises(StorageIntegrityError):
            await store2.get_decrypted(
                obj,
                expected_plaintext_sha256=art.plaintext_sha256,
                expected_ciphertext_sha256=art.ciphertext_sha256,
                key_version="v1",
                aad=aad_e1,
            )

        # Wrong plaintext SHA-256 rejected.
        with pytest.raises(StorageIntegrityError):
            await store1.get_decrypted(
                obj,
                expected_plaintext_sha256="0" * 64,
                expected_ciphertext_sha256=art.ciphertext_sha256,
                key_version="v1",
                aad=aad_e1,
            )

        # Wrong ciphertext SHA-256 rejected.
        with pytest.raises(StorageIntegrityError):
            await store1.get_decrypted(
                obj,
                expected_plaintext_sha256=art.plaintext_sha256,
                expected_ciphertext_sha256="f" * 64,
                key_version="v1",
                aad=aad_e1,
            )

        # Oversized metadata file rejected by bounded read.
        meta_path = (tmp_path / obj).with_suffix(".meta.json")
        meta_path.write_bytes(b"x" * (MAX_METADATA_BYTES + 10))
        with pytest.raises(StorageLimitError):
            await store1.get_decrypted(
                obj,
                expected_plaintext_sha256=art.plaintext_sha256,
                expected_ciphertext_sha256=art.ciphertext_sha256,
                key_version="v1",
                aad=aad_e1,
            )

    asyncio.run(scenario())


def test_limits_and_delete_error_propagation(tmp_path):
    async def scenario():
        store = LocalEncryptedStore(tmp_path, os.urandom(32))
        key = allocate_object_key()
        aad = build_result_aad(uuid4(), uuid4(), key, 1)

        # Reject > 10 MiB max_bytes and > 24h TTL.
        with pytest.raises(StorageConfigError):
            await store.put_encrypted(
                b"x",
                object_key=key,
                content_type="application/json",
                ttl_seconds=60,
                max_bytes=HARD_MAX_PLAINTEXT_BYTES + 1,
                aad=aad,
            )
        with pytest.raises(StorageConfigError):
            await store.put_encrypted(
                b"x",
                object_key=key,
                content_type="application/json",
                ttl_seconds=HARD_MAX_TTL_SECONDS + 1,
                max_bytes=100,
                aad=aad,
            )

        # Non-FileNotFoundError on unlink must propagate as StorageError.
        with patch("pathlib.Path.unlink", side_effect=PermissionError("denied")):
            with pytest.raises(StorageError):
                await store.delete(key)

    asyncio.run(scenario())


def test_orphan_recovery_skips_active_and_committed_objects(tmp_path):
    async def scenario():
        store = LocalEncryptedStore(tmp_path, os.urandom(32))
        k_active = allocate_object_key()
        k_committed = allocate_object_key()
        k_orphan = allocate_object_key()
        for k in (k_active, k_committed, k_orphan):
            await store.put_encrypted(
                b"payload",
                object_key=k,
                content_type="application/json",
                ttl_seconds=3600,
                max_bytes=1024,
                aad=build_result_aad(uuid4(), uuid4(), k, 1),
            )
        future = datetime.now(timezone.utc) + timedelta(seconds=600)
        report = await store.purge_expired_or_orphans(
            committed_keys=frozenset({k_committed}),
            active_keys=frozenset({k_active}),
            min_orphan_age_seconds=300,
            now=future,
        )
        assert report.deleted_keys == [k_orphan]
        assert report.skipped_active == [k_active]
        assert report.errors == {}
        assert await store.exists(k_active)
        assert await store.exists(k_committed)
        assert not await store.exists(k_orphan)

    asyncio.run(scenario())


def test_reparse_point_detection_blocks_read(tmp_path):
    async def scenario():
        store = LocalEncryptedStore(tmp_path, os.urandom(32))
        key = allocate_object_key()
        with patch("app.engine.results.store._is_symlink_or_reparse", return_value=True):
            with pytest.raises(StorageIntegrityError):
                await store.get_decrypted(
                    key,
                    expected_plaintext_sha256="a" * 64,
                    expected_ciphertext_sha256="b" * 64,
                    key_version="aesgcm-v1",
                    aad=build_result_aad(uuid4(), uuid4(), key, 1),
                )

    asyncio.run(scenario())
