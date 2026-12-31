"""Full Phase 4/5 end-to-end integration tests.

Pipeline verified:
  HTTP POST /api/v2/jobs
    -> PostgreSQL queue (query_jobs)
    -> JobWorker + durable reservation (result_artifact_reservations, mig 013)
    -> live WorkerReauthorizer + SqliteCsvAdapter
    -> real LocalEncryptedStore (AES-256-GCM, immutable no-overwrite, AAD, dual SHA-256)
    -> atomic publish_reserved_result -> result_manifests
    -> GET /api/v2/jobs/{id}/results
    -> POST /api/v2/exports (csv & parquet) + GET /api/v2/exports/{id}/download
    -> durable retention & cascade cleanup (retention.py, mig 012 + mig 013)
"""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
import base64
import csv
import hashlib
import io
import os
from types import SimpleNamespace
from uuid import UUID, uuid4

import asyncpg
from fastapi.testclient import TestClient
import pytest

from app.engine import api, retention
from app.engine.job_auth import WorkerReauthorizer
from app.engine.jobs import JobWorker
from app.engine.results import (
    LocalEncryptedStore,
    StorageConflictError,
    StorageIntegrityError,
    allocate_object_key,
    build_result_aad,
)
from app.engine.security import encrypt_uri
from app.main import app


def test_local_encrypted_store_immutable_no_overwrite_and_retention_compat(tmp_path):
    """Non-DB check: real encrypted write on this OS (Windows/Linux), no overwrite, AAD, dual SHA-256."""
    org_id = uuid4()
    job_id = uuid4()
    key = allocate_object_key()
    aad = build_result_aad(org_id, job_id, key, 1)
    store = LocalEncryptedStore(tmp_path, os.urandom(32), key_version="res-v1")
    payload = b'{"columns":["a"],"column_types":["text"],"rows":[["hello"]],"row_count":1,"truncated":false,"elapsed_ms":1.0}'

    async def check():
        art = await store.put_encrypted(
            payload,
            object_key=key,
            content_type="application/json",
            ttl_seconds=600,
            max_bytes=4096,
            aad=aad,
        )
        assert art.plaintext_sha256 == hashlib.sha256(payload).hexdigest()
        assert art.plaintext_bytes == len(payload)
        assert art.ciphertext_bytes == len(payload) + 28
        assert await store.exists(key)

        # Immutable no-overwrite creation (os.link / exclusive create).
        with pytest.raises(StorageConflictError):
            await store.put_encrypted(
                payload,
                object_key=key,
                content_type="application/json",
                ttl_seconds=600,
                max_bytes=4096,
                aad=aad,
            )

        # Wrong AAD rejected.
        with pytest.raises(StorageIntegrityError):
            await store.get_decrypted(
                key,
                expected_plaintext_sha256=art.plaintext_sha256,
                expected_ciphertext_sha256=art.ciphertext_sha256,
                key_version="res-v1",
                aad=build_result_aad(org_id, job_id, key, 2),
            )

        # Valid round-trip succeeds.
        got = await store.get_decrypted(
            key,
            expected_plaintext_sha256=art.plaintext_sha256,
            expected_ciphertext_sha256=art.ciphertext_sha256,
            key_version="res-v1",
            aad=aad,
        )
        assert got == payload

        # Retention contract: idempotent delete removes both blob and metadata.
        await store.delete(key)
        assert not await store.exists(key)
        await store.delete(key)

    asyncio.run(check())


