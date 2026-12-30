"""Live PostgreSQL 17 integration and race tests for JobWorker (P4-02).

Requires MORPHY_INTEGRATION_DSN pointing to a disposable PostgreSQL database
with migrations 001-008 + 010 + 012 + 013 applied (skipped automatically when unset).
Uses a local AES-256-GCM test store (or PR #43 LocalEncryptedStore if available).
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import asyncpg
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
import pytest

from app.engine.jobs import (
    AuthorizedExecution,
    JobRecord,
    JobWorker,
    ReauthorizationError,
    allocate_object_key,
    build_result_aad,
)


def _dsn() -> str | None:
    return os.getenv("MORPHY_INTEGRATION_DSN")


@dataclass(frozen=True)
class _FakeResult:
    columns: list[str]
    column_types: list[str]
    rows: list[list[Any]]
    row_count: int
    truncated: bool
    elapsed_ms: float


class _FakeArtifact:
    def __init__(self, key, p_sha, c_sha, p_len, c_len, mime, kv, expires_at):
        self.object_key = key
        self.plaintext_sha256 = p_sha
        self.ciphertext_sha256 = c_sha
        self.plaintext_bytes = p_len
        self.ciphertext_bytes = c_len
        self.content_type = mime
        self.key_version = kv
        self.expires_at = expires_at


class _TestEncryptedStore:
    """Minimal contract-compatible encrypted store for isolated worker tests."""

    def __init__(self, root: Path, key: bytes):
        self.root = root
        self.root.mkdir(parents=True, exist_ok=True)
        (self.root / "results").mkdir(exist_ok=True)
        self.key = key
        self.fail_next_put = False
        self.fail_delete_for: set[str] = set()
        self.deleted: list[str] = []

    async def put_encrypted(self, data, *, object_key, content_type, ttl_seconds, max_bytes, aad):
        if self.fail_next_put:
            self.fail_next_put = False
            err = RuntimeError("disk full")
            err.code = "STORAGE_ERROR"  # type: ignore[attr-defined]
            raise err
        nonce = os.urandom(12)
        cipher = nonce + AESGCM(self.key).encrypt(nonce, data, aad)
        target = self.root / object_key
        target.write_bytes(cipher)
        return _FakeArtifact(
            object_key,
            hashlib.sha256(data).hexdigest(),
            hashlib.sha256(cipher).hexdigest(),
            len(data),
            len(cipher),
            content_type,
            "v1",
            datetime.now(timezone.utc) + timedelta(seconds=ttl_seconds),
        )

    async def delete(self, object_key):
        if object_key in self.fail_delete_for:
            raise OSError("permission denied")
        self.deleted.append(object_key)
        (self.root / object_key).unlink(missing_ok=True)

    async def exists(self, object_key):
        return (self.root / object_key).is_file()

    async def purge_expired_or_orphans(self, *, committed_keys, active_keys, min_orphan_age_seconds=300, now=None):
        removed = []
        for f in (self.root / "results").glob("*.enc"):
            key = f"results/{f.name}"
            if key in committed_keys or key in active_keys:
                continue
            f.unlink()
            removed.append(key)
        return {"deleted_keys": removed}


class _FakeAdapter:
    def __init__(self, *, error=None, block_until_cancel=False, result=None):
        self.error = error
        self.block_until_cancel = block_until_cancel
        self.result = result or _FakeResult(["x"], ["int4"], [[42]], 1, False, 1.5)
        self.closed = False
        self.started = asyncio.Event()
        self.cancelled = False

    async def connect(self, lease):
        pass

    async def validate_plan(self, plan):
        pass

    async def execute_readonly(self, plan, limits, cancel=None):
        self.started.set()
        if self.block_until_cancel:
            while cancel and not cancel.is_cancelled():
                await asyncio.sleep(0.02)
            self.cancelled = True
            err = RuntimeError("cancelled")
            err.code = "QUERY_CANCELLED"  # type: ignore[attr-defined]
            raise err
        if self.error is not None:
            raise self.error
        return self.result

    async def close(self):
        self.closed = True


class _StaticReauthorizer:
    def __init__(self, factory, *, policy_hash, schema_hash, plan_hash, raise_error=None):
        self._factory = factory
        self.policy_hash = policy_hash
        self.schema_hash = schema_hash
        self.plan_hash = plan_hash
        self.raise_error = raise_error

    async def authorize(self, job: JobRecord) -> AuthorizedExecution:
        if self.raise_error is not None:
            raise self.raise_error
        return AuthorizedExecution(
            adapter=self._factory(),
            lease=object(),
            plan=object(),
            limits=object(),
            policy_version=self.policy_hash,
            schema_version=self.schema_hash,
            plan_hash=self.plan_hash,
        )


async def _setup_org_and_source(conn: asyncpg.Connection) -> tuple[UUID, UUID, UUID]:
    user_id = uuid4()
    await conn.execute("INSERT INTO auth.users(id) VALUES($1)", user_id)
    handle = "wk_" + user_id.hex[:12]
    await conn.execute(
        "INSERT INTO public.profiles(id, username, display_name) VALUES($1, $2, 'Worker Test')",
        user_id,
        handle,
    )
    await conn.execute("SELECT set_config('request.jwt.claim.sub', $1, false)", str(user_id))
    org_id = await conn.fetchval("SELECT public.create_workspace($1)", "Worker Test " + user_id.hex[:6])
    db_id = await conn.fetchval("SELECT public.register_database($1, $2, 'postgres')", org_id, "Src " + user_id.hex[:6])
    return user_id, org_id, db_id


async def _enqueue(conn: asyncpg.Connection, org_id: UUID, db_id: UUID, actor_id: UUID, *, idem=None, req=None, policy=None, schema=None, plan=None, byte_limit=10485760):
    idem_h = idem or hashlib.sha256(uuid4().bytes).hexdigest()
    req_h = req or ("b" * 64)
    p_h = policy or ("c" * 64)
    s_h = schema or ("d" * 64)
    pl_h = plan or ("e" * 64)
    payload = b"\x01" * 40
    row = await conn.fetchrow(
        "SELECT * FROM morphy_private.enqueue_query_job($1,$2,$3,$4,$5,$6,'v1',$7,$8,$9,$10)",
        org_id, db_id, actor_id, idem_h, req_h, payload, pl_h, p_h, s_h, byte_limit,
    )
    return row["id"], p_h, s_h, pl_h


async def _cleanup_org(conn: asyncpg.Connection, org_id: UUID, user_id: UUID) -> None:
    jids = [
        r["id"]
        for r in await conn.fetch(
            "SELECT id FROM morphy_private.query_jobs WHERE org_id = $1", org_id
        )
    ]
    await conn.execute("DELETE FROM public.organizations WHERE id = $1", org_id)
    if jids:
        await conn.execute(
            "DELETE FROM morphy_private.result_artifact_reservations WHERE job_id = ANY($1::uuid[])",
            jids,
        )
        await conn.execute(
            "DELETE FROM morphy_private.result_cleanup_queue WHERE job_id = ANY($1::uuid[])",
            jids,
        )
    await conn.execute("DELETE FROM auth.users WHERE id = $1", user_id)


def test_worker_full_integration_suite(tmp_path):
    dsn = _dsn()
    if not dsn:
        pytest.skip("Set MORPHY_INTEGRATION_DSN to run live PostgreSQL worker tests.")

    async def scenario():
        store = _TestEncryptedStore(tmp_path, os.urandom(32))
        admin = await asyncpg.connect(dsn)
        user_id, org_id, db_id = await _setup_org_and_source(admin)
        try:
            # Drain any leftover queued rows only inside our freshly created test scope.
            # 1) Fail-closed when no reauthorizer is attached.
            jid1, p_h, s_h, pl_h = await _enqueue(admin, org_id, db_id, user_id)
            w_failclosed = JobWorker(dsn, store, reauthorizer=None, heartbeat_interval_s=0.1)
            out1 = await w_failclosed.process_one()
            assert out1.job_id == jid1 and out1.status == "failed" and out1.error_code == "POLICY_DENIED"

            # 2) Duplicate submission idempotency & conflict.
            idem = "a" * 64
            dup_a, _, _, _ = await _enqueue(admin, org_id, db_id, user_id, idem=idem, req="1" * 64)
            dup_b, _, _, _ = await _enqueue(admin, org_id, db_id, user_id, idem=idem, req="1" * 64)
            assert dup_a == dup_b
            with pytest.raises(asyncpg.UniqueViolationError):
                await _enqueue(admin, org_id, db_id, user_id, idem=idem, req="2" * 64)

            # 3) Concurrent workers racing on ONE job -> exactly one succeeds.
            reauth_ok = _StaticReauthorizer(_FakeAdapter, policy_hash=p_h, schema_hash=s_h, plan_hash=pl_h)
            w1 = JobWorker(dsn, store, reauthorizer=reauth_ok, heartbeat_interval_s=0.1)
            w2 = JobWorker(dsn, store, reauthorizer=reauth_ok, heartbeat_interval_s=0.1)
            outcomes = await asyncio.gather(w1.process_one(), w2.process_one())
            succeeded = [o for o in outcomes if o.status == "succeeded"]
            idles = [o for o in outcomes if o.status == "idle"]
            assert len(succeeded) == 1 and len(idles) == 1
            assert succeeded[0].job_id == dup_a
            assert await store.exists(succeeded[0].object_key)

            # Verify stored ciphertext decrypts with exact canonical AAD.
            manifest = await admin.fetchrow(
                "SELECT * FROM morphy_private.result_manifests WHERE job_id = $1", dup_a
            )
            aad = build_result_aad(org_id, dup_a, manifest["object_key"], manifest["lease_epoch"])
            blob = (tmp_path / manifest["object_key"]).read_bytes()
            plain = AESGCM(store.key).decrypt(blob[:12], blob[12:], aad)
            assert hashlib.sha256(plain).hexdigest() == manifest["plaintext_sha256"]
            assert json.loads(plain)["rows"] == [[42]]

            # 4) Permission revocation between enqueue & claim.
            jid_rev, p_h, s_h, pl_h = await _enqueue(admin, org_id, db_id, user_id)
            w_rev = JobWorker(
                dsn, store,
                reauthorizer=_StaticReauthorizer(
                    _FakeAdapter, policy_hash=p_h, schema_hash=s_h, plan_hash=pl_h,
                    raise_error=ReauthorizationError("POLICY_DENIED"),
                ),
                heartbeat_interval_s=0.1,
            )
            out_rev = await w_rev.process_one()
            assert out_rev.job_id == jid_rev and out_rev.status == "failed" and out_rev.error_code == "POLICY_DENIED"

            # 5) Stale policy digest -> terminal PLAN_STALE.
            jid_stale, p_h, s_h, pl_h = await _enqueue(admin, org_id, db_id, user_id)
            w_stale = JobWorker(
                dsn, store,
                reauthorizer=_StaticReauthorizer(
                    _FakeAdapter, policy_hash="f" * 64, schema_hash=s_h, plan_hash=pl_h
                ),
                heartbeat_interval_s=0.1,
            )
            out_stale = await w_stale.process_one()
            assert out_stale.job_id == jid_stale and out_stale.status == "failed" and out_stale.error_code == "PLAN_STALE"

            # 6) Transient ADAPTER_UNAVAILABLE -> requeued with backoff, then succeeds.
            jid_retry, p_h, s_h, pl_h = await _enqueue(admin, org_id, db_id, user_id)
            transient = RuntimeError("down")
            transient.code = "SOURCE_UNAVAILABLE"  # type: ignore[attr-defined]
            w_retry = JobWorker(
                dsn, store,
                reauthorizer=_StaticReauthorizer(
                    lambda: _FakeAdapter(error=transient), policy_hash=p_h, schema_hash=s_h, plan_hash=pl_h
                ),
                heartbeat_interval_s=0.1,
            )
            out_retry = await w_retry.process_one()
            assert out_retry.job_id == jid_retry and out_retry.status == "requeued"
            # Immediately claiming again respects backoff.
            assert (await w1.process_one()).status == "idle"
            await admin.execute(
                "UPDATE morphy_private.query_jobs SET available_at = clock_timestamp() - interval '1 second' WHERE id = $1",
                jid_retry,
            )
            out_retry_ok = await w1.process_one()
            assert out_retry_ok.job_id == jid_retry and out_retry_ok.status == "succeeded"

            # 7) Active cancellation race detected by separate heartbeat connection.
            jid_cancel, p_h, s_h, pl_h = await _enqueue(admin, org_id, db_id, user_id)
            blocking = _FakeAdapter(block_until_cancel=True)
            w_cancel = JobWorker(
                dsn, store,
                reauthorizer=_StaticReauthorizer(
                    lambda: blocking, policy_hash=p_h, schema_hash=s_h, plan_hash=pl_h
                ),
                heartbeat_interval_s=0.08,
            )
            task = asyncio.create_task(w_cancel.process_one())
            await asyncio.wait_for(blocking.started.wait(), timeout=2.0)
            assert await admin.fetchval("SELECT morphy_private.cancel_query_job($1,$2,$3)", jid_cancel, org_id, user_id)
            out_cancel = await asyncio.wait_for(task, timeout=3.0)
            assert out_cancel.job_id == jid_cancel and out_cancel.status == "cancelled"
            assert blocking.cancelled is True and blocking.closed is True
            assert await admin.fetchval(
                "SELECT count(*) FROM morphy_private.result_manifests WHERE job_id = $1", jid_cancel
            ) == 0

            # 8) Encrypted storage failure -> terminal STORAGE_ERROR.
            jid_store, p_h, s_h, pl_h = await _enqueue(admin, org_id, db_id, user_id)
            store.fail_next_put = True
            out_store = await w1.process_one()
            assert out_store.job_id == jid_store and out_store.status == "failed" and out_store.error_code == "STORAGE_ERROR"

            # 9) Lease expiration + reclaim + fencing.
            jid_exp, p_h, s_h, pl_h = await _enqueue(admin, org_id, db_id, user_id)
            stale_claim = await admin.fetchrow("SELECT * FROM morphy_private.claim_query_job($1)", w1.worker_id)
            assert stale_claim["id"] == jid_exp and stale_claim["lease_epoch"] == 1
            await admin.execute(
                "UPDATE morphy_private.query_jobs SET lease_expires_at = clock_timestamp() - interval '1 second' WHERE id = $1",
                jid_exp,
            )
            assert await w2.reclaim_expired() == 1
            out_exp = await w2.process_one()
            assert out_exp.job_id == jid_exp and out_exp.status == "succeeded"

            # 10) Uncertain publish commit reconciliation MUST retain committed artifact!
            jid_unc, p_h, s_h, pl_h = await _enqueue(admin, org_id, db_id, user_id)
            class _FlakyPublishConn:
                def __init__(self, inner):
                    self._inner = inner
                async def fetchval(self, query, *args):
                    if "publish_reserved_result" in query:
                        # Commit on real PG, then simulate lost TCP response!
                        await self._inner.fetchval(query, *args)
                        raise ConnectionResetError("connection lost after commit")
                    return await self._inner.fetchval(query, *args)
                def __getattr__(self, name):
                    return getattr(self._inner, name)

            async def _flaky_connector(d):
                return _FlakyPublishConn(await asyncpg.connect(d, timeout=8, command_timeout=10))

            w_unc = JobWorker(dsn, store, reauthorizer=reauth_ok, heartbeat_interval_s=0.1, connector=_flaky_connector)
            out_unc = await w_unc.process_one()
            assert out_unc.job_id == jid_unc and out_unc.status == "succeeded"
            assert out_unc.object_key is not None
            assert await store.exists(out_unc.object_key)
            assert out_unc.object_key not in store.deleted
            assert await admin.fetchval(
                "SELECT state FROM morphy_private.result_artifact_reservations WHERE object_key = $1",
                out_unc.object_key,
            ) == "PUBLISHED"

            # 11) Reservation guards & durable retention delegation (PR #50 + migration 013).
            # 11a) Unreserved publication is rejected.
            unreserved_key = allocate_object_key()
            fake_sha = "f" * 64
            assert await admin.fetchval(
                "SELECT morphy_private.publish_reserved_result("
                "$1,$2,1,$3,$4,$4,10,38,'application/json','v1',clock_timestamp()+interval '1 hour')",
                jid_unc, w1.worker_id, unreserved_key, fake_sha,
            ) is False

            # 11b) Active RESERVED artifact (even old) is NOT reclaimed by retention.
            jid_act, _, _, _ = await _enqueue(admin, org_id, db_id, user_id)
            act_claim = await admin.fetchrow("SELECT * FROM morphy_private.claim_query_job($1)", w1.worker_id)
            act_key = allocate_object_key()
            assert await admin.fetchval(
                "SELECT morphy_private.reserve_result_artifact($1,$2,$3,$4)",
                act_key, jid_act, w1.worker_id, act_claim["lease_epoch"],
            ) is True
            (tmp_path / act_key).write_bytes(b"active-upload")
            await admin.execute(
                "UPDATE morphy_private.result_artifact_reservations "
                "SET reserved_at = clock_timestamp() - interval '10 days' WHERE object_key = $1",
                act_key,
            )

            # 11c) Expired worker RESERVED artifact IS reclaimed & deleted by retention.
            jid_stale_res, _, _, _ = await _enqueue(admin, org_id, db_id, user_id)
            stale_res_claim = await admin.fetchrow("SELECT * FROM morphy_private.claim_query_job($1)", w2.worker_id)
            stale_res_key = allocate_object_key()
            assert await admin.fetchval(
                "SELECT morphy_private.reserve_result_artifact($1,$2,$3,$4)",
                stale_res_key, jid_stale_res, w2.worker_id, stale_res_claim["lease_epoch"],
            ) is True
            (tmp_path / stale_res_key).write_bytes(b"crashed-upload")
            await admin.execute(
                "UPDATE morphy_private.query_jobs "
                "SET lease_expires_at = clock_timestamp() - interval '1 second' WHERE id = $1",
                jid_stale_res,
            )

            # 11d) Backdate committed manifest; delete failure MUST preserve manifest + ticket for retry.
            await admin.execute(
                "UPDATE morphy_private.result_manifests "
                "SET created_at = clock_timestamp() - interval '2 hours', "
                "    expires_at = clock_timestamp() - interval '1 second' "
                "WHERE job_id = $1",
                dup_a,
            )
            store.fail_delete_for.add(manifest["object_key"])
            sweep_fail = await w1.run_retention_once()
            assert sweep_fail.queued >= 1 and sweep_fail.retry >= 1
            assert await store.exists(act_key)
            assert await admin.fetchval(
                "SELECT state FROM morphy_private.result_artifact_reservations WHERE object_key = $1",
                act_key,
            ) == "RESERVED"
            assert not await store.exists(stale_res_key)
            assert await admin.fetchval(
                "SELECT count(*) FROM morphy_private.result_artifact_reservations WHERE object_key = $1",
                stale_res_key,
            ) == 0
            assert await admin.fetchval(
                "SELECT count(*) FROM morphy_private.result_manifests WHERE job_id = $1", dup_a
            ) == 1
            assert await admin.fetchval(
                "SELECT count(*) FROM morphy_private.result_cleanup_queue WHERE object_key = $1",
                manifest["object_key"],
            ) == 1

            store.fail_delete_for.clear()
            await admin.execute(
                "UPDATE morphy_private.result_cleanup_queue "
                "SET next_attempt_at = clock_timestamp() WHERE object_key = $1",
                manifest["object_key"],
            )
            sweep = await w1.run_retention_once()
            assert sweep.deleted >= 1
            assert not await store.exists(manifest["object_key"])
            assert await store.exists(out_unc.object_key)
            assert await store.exists(act_key)
            assert await admin.fetchval(
                "SELECT count(*) FROM morphy_private.result_manifests WHERE job_id = $1", dup_a
            ) == 0
            assert await admin.fetchval(
                "SELECT count(*) FROM morphy_private.result_artifact_reservations WHERE object_key = $1",
                manifest["object_key"],
            ) == 0
            # Clean up synthetic active fixture file/row.
            await admin.execute(
                "DELETE FROM morphy_private.result_artifact_reservations WHERE object_key = $1",
                act_key,
            )
            (tmp_path / act_key).unlink(missing_ok=True)
            await admin.execute(
                "DELETE FROM morphy_private.result_cleanup_queue WHERE object_key = ANY($1::text[])",
                [manifest["object_key"], stale_res_key],
            )
        finally:
            await _cleanup_org(admin, org_id, user_id)
            await admin.close()

    asyncio.run(scenario())
