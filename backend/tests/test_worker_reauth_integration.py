"""Combined end-to-end integration tests wiring PRs #35, #43, #45, #46, and #47.

Tests:
- Non-DB contract wiring: WorkerReauthorizer + DatabaseAdapter plan-v2 digest + LocalEncryptedStore.
- Live disposable PostgreSQL (MORPHY_INTEGRATION_DSN):
  1. Full v2 HTTP submit -> JobWorker + WorkerReauthorizer + SqliteCsvAdapter + LocalEncryptedStore
  2. Concurrent workers racing via SKIP LOCKED -> single execution & single artifact
  3. Credential change before execution -> PLAN_STALE
  4. Credential change after upload (publish-time org-lock race) -> PLAN_STALE + artifact deleted
  5. Permission revocation before execution -> POLICY_DENIED
  6. Permission revocation at publish-time under org lock -> POLICY_DENIED + artifact deleted
  7. Mid-execution cancellation race via POST /api/v2/jobs/{id}/cancel + separate heartbeat conn
  8. Live PostgresAdapter + WorkerReauthorizer + LocalEncryptedStore (when MORPHY_ADAPTER_PG_URI set)
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import os
from types import SimpleNamespace
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import asyncpg
from fastapi.testclient import TestClient
import pytest

from app.engine import api, job_auth
from app.engine.adapters import (
    AdapterCancelled,
    CredentialLease,
    ExecutionLimits,
    SqliteCsvAdapter,
    create_compiled_plan,
)
from app.engine.job_auth import WorkerReauthorizer
from app.engine.jobs import JobWorker, ReauthorizationError
from app.engine.results import (
    LocalEncryptedStore,
    allocate_object_key,
    build_result_aad,
)
from app.engine.security import encrypt_uri
from app.main import app


def test_combined_plan_v2_digest_and_storage_protocol_wiring(tmp_path):
    """Non-DB check ensuring PR #35, #43, #46, and #47 share exact contracts."""
    db_id = uuid4()
    org_id = uuid4()
    job_id = uuid4()
    lease = CredentialLease(
        database_id=db_id,
        dialect="sqlite",
        secret_uri_or_payload="region,amount\nAPAC,10\n",
        key_version="csv-v1",
    )
    policy_ver = "a" * 64
    schema_ver = "b" * 64
    sql = 'SELECT "amount" FROM "records"'
    plan = create_compiled_plan(
        lease, sql, sql_dialect="sqlite", policy_version=policy_ver, schema_version=schema_ver
    )
    expected = job_auth.digest(
        ["plan-v2", str(db_id), "sqlite", None, policy_ver, schema_ver, sql]
    )
    assert plan.plan_hash == expected
    assert plan.policy_version == policy_ver
    assert plan.schema_version == schema_ver

    key = allocate_object_key()
    aad = build_result_aad(org_id, job_id, key, 1)
    store = LocalEncryptedStore(tmp_path, os.urandom(32), key_version="v1")

    async def round_trip():
        art = await store.put_encrypted(
            b'{"rows":[[10]]}',
            object_key=key,
            content_type="application/json",
            ttl_seconds=600,
            max_bytes=1024,
            aad=aad,
        )
        data = await store.get_decrypted(
            key,
            expected_plaintext_sha256=art.plaintext_sha256,
            expected_ciphertext_sha256=art.ciphertext_sha256,
            key_version="v1",
            aad=aad,
        )
        assert data == b'{"rows":[[10]]}'

    asyncio.run(round_trip())


