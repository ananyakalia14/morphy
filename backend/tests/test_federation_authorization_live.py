"""Staging-only permission and quota checks on disposable migrated PostgreSQL."""
import asyncio
import os
from types import SimpleNamespace
from uuid import UUID,uuid4

import asyncpg
import pytest

from app.engine.federation.authorization import (
    FederationAuthorizationDenied, approve_prepared, authorize_attempt, prepare_for_approval, prepared_preview,
)
from app.engine.federation.plan import parse_plan
from app.engine.federation.submission import submit_prepared
from app.engine.federation.attempt import execute_claimed_attempt
from app.engine.federation.worker import FederationJobWorker
from app.engine.results import LocalEncryptedStore,build_result_aad
import json
import httpx
from app.main import app
from app.engine import api,result_api
from app.engine.federation.bridge import execute_federation_with_adapters
from app.engine.federation.codec import FederationInputError
from dataclasses import replace
from fastapi import HTTPException
from app.engine.security import encrypt_uri


def test_preparation_off_by_default(monkeypatch):
    monkeypatch.delenv("MORPHY_FEDERATION_STAGING", raising=False)
    with pytest.raises(FederationAuthorizationDenied):
        asyncio.run(prepare_for_approval(None, uuid4(), uuid4(), None))
    monkeypatch.setenv("MORPHY_FEDERATION_STAGING", "1")
    monkeypatch.setenv("VERCEL", "1")
    with pytest.raises(FederationAuthorizationDenied):
        asyncio.run(prepare_for_approval(None, uuid4(), uuid4(), None))