@contextmanager
def _cli_over_asgi(client):
    """Use the real CLI HTTP client, with only network transport replaced.

    The backend runs its real routes, DB policy, worker and encrypted result
    storage. Identity is synthetic as in the surrounding fixture. No network
    or production credentials are used.
    """
    if os.getenv("MORPHY_TEST_CLI_E2E") != "1":
        yield None
        return

    import httpx
    from morphy_cli.client import MorphyClient

    def route(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "127.0.0.1"
        assert request.headers["Authorization"] == "Bearer cli-fixture-token"
        return client.request(
            request.method,
            request.url.raw_path.decode("ascii"),
            headers=request.headers,
            content=request.content,
        )

    cli = MorphyClient("http://127.0.0.1:8000", token="cli-fixture-token")
    cli._http.close()
    cli._http = httpx.Client(
        base_url=cli.base_url, transport=httpx.MockTransport(route), follow_redirects=False
    )
    try:
        yield cli
    finally:
        cli.close()


class _ControllableStore:
    """Thin wrapper around real LocalEncryptedStore for failure-injection tests."""

    def __init__(self, inner: LocalEncryptedStore):
        self._inner = inner
        self.fail_delete_for: set[str] = set()

    async def put_encrypted(self, data: bytes, **kwargs):
        return await self._inner.put_encrypted(data, **kwargs)

    async def get_decrypted(self, object_key: str, **kwargs):
        return await self._inner.get_decrypted(object_key, **kwargs)

    async def exists(self, object_key: str) -> bool:
        return await self._inner.exists(object_key)

    async def delete(self, object_key: str) -> None:
        if object_key in self.fail_delete_for:
            raise OSError("synthetic delete failure")
        await self._inner.delete(object_key)


@pytest.mark.skipif(
    not os.getenv("MORPHY_INTEGRATION_DSN"),
    reason="Set MORPHY_INTEGRATION_DSN pointing to a disposable migrated PostgreSQL DB.",
)
def test_full_e2e_http_worker_reservation_export_retention(tmp_path, monkeypatch):
    dsn = os.environ["MORPHY_INTEGRATION_DSN"]
    master_key = os.urandom(32)
    result_key = os.urandom(32)
    actor = uuid4()
    outsider = uuid4()
    org: UUID | None = None
    cascade_org: UUID | None = None
    tracked_keys: list[str] = []

    monkeypatch.setenv("MORPHY_JOBS_ENABLED", "1")
    monkeypatch.setenv("MORPHY_RESULTS_ENABLED", "1")
    monkeypatch.setenv("MORPHY_RETENTION_ENABLED", "1")
    monkeypatch.setenv("MORPHY_RESULT_ROOT", str(tmp_path))
    monkeypatch.setenv("MORPHY_RESULT_KEY", base64.urlsafe_b64encode(result_key).decode())
    monkeypatch.setenv("MORPHY_RESULT_KEY_VERSION", "res-v1")
    monkeypatch.delenv("VERCEL", raising=False)

    cfg = SimpleNamespace(control_dsn=dsn, encryption_key=master_key, target_hosts=frozenset())
    real_store = LocalEncryptedStore(tmp_path, result_key, key_version="res-v1")
    store = _ControllableStore(real_store)
    csv_data = "region,note,amount,secret_col\nAPAC,=1+1,20,hidden\nEMEA,safe,99,hidden\n"

    async def setup_workspace(name_prefix: str) -> tuple[UUID, UUID, UUID]:
        conn = await asyncpg.connect(dsn)
        try:
            async with conn.transaction():
                await conn.execute("SELECT set_config('request.jwt.claim.sub',$1,true)", str(actor))
                o = await conn.fetchval("SELECT public.create_workspace($1)", name_prefix + actor.hex[:6])
                d = await conn.fetchval("SELECT public.register_database($1,'CSV E2E','sqlite')", o)
                r = await conn.fetchval(
                    "SELECT role_id FROM public.memberships WHERE org_id=$1 AND user_id=$2", o, actor
                )
                await conn.execute(
                    "SELECT public.save_permission($1,$2,$3,NULL,'QUERY_ONLY',$4::jsonb,$5::jsonb)",
                    o,
                    d,
                    r,
                    '{"records":["region","note","amount"]}',
                    '[{"table":"records","column":"region","op":"eq","value":"APAC"}]',
                )
                await conn.execute(
                    "INSERT INTO morphy_private.connection_secrets VALUES($1,$2,'csv-v1')",
                    d,
                    encrypt_uri(csv_data, master_key, d),
                )
                return o, d, r
        finally:
            await conn.close()

    async def setup_users():
        conn = await asyncpg.connect(dsn)
        try:
            async with conn.transaction():
                for u, prefix in ((actor, "e2e_"), (outsider, "out_")):
                    await conn.execute("INSERT INTO auth.users(id) VALUES($1)", u)
                    await conn.execute(
                        "INSERT INTO public.profiles(id,username,display_name) VALUES($1,$2,'E2E')",
                        u,
                        prefix + u.hex[:12],
                    )
        finally:
            await conn.close()

    async def cleanup():
        conn = await asyncpg.connect(dsn)
        try:
            jids: list[UUID] = []
            for o in (org, cascade_org):
                if o is not None:
                    jids.extend(
                        r["id"]
                        for r in await conn.fetch(
                            "SELECT id FROM morphy_private.query_jobs WHERE org_id=$1", o
                        )
                    )
                    await conn.execute("DELETE FROM public.organizations WHERE id=$1", o)
            if jids:
                await conn.execute(
                    "DELETE FROM morphy_private.result_artifact_reservations WHERE job_id=ANY($1::uuid[])",
                    jids,
                )
                await conn.execute(
                    "DELETE FROM morphy_private.result_cleanup_queue WHERE job_id=ANY($1::uuid[])",
                    jids,
                )
            if tracked_keys:
                await conn.execute(
                    "DELETE FROM morphy_private.result_artifact_reservations WHERE object_key=ANY($1::text[])",
                    tracked_keys,
                )
                await conn.execute(
                    "DELETE FROM morphy_private.result_cleanup_queue WHERE object_key=ANY($1::text[])",
                    tracked_keys,
                )
            await conn.execute("DELETE FROM auth.users WHERE id=ANY($1::uuid[])", [actor, outsider])
        finally:
            await conn.close()

    asyncio.run(setup_users())
    org, db, role = asyncio.run(setup_workspace("E2E Main "))
    cascade_org, cascade_db, _ = asyncio.run(setup_workspace("E2E Casc "))

    current_actor = [actor]
    previous = dict(app.dependency_overrides)
    app.dependency_overrides[api.settings] = lambda: cfg
    app.dependency_overrides[api.identity] = lambda: current_actor[0]
    req_body = {
        "org_id": str(org),
        "database_id": str(db),
        "sql": "SELECT region, note, amount FROM records",
    }

    try:
        with TestClient(app) as client, _cli_over_asgi(client) as cli:
            # 1) Submit job via HTTP + verify idempotency and conflict.
            r = client.post("/api/v2/jobs", json=req_body, headers={"Idempotency-Key": "full-e2e-1"})
            assert r.status_code == 202, r.text
            jid = UUID(r.json()["id"])

            r_dup = client.post("/api/v2/jobs", json=req_body, headers={"Idempotency-Key": "full-e2e-1"})
            assert r_dup.status_code == 202 and UUID(r_dup.json()["id"]) == jid

            r_conflict = client.post(
                "/api/v2/jobs",
                json={**req_body, "sql": "SELECT amount FROM records"},
                headers={"Idempotency-Key": "full-e2e-1"},
            )
            assert r_conflict.status_code == 409

            if cli is not None:
                from morphy_cli.client import EngineError

                duplicate = cli.submit_job(org, db, req_body["sql"], idempotency_key="full-e2e-1")
                assert duplicate["id"] == str(jid)
                assert cli.get_job(jid, org)["state"] == "QUEUED"
                assert any(job["id"] == str(jid) for job in cli.list_jobs(org)["jobs"])
                with pytest.raises(EngineError) as exc:
                    cli.submit_job(org, db, "SELECT amount FROM records", idempotency_key="full-e2e-1")
                assert exc.value.status_code == 409

            # 2) Execute via JobWorker + reservation + live reauth + SqliteCsvAdapter + LocalEncryptedStore.
            async def run_worker_and_check_reservation() -> str:
                w = JobWorker(dsn, store, reauthorizer=WorkerReauthorizer(cfg), heartbeat_interval_s=0.1)
                out = await w.process_one()
                assert out.job_id == jid and out.status == "succeeded" and out.object_key is not None
                conn = await asyncpg.connect(dsn)
                try:
                    state = await conn.fetchval(
                        "SELECT state FROM morphy_private.result_artifact_reservations WHERE object_key=$1",
                        out.object_key,
                    )
                    assert state == "PUBLISHED"
                finally:
                    await conn.close()
                return out.object_key

            obj_key = asyncio.run(run_worker_and_check_reservation())
            tracked_keys.append(obj_key)
            assert asyncio.run(real_store.exists(obj_key))

            # 3) Authenticated result download.
            res_route = f"/api/v2/jobs/{jid}/results"
            r_res = client.get(res_route, params={"org_id": str(org)})
            assert r_res.status_code == 200, r_res.text
            assert "no-store" in r_res.headers["cache-control"]
            body = r_res.json()
            assert body["columns"] == ["region", "note", "amount"]
            assert body["rows"] == [["APAC", "=1+1", "20"]]
            if cli is not None:
                assert cli.poll_job(jid, org, interval_s=0, max_wait_s=1)["state"] == "SUCCEEDED"
                assert cli.get_job_results(jid, org) == body

            # Outsider denied (no oracle).
            current_actor[0] = outsider
            assert client.get(res_route, params={"org_id": str(org)}).status_code == 404
            if cli is not None:
                with pytest.raises(EngineError) as exc:
                    cli.get_job_results(jid, org)
                assert exc.value.status_code == 404
            current_actor[0] = actor

            # 4) CSV (formula-safe) and Parquet exports; object key never exposed.
            exp_csv_req = {"org_id": str(org), "job_id": str(jid), "format": "csv"}
            r_csv_exp = client.post("/api/v2/exports", json=exp_csv_req)
            assert r_csv_exp.status_code == 201, r_csv_exp.text
            assert obj_key not in r_csv_exp.text
            csv_eid = r_csv_exp.json()["id"]

            r_csv_dl = client.get(f"/api/v2/exports/{csv_eid}/download", params={"org_id": str(org)})
            assert r_csv_dl.status_code == 200, r_csv_dl.text
            assert list(csv.reader(io.StringIO(r_csv_dl.text))) == [
                ["region", "note", "amount"],
                ["APAC", "'=1+1", "20"],
            ]

            r_pq_exp = client.post("/api/v2/exports", json={**exp_csv_req, "format": "parquet"})
            assert r_pq_exp.status_code == 201, r_pq_exp.text
            pq_eid = r_pq_exp.json()["id"]
            if cli is not None:
                cli_csv = cli.create_export(org, jid, "csv")
                assert list(csv.reader(io.StringIO(cli.download_export(cli_csv["id"], org).decode()))) == [
                    ["region", "note", "amount"],
                    ["APAC", "'=1+1", "20"],
                ]
                cli_pq = cli.create_export(org, jid, "parquet")
                assert cli.download_export(cli_pq["id"], org).startswith(b"PAR1")
            r_pq_dl = client.get(f"/api/v2/exports/{pq_eid}/download", params={"org_id": str(org)})
            assert r_pq_dl.status_code == 200, r_pq_dl.text
            pq = pytest.importorskip("pyarrow.parquet")
            assert pq.read_table(io.BytesIO(r_pq_dl.content)).to_pydict() == {
                "region": ["APAC"],
                "note": ["=1+1"],
                "amount": ["20"],
            }

            # 5) Permission revocation blocks both result and export download.
            async def toggle_permission(revoke: bool):
                conn = await asyncpg.connect(dsn)
                try:
                    if revoke:
                        await conn.execute("DELETE FROM public.database_permissions WHERE database_id=$1", db)
                    else:
                        async with conn.transaction():
                            await conn.execute("SELECT set_config('request.jwt.claim.sub',$1,true)", str(actor))
                            await conn.execute(
                                "SELECT public.save_permission($1,$2,$3,NULL,'QUERY_ONLY',$4::jsonb,$5::jsonb)",
                                org,
                                db,
                                role,
                                '{"records":["region","note","amount"]}',
                                '[{"table":"records","column":"region","op":"eq","value":"APAC"}]',
                            )
                finally:
                    await conn.close()

            asyncio.run(toggle_permission(True))
            assert client.get(res_route, params={"org_id": str(org)}).status_code == 404
            assert client.get(f"/api/v2/exports/{csv_eid}/download", params={"org_id": str(org)}).status_code == 404
            if cli is not None:
                with pytest.raises(EngineError) as exc:
                    cli.download_export(csv_eid, org)
                assert exc.value.status_code == 404
            asyncio.run(toggle_permission(False))

            # 6) Reservation safety + cascade reclamation + delete failure retry + final cleanup.
            async def verify_reservations_and_retention():
                nonlocal cascade_org
                conn = await asyncpg.connect(dsn)
                try:
                    worker_a = uuid4()
                    worker_b = uuid4()
                    worker_c = uuid4()
                    digest = "a" * 64
                    enc_dummy = b"\x01" * 40

                    async def put_dummy_object(k: str):
                        tracked_keys.append(k)
                        await real_store.put_encrypted(
                            b'{"rows":[]}',
                            object_key=k,
                            content_type="application/json",
                            ttl_seconds=3600,
                            max_bytes=1024,
                            aad=build_result_aad(org, uuid4(), k, 1),
                        )

                    # 6a) Active RESERVED artifact (backdated 10 days) is NEVER reclaimed or deleted.
                    j_act = await conn.fetchrow(
                        "SELECT * FROM morphy_private.enqueue_query_job($1,$2,$3,$4,$5,$6,'v1',$7,$7,$7,1024)",
                        org, db, actor, uuid4().hex * 2, digest, enc_dummy, digest,
                    )
                    c_act = await conn.fetchrow("SELECT * FROM morphy_private.claim_query_job($1)", worker_a)
                    act_key = allocate_object_key()
                    await put_dummy_object(act_key)
                    assert await conn.fetchval(
                        "SELECT morphy_private.reserve_result_artifact($1,$2,$3,$4)",
                        act_key, c_act["id"], worker_a, c_act["lease_epoch"],
                    ) is True
                    await conn.execute(
                        "UPDATE morphy_private.result_artifact_reservations "
                        "SET reserved_at=clock_timestamp()-interval '10 days' WHERE object_key=$1",
                        act_key,
                    )
                    # Even if accidentally queued at the head of the queue, delete_one MUST defer it.
                    await conn.execute(
                        "INSERT INTO morphy_private.result_cleanup_queue(object_key,job_id,next_attempt_at) "
                        "VALUES($1,$2,clock_timestamp()-interval '100 years')",
                        act_key, c_act["id"],
                    )
                    assert await retention.delete_one(conn, store) == "deferred"
                    assert await real_store.exists(act_key)
                    await conn.execute(
                        "DELETE FROM morphy_private.result_cleanup_queue WHERE object_key=$1",
                        act_key,
                    )

                    # 6b) Crashed/expired RESERVED artifact IS reclaimed & deleted.
                    j_exp = await conn.fetchrow(
                        "SELECT * FROM morphy_private.enqueue_query_job($1,$2,$3,$4,$5,$6,'v1',$7,$7,$7,1024)",
                        org, db, actor, uuid4().hex * 2, digest, enc_dummy, digest,
                    )
                    c_exp = await conn.fetchrow("SELECT * FROM morphy_private.claim_query_job($1)", worker_b)
                    exp_key = allocate_object_key()
                    await put_dummy_object(exp_key)
                    assert await conn.fetchval(
                        "SELECT morphy_private.reserve_result_artifact($1,$2,$3,$4)",
                        exp_key, c_exp["id"], worker_b, c_exp["lease_epoch"],
                    ) is True
                    await conn.execute(
                        "UPDATE morphy_private.query_jobs SET lease_expires_at=clock_timestamp()-interval '1 second' WHERE id=$1",
                        c_exp["id"],
                    )

                    # 6c) Cascade-deleted org with uncommitted RESERVED artifact IS reclaimed & deleted.
                    j_casc = await conn.fetchrow(
                        "SELECT * FROM morphy_private.enqueue_query_job($1,$2,$3,$4,$5,$6,'v1',$7,$7,$7,1024)",
                        cascade_org, cascade_db, actor, uuid4().hex * 2, digest, enc_dummy, digest,
                    )
                    c_casc = await conn.fetchrow("SELECT * FROM morphy_private.claim_query_job($1)", worker_c)
                    casc_key = allocate_object_key()
                    await put_dummy_object(casc_key)
                    assert await conn.fetchval(
                        "SELECT morphy_private.reserve_result_artifact($1,$2,$3,$4)",
                        casc_key, c_casc["id"], worker_c, c_casc["lease_epoch"],
                    ) is True
                    await conn.execute("DELETE FROM public.organizations WHERE id=$1", cascade_org)
                    cascade_org = None

                    # 6d) Backdate the real published manifest; inject delete failure first.
                    await conn.execute(
                        "UPDATE morphy_private.result_manifests "
                        "SET created_at=clock_timestamp()-interval '2 hours', expires_at=clock_timestamp()-interval '1 second' "
                        "WHERE job_id=$1",
                        jid,
                    )
                    store.fail_delete_for.add(obj_key)
                    r1 = await retention.sweep(conn, store)
                    assert r1.queued >= 1 and r1.retry >= 1
                    # Active reservation untouched; expired & cascaded deleted!
                    assert await real_store.exists(act_key)
                    assert not await real_store.exists(exp_key)
                    assert not await real_store.exists(casc_key)
                    # Failed manifest stays intact for retry.
                    assert await real_store.exists(obj_key)
                    assert await conn.fetchval(
                        "SELECT count(*) FROM morphy_private.result_manifests WHERE job_id=$1", jid
                    ) == 1
                    assert await conn.fetchval(
                        "SELECT attempts FROM morphy_private.result_cleanup_queue WHERE object_key=$1", obj_key
                    ) == 1

                    # 6e) Clear failure, allow immediate retry -> blob, manifest, exports, reservation & ticket all gone.
                    store.fail_delete_for.clear()
                    await conn.execute(
                        "UPDATE morphy_private.result_cleanup_queue SET next_attempt_at=clock_timestamp() WHERE object_key=$1",
                        obj_key,
                    )
                    r2 = await retention.sweep(conn, store)
                    assert r2.deleted >= 1
                    assert not await real_store.exists(obj_key)
                    assert await real_store.exists(act_key)
                    assert await conn.fetchval(
                        "SELECT count(*) FROM morphy_private.result_manifests WHERE job_id=$1", jid
                    ) == 0
                    assert await conn.fetchval(
                        "SELECT count(*) FROM morphy_private.result_exports WHERE job_id=$1", jid
                    ) == 0
                    assert await conn.fetchval(
                        "SELECT count(*) FROM morphy_private.result_artifact_reservations WHERE object_key=$1", obj_key
                    ) == 0
                    assert await conn.fetchval(
                        "SELECT count(*) FROM morphy_private.result_cleanup_queue WHERE object_key=$1", obj_key
                    ) == 0

                    # Clean up the still-active test fixture blob & reservation row.
                    await real_store.delete(act_key)
                finally:
                    await conn.close()

            asyncio.run(verify_reservations_and_retention())
            # After retention deleted the manifest, HTTP result & export download return 404.
            assert client.get(res_route, params={"org_id": str(org)}).status_code == 404
            assert client.get(f"/api/v2/exports/{csv_eid}/download", params={"org_id": str(org)}).status_code == 404
            if cli is not None:
                with pytest.raises(EngineError) as exc:
                    cli.get_job_results(jid, org)
                assert exc.value.status_code == 404
                cancelled = cli.submit_job(org, db, "SELECT amount FROM records",
                                           idempotency_key="full-e2e-cli-cancel")
                assert cli.cancel_job(cancelled["id"], org)["state"] == "CANCELLED"
                assert cli.cancel_job(cancelled["id"], org)["state"] == "CANCELLED"
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(previous)
        asyncio.run(cleanup())