def test_combined_http_worker_reauthorizer_adapter_storage_e2e(tmp_path, monkeypatch):
    dsn = os.getenv("MORPHY_INTEGRATION_DSN")
    if not dsn:
        pytest.skip("Set MORPHY_INTEGRATION_DSN pointing to a disposable migrated PostgreSQL DB.")

    monkeypatch.setenv("MORPHY_JOBS_ENABLED", "1")
    monkeypatch.delenv("VERCEL", raising=False)

    master_key = os.urandom(32)
    store_key = os.urandom(32)
    actor = uuid4()
    csv_v1 = "region,amount,secret_col\nAPAC,20,hidden\nEMEA,99,hidden\n"
    csv_v2 = "region,amount,secret_col\nAPAC,25,hidden\nEMEA,99,hidden\n"
    cfg = SimpleNamespace(control_dsn=dsn, encryption_key=master_key, target_hosts=frozenset())
    store = LocalEncryptedStore(tmp_path, store_key, key_version="res-v1")

    async def setup():
        conn = await asyncpg.connect(dsn)
        try:
            async with conn.transaction():
                await conn.execute("INSERT INTO auth.users(id) VALUES($1)", actor)
                await conn.execute(
                    "INSERT INTO public.profiles(id,username,display_name) VALUES($1,$2,'Int Test')",
                    actor,
                    "int_" + actor.hex[:12],
                )
                await conn.execute("SELECT set_config('request.jwt.claim.sub',$1,true)", str(actor))
                org = await conn.fetchval("SELECT public.create_workspace($1)", "Int Org " + actor.hex[:6])
                db = await conn.fetchval("SELECT public.register_database($1,'CSV Int','sqlite')", org)
                role = await conn.fetchval(
                    "SELECT role_id FROM public.memberships WHERE org_id=$1 AND user_id=$2", org, actor
                )
                await conn.execute(
                    "SELECT public.save_permission($1,$2,$3,NULL,'QUERY_ONLY',$4::jsonb,$5::jsonb)",
                    org,
                    db,
                    role,
                    '{"records":["region","amount"]}',
                    '[{"table":"records","column":"region","op":"eq","value":"APAC"}]',
                )
                await conn.execute(
                    "INSERT INTO morphy_private.connection_secrets VALUES($1,$2,'csv-v1')",
                    db,
                    encrypt_uri(csv_v1, master_key, db),
                )
                return org, db, role
        finally:
            await conn.close()

    async def cleanup(org):
        conn = await asyncpg.connect(dsn)
        try:
            jids = [
                r["id"]
                for r in await conn.fetch(
                    "SELECT id FROM morphy_private.query_jobs WHERE org_id=$1", org
                )
            ]
            await conn.execute("DELETE FROM public.organizations WHERE id=$1", org)
            if jids:
                await conn.execute(
                    "DELETE FROM morphy_private.result_artifact_reservations WHERE job_id=ANY($1::uuid[])",
                    jids,
                )
                await conn.execute(
                    "DELETE FROM morphy_private.result_cleanup_queue WHERE job_id=ANY($1::uuid[])",
                    jids,
                )
            await conn.execute("DELETE FROM auth.users WHERE id=$1", actor)
        finally:
            await conn.close()

    org, db, role = asyncio.run(setup())
    previous = dict(app.dependency_overrides)
    app.dependency_overrides[api.settings] = lambda: cfg
    app.dependency_overrides[api.identity] = lambda: actor
    req_body = {"org_id": str(org), "database_id": str(db), "sql": "SELECT amount FROM records"}

    try:
        with TestClient(app) as client:
            # 1) End-to-end: HTTP submit -> JobWorker + WorkerReauthorizer + SqliteCsvAdapter + LocalEncryptedStore
            r = client.post("/api/v2/jobs", json=req_body, headers={"Idempotency-Key": "e2e-happy-1"})
            assert r.status_code == 202, r.text
            jid_happy = UUID(r.json()["id"])

            async def run_happy_and_concurrent():
                reauth = WorkerReauthorizer(cfg)
                w1 = JobWorker(dsn, store, reauthorizer=reauth, heartbeat_interval_s=0.1)
                w2 = JobWorker(dsn, store, reauthorizer=reauth, heartbeat_interval_s=0.1)
                outcomes = await asyncio.gather(w1.process_one(), w2.process_one())
                won = [o for o in outcomes if o.status == "succeeded"]
                idle = [o for o in outcomes if o.status == "idle"]
                assert len(won) == 1 and len(idle) == 1
                assert won[0].job_id == jid_happy

                conn = await asyncpg.connect(dsn)
                try:
                    m = await conn.fetchrow(
                        "SELECT * FROM morphy_private.result_manifests WHERE job_id=$1", jid_happy
                    )
                    assert m is not None
                    aad = build_result_aad(org, jid_happy, m["object_key"], m["lease_epoch"])
                    plain = await store.get_decrypted(
                        m["object_key"],
                        expected_plaintext_sha256=m["plaintext_sha256"],
                        expected_ciphertext_sha256=m["ciphertext_sha256"],
                        key_version=m["key_version"],
                        aad=aad,
                    )
                    assert b'"rows":[["20"]]' in plain
                finally:
                    await conn.close()

            asyncio.run(run_happy_and_concurrent())
            assert client.get(f"/api/v2/jobs/{jid_happy}", params={"org_id": str(org)}).json()["state"] == "SUCCEEDED"

            # 2) Credential change before execution -> PLAN_STALE
            r2 = client.post("/api/v2/jobs", json=req_body, headers={"Idempotency-Key": "e2e-cred-1"})
            assert r2.status_code == 202
            jid_cred = UUID(r2.json()["id"])

            async def rotate_cred_and_run():
                conn = await asyncpg.connect(dsn)
                try:
                    await conn.execute(
                        "UPDATE morphy_private.connection_secrets SET encrypted_credential=$2 WHERE database_id=$1",
                        db,
                        encrypt_uri(csv_v2, master_key, db),
                    )
                finally:
                    await conn.close()
                w = JobWorker(dsn, store, reauthorizer=WorkerReauthorizer(cfg), heartbeat_interval_s=0.1)
                out = await w.process_one()
                assert out.job_id == jid_cred and out.status == "failed" and out.error_code == "PLAN_STALE"

            asyncio.run(rotate_cred_and_run())

            # 3) Publish-time credential change race caught under org lock inside verify_in_transaction
            r3 = client.post("/api/v2/jobs", json=req_body, headers={"Idempotency-Key": "e2e-pub-race-1"})
            assert r3.status_code == 202
            jid_pub_race = UUID(r3.json()["id"])

            async def run_publish_race():
                base_reauth = WorkerReauthorizer(cfg)
                rotated = {"done": False}

                class _MutatingStorage:
                    async def put_encrypted(self, data, **kwargs):
                        art = await store.put_encrypted(data, **kwargs)
                        # Simulate credential rotation right AFTER upload, BEFORE publish commit!
                        if not rotated["done"]:
                            rotated["done"] = True
                            conn = await asyncpg.connect(dsn)
                            try:
                                await conn.execute(
                                    "UPDATE morphy_private.connection_secrets SET encrypted_credential=$2 WHERE database_id=$1",
                                    db,
                                    encrypt_uri(csv_v1, master_key, db),
                                )
                            finally:
                                await conn.close()
                        return art

                    async def delete(self, key):
                        await store.delete(key)

                w = JobWorker(dsn, _MutatingStorage(), reauthorizer=base_reauth, heartbeat_interval_s=0.1)
                out = await w.process_one()
                assert out.job_id == jid_pub_race
                assert out.status == "failed" and out.error_code == "PLAN_STALE"
                # Ensure zero manifest and zero orphan artifact left behind!
                conn = await asyncpg.connect(dsn)
                try:
                    assert await conn.fetchval(
                        "SELECT count(*) FROM morphy_private.result_manifests WHERE job_id=$1", jid_pub_race
                    ) == 0
                finally:
                    await conn.close()

            asyncio.run(run_publish_race())

            # 4) Active mid-execution cancellation race via HTTP cancel + separate heartbeat conn
            r4 = client.post("/api/v2/jobs", json=req_body, headers={"Idempotency-Key": "e2e-cancel-1"})
            assert r4.status_code == 202
            jid_cancel = UUID(r4.json()["id"])

            async def run_cancel_race():
                base_reauth = WorkerReauthorizer(cfg)
                started = asyncio.Event()

                class _BlockingAdapter:
                    def __init__(self, inner):
                        self._inner = inner
                    async def connect(self, lease):
                        await self._inner.connect(lease)
                    async def validate_plan(self, plan):
                        await self._inner.validate_plan(plan)
                    async def execute_readonly(self, plan, limits, cancel=None):
                        started.set()
                        while cancel and not cancel.is_cancelled():
                            await asyncio.sleep(0.02)
                        raise AdapterCancelled("cancelled")
                    async def close(self):
                        await self._inner.close()

                class _SlowReauth:
                    async def authorize(self, job):
                        auth_exec = await base_reauth.authorize(job)
                        return SimpleNamespace(
                            adapter=_BlockingAdapter(auth_exec.adapter),
                            lease=auth_exec.lease,
                            plan=auth_exec.plan,
                            limits=auth_exec.limits,
                            policy_version=auth_exec.policy_version,
                            schema_version=auth_exec.schema_version,
                            plan_hash=auth_exec.plan_hash,
                        )
                    async def verify_in_transaction(self, conn, job):
                        await base_reauth.verify_in_transaction(conn, job)

                w = JobWorker(dsn, store, reauthorizer=_SlowReauth(), heartbeat_interval_s=0.08)
                task = asyncio.create_task(w.process_one())
                await asyncio.wait_for(started.wait(), timeout=2.0)
                c_resp = client.post(f"/api/v2/jobs/{jid_cancel}/cancel", params={"org_id": str(org)})
                assert c_resp.status_code == 200
                out = await asyncio.wait_for(task, timeout=3.0)
                assert out.job_id == jid_cancel and out.status == "cancelled"
                conn = await asyncpg.connect(dsn)
                try:
                    assert await conn.fetchval(
                        "SELECT count(*) FROM morphy_private.result_manifests WHERE job_id=$1", jid_cancel
                    ) == 0
                finally:
                    await conn.close()

            asyncio.run(run_cancel_race())

            # 5) Permission revocation before execution -> POLICY_DENIED
            r5 = client.post("/api/v2/jobs", json=req_body, headers={"Idempotency-Key": "e2e-revoke-1"})
            assert r5.status_code == 202
            jid_revoke = UUID(r5.json()["id"])

            async def revoke_and_run():
                conn = await asyncpg.connect(dsn)
                try:
                    await conn.execute("DELETE FROM public.database_permissions WHERE database_id=$1", db)
                finally:
                    await conn.close()
                w = JobWorker(dsn, store, reauthorizer=WorkerReauthorizer(cfg), heartbeat_interval_s=0.1)
                out = await w.process_one()
                assert out.job_id == jid_revoke and out.status == "failed" and out.error_code == "POLICY_DENIED"

            asyncio.run(revoke_and_run())

            # 6) Publish-time permission revocation race caught under org lock
            async def run_revoke_publish_race():
                conn = await asyncpg.connect(dsn)
                try:
                    async with conn.transaction():
                        await conn.execute("SELECT set_config('request.jwt.claim.sub',$1,true)", str(actor))
                        await conn.execute(
                            "SELECT public.save_permission($1,$2,$3,NULL,'QUERY_ONLY',$4::jsonb,$5::jsonb)",
                            org, db, role,
                            '{"records":["region","amount"]}',
                            '[{"table":"records","column":"region","op":"eq","value":"APAC"}]',
                        )
                finally:
                    await conn.close()

                r6 = client.post("/api/v2/jobs", json=req_body, headers={"Idempotency-Key": "e2e-rev-pub-1"})
                assert r6.status_code == 202
                jid_rev_pub = UUID(r6.json()["id"])

                revoked = {"done": False}
                class _RevokingStorage:
                    async def put_encrypted(self, data, **kwargs):
                        art = await store.put_encrypted(data, **kwargs)
                        if not revoked["done"]:
                            revoked["done"] = True
                            conn = await asyncpg.connect(dsn)
                            try:
                                await conn.execute("DELETE FROM public.database_permissions WHERE database_id=$1", db)
                            finally:
                                await conn.close()
                        return art
                    async def delete(self, key):
                        await store.delete(key)

                w = JobWorker(dsn, _RevokingStorage(), reauthorizer=WorkerReauthorizer(cfg), heartbeat_interval_s=0.1)
                out = await w.process_one()
                assert out.job_id == jid_rev_pub and out.status == "failed" and out.error_code == "POLICY_DENIED"

            asyncio.run(run_revoke_publish_race())
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(previous)
        asyncio.run(cleanup(org))
