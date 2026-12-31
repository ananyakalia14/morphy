"""Legacy SQL entrypoints must deny future typed jobs before any read or execution."""
from __future__ import annotations

import asyncio
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import asyncpg
import pytest
from fastapi import HTTPException

from app.engine import job_auth, jobs_api, result_api
from app.engine.jobs.worker import JobRecord, JobWorker, ReauthorizationError


@pytest.mark.parametrize("kind", ["federation_v1", "mongo_read_v1", "unknown", None])
def test_legacy_sql_auth_rejects_kind_before_decrypt_or_database(kind, monkeypatch):
    job = SimpleNamespace(job_kind=kind, key_version=job_auth.KEY_VERSION)
    with pytest.raises(ValueError, match="Unsupported SQL job"):
        asyncio.run(job_auth.verify_job(object(), job))
    monkeypatch.setenv("MORPHY_JOBS_ENABLED", "1")
    monkeypatch.delenv("VERCEL", raising=False)
    with pytest.raises(ReauthorizationError):
        asyncio.run(job_auth.WorkerReauthorizer(object()).verify_in_transaction(object(), job))


def test_legacy_worker_rejects_non_sql_claim_before_authorization(monkeypatch):
    job = JobRecord.from_row(dict(
        id=uuid4(), org_id=uuid4(), database_id=uuid4(), actor_id=uuid4(),
        request_ciphertext=b"not a real payload", key_version="job-aesgcm-v2",
        plan_hash="a"*64, policy_version="b"*64, schema_version="c"*64,
        attempt=1,max_attempts=3,lease_epoch=1,max_result_bytes=100,job_kind="federation_v1",
    ))
    reauth = SimpleNamespace(authorize=AsyncMock(side_effect=AssertionError("must not authorize")))
    worker = JobWorker("unused", SimpleNamespace(), reauthorizer=reauth)
    monkeypatch.setattr(worker, "_claim_one", AsyncMock(return_value=job))
    failed = AsyncMock(return_value="failed")
    monkeypatch.setattr(worker, "_fail_fenced", failed)
    result = asyncio.run(worker.process_one())
    assert result.status == "failed" and result.error_code == "POLICY_DENIED"
    failed.assert_awaited_once_with(job, "POLICY_DENIED")
    reauth.authorize.assert_not_awaited()


@pytest.mark.skipif(not os.getenv("MORPHY_INTEGRATION_DSN"), reason="Disposable migrated PostgreSQL only")
def test_live_sql_visibility_status_result_export_and_replay_deny_typed_job():
    async def scenario():
        conn = await asyncpg.connect(os.environ["MORPHY_INTEGRATION_DSN"])
        tx = conn.transaction()
        await tx.start()
        try:
            # The temporary gate change and every fixture are rolled back in
            # the SAME DB transaction. Other sessions never see typed jobs.
            actor, jid, export_id = uuid4(), uuid4(), uuid4()
            h = "a" * 64
            await conn.execute("INSERT INTO auth.users(id) VALUES($1)", actor)
            await conn.execute("INSERT INTO public.profiles(id,username,display_name) VALUES($1,$2,'Kind fixture')",
                               actor,"kind_"+actor.hex[:12])
            await conn.execute("SELECT set_config('request.jwt.claim.sub',$1,true)",str(actor))
            org=await conn.fetchval("SELECT public.create_workspace('Kind fixture')")
            db=await conn.fetchval("SELECT public.register_database($1,'CSV','sqlite')",org)
            role=await conn.fetchval("SELECT role_id FROM public.memberships WHERE org_id=$1 AND user_id=$2",org,actor)
            await conn.execute("SELECT public.save_permission($1,$2,$3,NULL,'QUERY_ONLY',$4::jsonb,'[]')",
                               org,db,role,'{"records":["amount"]}')
            await conn.execute("ALTER TABLE morphy_private.query_jobs DROP CONSTRAINT query_jobs_sql_only_until_typed_dispatch")
            await conn.execute("""INSERT INTO morphy_private.query_jobs(
              id,org_id,database_id,actor_id,job_kind,idempotency_key_hash,request_hash,request_ciphertext,
              key_version,plan_hash,policy_version,schema_version,state,attempt,lease_epoch,finished_at)
              VALUES($1,$2,$3,$4,'federation_v1',$5,$5,$6,'job-aesgcm-v2',$5,$5,$5,'SUCCEEDED',1,1,clock_timestamp())""",
              jid,org,db,actor,h,b"x"*29)
            await conn.execute("""INSERT INTO morphy_private.result_manifests(
              job_id,org_id,lease_epoch,object_key,plaintext_sha256,ciphertext_sha256,plaintext_bytes,ciphertext_bytes,
              content_type,key_version,expires_at)
              VALUES($1,$2,1,$3,$4,$4,10,38,'application/json','v1',clock_timestamp()+interval '1 hour')""",
              jid,org,f"results/{uuid4()}.enc",h)
            await conn.execute("INSERT INTO morphy_private.result_exports(id,job_id,format) VALUES($1,$2,'csv')",
                               export_id,jid)

            rows=await conn.fetch(f"SELECT {jobs_api.COLUMNS} FROM morphy_private.query_jobs j WHERE {jobs_api.VISIBLE}",
                                  actor,org)
            assert not rows
            with pytest.raises(HTTPException) as exc:
                await jobs_api.visible_job(conn,actor,org,jid)
            assert exc.value.status_code==404
            for identifier,export in ((jid,False),(export_id,True)):
                with pytest.raises(HTTPException) as exc:
                    await result_api.manifest(conn,actor,org,identifier,export=export)
                assert exc.value.status_code==404

            with pytest.raises(asyncpg.UniqueViolationError):
                async with conn.transaction():
                    await conn.fetchrow("SELECT * FROM morphy_private.enqueue_query_job($1,$2,$3,$4,$4,$5,'v1',$4,$4,$4,100)",
                                        org,db,actor,h,b"x"*29)
            assert await conn.fetchval("SELECT job_kind FROM morphy_private.query_jobs WHERE id=$1",jid)=="federation_v1"
        finally:
            await tx.rollback()
            await conn.close()
    asyncio.run(scenario())