@pytest.mark.skipif(not os.getenv("MORPHY_INTEGRATION_DSN"), reason="Disposable migrated PostgreSQL only")
def test_prepare_and_reauthorize_two_csv_sources(monkeypatch,tmp_path):
    monkeypatch.setenv("MORPHY_FEDERATION_STAGING", "1")
    monkeypatch.delenv("VERCEL", raising=False)
    monkeypatch.delenv("MORPHY_QUOTAS_ENABLED", raising=False)
    monkeypatch.setenv("MORPHY_JOBS_ENABLED","1")
    monkeypatch.setenv("MORPHY_RESULTS_ENABLED","1")

    async def scenario():
        dsn = os.environ["MORPHY_INTEGRATION_DSN"]
        cfg = SimpleNamespace(control_dsn=dsn, encryption_key=os.urandom(32), target_hosts=frozenset())
        actor = uuid4()
        successor = uuid4()
        org = None
        admin = await asyncpg.connect(dsn)
        try:
            async with admin.transaction():
                await admin.execute("INSERT INTO auth.users(id) VALUES($1)", actor)
                await admin.execute(
                    "INSERT INTO public.profiles(id,username,display_name) VALUES($1,$2,'Federation fixture')",
                    actor, "fauth_" + actor.hex[:12],
                )
                await admin.execute("SELECT set_config('request.jwt.claim.sub',$1,true)", str(actor))
                org = await admin.fetchval("SELECT public.create_workspace('Federation authorization fixture')")
                left = await admin.fetchval("SELECT public.register_database($1,'Orders','sqlite')", org)
                right = await admin.fetchval("SELECT public.register_database($1,'Customers','sqlite')", org)
                role = await admin.fetchval("SELECT role_id FROM public.memberships WHERE org_id=$1 AND user_id=$2", org, actor)
                for source, cols, csv in (
                    (left, '{"records":["cust_key","amount"]}', "cust_key,amount\nK1,10\n"),
                    (right, '{"records":["cust_key","name"]}', "cust_key,name\nK1,Alice\n"),
                ):
                    await admin.execute(
                        "SELECT public.save_permission($1,$2,$3,NULL,'QUERY_ONLY',$4::jsonb,'[]'::jsonb)",
                        org, source, role, cols,
                    )
                    await admin.execute("INSERT INTO morphy_private.connection_secrets VALUES($1,$2,'csv-v1')",
                                        source, encrypt_uri(csv, cfg.encryption_key, source))
                    assert await admin.fetchval(
                        "SELECT morphy_private.set_federation_source_grant($1,$2,true,$3::jsonb)",
                        org, source, '{"records":["cust_key"]}',
                    ) == 1

            plan = parse_plan({
                "version":1, "left":{"database_id":str(left),"table":"records"},
                "right":{"database_id":str(right),"table":"records"},
                "join":{"left_column":"cust_key","right_column":"cust_key","key_type":"text"},
                "output":[{"side":"left","column":"amount","alias":"amount"},
                          {"side":"right","column":"name","alias":"customer_name"}],
                "limits":{"input_rows_per_source":50,"input_bytes_total":100000,
                          "output_rows":50,"output_bytes":100000,"timeout_seconds":10},
            })
            approved = await prepare_for_approval(cfg, org, actor, plan)
            row = await admin.fetchrow("SELECT * FROM morphy_private.federation_approvals WHERE id=$1", approved.approval_id)
            assert row and row["approved_at"] is None
            preview = await prepared_preview(cfg,org,actor,approved.approval_id)
            assert set(preview) == {"approval_id","expires_at","approved","plan"}
            assert preview["plan"] == plan.to_wire() and not preview["approved"]
            with pytest.raises(FederationAuthorizationDenied):
                await prepared_preview(cfg,org,uuid4(),approved.approval_id)
            payload = await admin.fetchval(
                "SELECT ciphertext FROM morphy_private.federation_prepared_snapshots WHERE approval_id=$1",
                approved.approval_id,
            )
            assert b"cust_key" not in payload
            # Copy a valid ciphertext to another approval. Associated data must reject it.
            old_overrides=dict(app.dependency_overrides)
            try:
                app.dependency_overrides[api.settings]=lambda:cfg
                app.dependency_overrides[api.identity]=lambda:actor
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url="http://fixture") as client:
                    prepared_response=await client.post("/api/v2/federation/preparations",
                                                        json={"org_id":str(org),"plan":plan.to_wire()})
                    assert prepared_response.status_code==201 and not prepared_response.json()["approved"]
                    another=SimpleNamespace(approval_id=UUID(prepared_response.json()["approval_id"]))
            finally:
                app.dependency_overrides.clear()
                app.dependency_overrides.update(old_overrides)
            original = await admin.fetchval(
                "SELECT ciphertext FROM morphy_private.federation_prepared_snapshots WHERE approval_id=$1",
                another.approval_id,
            )
            await admin.execute("UPDATE morphy_private.federation_prepared_snapshots SET ciphertext=$1 WHERE approval_id=$2",
                                payload,another.approval_id)
            with pytest.raises(FederationAuthorizationDenied):
                await approve_prepared(cfg,org,actor,another.approval_id)
            await admin.execute("UPDATE morphy_private.federation_prepared_snapshots SET ciphertext=$1 WHERE approval_id=$2",
                                original,another.approval_id)
            result = await approve_prepared(cfg,org,actor,approved.approval_id)
            assert result == {"approval_id":str(approved.approval_id),"approved":True}
            with pytest.raises(FederationAuthorizationDenied):
                await approve_prepared(cfg,org,actor,approved.approval_id)
            # Unapproved snapshot cannot enqueue. Both simultaneous identical
            # submissions return the same durable job, with one approval consumed.
            with pytest.raises(FederationAuthorizationDenied):
                await submit_prepared(cfg,org,actor,another.approval_id,"fed-other-key")
            one,two = await asyncio.gather(
                submit_prepared(cfg,org,actor,approved.approval_id,"fed-test-key"),
                submit_prepared(cfg,org,actor,approved.approval_id,"fed-test-key"),
            )
            assert one == two and one["job_kind"]=="federation_v1" and one["state"]=="QUEUED"
            jid=one["id"]
            assert await admin.fetchval("SELECT count(*) FROM morphy_private.job_sources WHERE job_id=$1",jid)==2
            assert await admin.fetchval("SELECT consumed_job_id FROM morphy_private.federation_approvals WHERE id=$1",
                                         approved.approval_id)==jid
            assert not await admin.fetch("SELECT * FROM morphy_private.claim_query_job($1)",uuid4())
            with pytest.raises(FederationAuthorizationDenied):
                await submit_prepared(cfg,org,actor,approved.approval_id,"fed-new-key")
            with pytest.raises(HTTPException) as conflict:
                await submit_prepared(cfg,org,actor,another.approval_id,"fed-test-key")
            assert conflict.value.status_code==409
            assert await admin.fetchval("SELECT count(*) FROM morphy_private.query_jobs WHERE org_id=$1",org)==1
            authorized = await authorize_attempt(cfg, org, actor, approved.snapshot)
            assert authorized.snapshot.snapshot_digest() == approved.snapshot.snapshot_digest()
            assert authorized.left.lease.database_id == left and authorized.right.lease.database_id == right
            counts = await admin.fetch(
                "SELECT day_count FROM morphy_private.api_quota_counters WHERE org_id=$1 AND operation IN ('federation_prepare','federation_attempt')", org,
            )
            assert sorted(r["day_count"] for r in counts) == [2,2,4,4]
            # A changed compiled hash must fail inside the bridge itself,
            # even if earlier authorization produced trusted source bindings.
            wrong = replace(approved.snapshot, sources=(
                replace(approved.snapshot.sources[0],compiled_plan_hash="f"*64),
                approved.snapshot.sources[1],
            ))
            with pytest.raises(FederationInputError):
                await execute_federation_with_adapters(plan,authorized.left,authorized.right,
                                                       expected_snapshot=wrong)
            # No federation claim function yet: simulate a claim only in this
            # disposable fixture to exercise the fenced attempt execution.
            worker=uuid4()
            await admin.execute(
                """UPDATE morphy_private.query_jobs SET state='RUNNING',worker_id=$1,
                   attempt=1,lease_epoch=1,lease_expires_at=clock_timestamp()+interval '30 seconds'
                   WHERE id=$2""",worker,jid,
            )
            with pytest.raises(FederationAuthorizationDenied):
                await execute_claimed_attempt(cfg,jid,org,worker,2)
            with pytest.raises(FederationAuthorizationDenied):
                await execute_claimed_attempt(cfg,jid,org,uuid4(),1)
            run=await execute_claimed_attempt(cfg,jid,org,worker,1)
            assert run.result.columns==("amount","customer_name")
            assert run.result.rows==(("10","Alice"),)
            assert run.result.row_count==1

            # Exercise real typed claim, heartbeat, encrypted reservation and
            # publication. Legacy SQL claim remains isolated.
            old_overrides=dict(app.dependency_overrides)
            try:
                app.dependency_overrides[api.settings]=lambda:cfg
                app.dependency_overrides[api.identity]=lambda:actor
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url="http://fixture") as client:
                    base_path=f"/api/v2/federation/preparations/{another.approval_id}"
                    confirmed=await client.post(base_path+"/approve",json={"org_id":str(org),"confirm":True})
                    assert confirmed.status_code==200 and confirmed.json()["approved"]
                    submitted=await client.post(base_path+"/submit",json={"org_id":str(org)},
                                                headers={"Idempotency-Key":"fed-second-key"})
                    assert submitted.status_code==202
                    second={**submitted.json(),"id":UUID(submitted.json()["id"])}
            finally:
                app.dependency_overrides.clear()
                app.dependency_overrides.update(old_overrides)
            storage=LocalEncryptedStore(tmp_path,os.urandom(32),key_version="fixture-v1")
            typed_worker=FederationJobWorker(cfg,storage,heartbeat_interval_s=0.05)
            outcome=await typed_worker.process_one()
            assert outcome.job_id==second["id"] and outcome.status=="succeeded"
            result=await admin.fetchrow("SELECT * FROM morphy_private.result_manifests WHERE job_id=$1",second["id"])
            assert result is not None
            plaintext=await storage.get_decrypted(result["object_key"],
                expected_plaintext_sha256=result["plaintext_sha256"],
                expected_ciphertext_sha256=result["ciphertext_sha256"],key_version=result["key_version"],
                aad=build_result_aad(org,second["id"],result["object_key"],result["lease_epoch"]))
            assert json.loads(plaintext)["rows"]==[["10","Alice"]]
            assert await admin.fetchval("SELECT state FROM morphy_private.result_artifact_reservations WHERE object_key=$1",
                                         result["object_key"])=="PUBLISHED"
            assert (await typed_worker.process_one()).status=="idle"
            # The independent API exposes only sanitized typed status/results
            # and on-demand exports, never via the legacy SQL endpoints.
            old_overrides=dict(app.dependency_overrides)
            try:
                app.dependency_overrides[api.settings]=lambda:cfg
                app.dependency_overrides[api.identity]=lambda:actor
                monkeypatch.setattr(result_api,"storage",lambda:storage)
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url="http://fixture") as client:
                    path=f"/api/v2/federation/jobs/{second['id']}"
                    params={"org_id":str(org)}
                    status=await client.get(path,params=params)
                    assert status.status_code==200 and status.json()["state"]=="SUCCEEDED"
                    assert "request_ciphertext" not in status.json()
                    result_response=await client.get(path+"/results",params=params)
                    assert result_response.status_code==200 and result_response.json()["rows"]==[["10","Alice"]]
                    assert "no-store" in result_response.headers["cache-control"]
                    exported=await client.get(path+"/export",params={**params,"format":"csv"})
                    assert exported.status_code==200 and "Alice" in exported.text
                    legacy=await client.get(f"/api/v2/jobs/{second['id']}",params=params)
                    assert legacy.status_code==404
                    app.dependency_overrides[api.identity]=lambda:uuid4()
                    assert (await client.get(path+"/results",params=params)).status_code==404
                    app.dependency_overrides[api.identity]=lambda:actor
                    # Confirmation cannot be omitted or false.
                    denied_confirmation=await client.post(f"/api/v2/federation/preparations/{another.approval_id}/approve",
                                                          json={"org_id":str(org),"confirm":False})
                    assert denied_confirmation.status_code==422
            finally:
                app.dependency_overrides.clear()
                app.dependency_overrides.update(old_overrides)

            # Requeue the manually claimed fixture for a real lease-epoch 2.
            # Revoke the right grant after upload but before publication;
            # the transaction must deny publication and delete its own artifact.
            await admin.execute(
                """UPDATE morphy_private.query_jobs SET state='QUEUED',worker_id=NULL,lease_expires_at=NULL
                   WHERE id=$1""",jid)
            class RevokingStore(LocalEncryptedStore):
                async def put_encrypted(self,*args,**kwargs):
                    artifact=await super().put_encrypted(*args,**kwargs)
                    self.uploaded=artifact.object_key
                    async with admin.transaction():
                        await admin.execute("SELECT set_config('request.jwt.claim.sub',$1,true)",str(actor))
                        await admin.execute(
                            "SELECT morphy_private.set_federation_source_grant($1,$2,false,'{}'::jsonb)",org,right)
                    return artifact
            revoking=RevokingStore(tmp_path,os.urandom(32),key_version="revocation-v1")
            denied=await FederationJobWorker(cfg,revoking,heartbeat_interval_s=0.05).process_one()
            assert denied.job_id==jid and denied.status=="failed" and denied.error_code=="POLICY_DENIED"
            assert not await admin.fetchval("SELECT 1 FROM morphy_private.result_manifests WHERE job_id=$1",jid)
            assert not await revoking.exists(revoking.uploaded)
            # Revocation also denies reading the previously successful artifact.
            old_overrides=dict(app.dependency_overrides)
            try:
                app.dependency_overrides[api.settings]=lambda:cfg
                app.dependency_overrides[api.identity]=lambda:actor
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url="http://fixture") as client:
                    assert (await client.get(f"/api/v2/federation/jobs/{second['id']}/results",
                                             params={"org_id":str(org)})).status_code==404
            finally:
                app.dependency_overrides.clear()
                app.dependency_overrides.update(old_overrides)

            def must_not_connect(_):
                raise AssertionError("Denied authorization must not construct an adapter")

            with pytest.raises(FederationAuthorizationDenied):
                await authorize_attempt(cfg, org, uuid4(), approved.snapshot, adapter_factory=must_not_connect)
            async with admin.transaction():
                await admin.execute("SELECT set_config('request.jwt.claim.sub',$1,true)", str(actor))
                await admin.execute("SELECT morphy_private.set_federation_source_grant($1,$2,false,'{}'::jsonb)", org, right)
            with pytest.raises(FederationAuthorizationDenied):
                await authorize_attempt(cfg, org, actor, approved.snapshot, adapter_factory=must_not_connect)
            with pytest.raises(FederationAuthorizationDenied):
                await prepare_for_approval(cfg, org, actor, plan, adapter_factory=must_not_connect)
            with pytest.raises(FederationAuthorizationDenied):
                await approve_prepared(cfg,org,actor,another.approval_id)
            with pytest.raises(FederationAuthorizationDenied):
                await submit_prepared(cfg,org,actor,approved.approval_id,"fed-test-key")
            with pytest.raises(FederationAuthorizationDenied):
                await execute_claimed_attempt(cfg,jid,org,worker,1)

            # Membership/approval removal must invalidate the typed job and
            # queue its published artifact for the existing durable retention.
            async with admin.transaction():
                await admin.execute("INSERT INTO auth.users(id) VALUES($1)",successor)
                await admin.execute("INSERT INTO public.profiles(id,username,display_name) VALUES($1,$2,'Successor fixture')",
                                    successor,"fnext_"+successor.hex[:12])
                await admin.execute("INSERT INTO public.memberships(org_id,user_id,role_id) VALUES($1,$2,$3)",
                                    org,successor,role)
                await admin.execute("UPDATE public.organizations SET owner_id=$1 WHERE id=$2",successor,org)
                await admin.execute("DELETE FROM public.memberships WHERE org_id=$1 AND user_id=$2",org,actor)
            assert not await admin.fetchval("SELECT 1 FROM morphy_private.query_jobs WHERE id=$1",second["id"])
            assert not await admin.fetchval("SELECT 1 FROM morphy_private.query_jobs WHERE id=$1",jid)
            assert not await admin.fetchval("SELECT 1 FROM morphy_private.federation_prepared_snapshots WHERE approval_id=$1",
                                            another.approval_id)
            assert await admin.fetchval("SELECT 1 FROM morphy_private.result_cleanup_queue WHERE object_key=$1",
                                        result["object_key"])
        finally:
            if org is not None:
                await admin.execute("DELETE FROM public.organizations WHERE id=$1", org)
            await admin.execute("DELETE FROM auth.users WHERE id=ANY($1::uuid[])",[actor,successor])
            await admin.close()

    asyncio.run(scenario())
