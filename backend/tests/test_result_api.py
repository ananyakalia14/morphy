"""Export codec and real manifest/storage HTTP authorization tests."""
import asyncio
import base64
import csv
import io
import hashlib
from datetime import datetime,timedelta,timezone
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
import json
import os
from types import SimpleNamespace
from uuid import UUID,uuid4

import asyncpg
import pytest
from fastapi.testclient import TestClient
from app.main import app
from app.engine import api,export_codec,result_api
from app.engine.security import encrypt_uri


def test_csv_formula_safe_and_parquet_types():
    payload=json.dumps({"columns":["=header","amount"],"rows":[[" \t=1+1",-5],["\ufeff@cmd",2]],"row_count":2}).encode()
    rows=list(csv.reader(io.StringIO(export_codec.convert(payload,"csv").decode())))
    assert rows==[["'=header","amount"],["' \t=1+1","-5"],["'\ufeff@cmd","2"]]
    pq=pytest.importorskip("pyarrow.parquet")
    table=pq.read_table(io.BytesIO(export_codec.convert(payload,"parquet")))
    assert table.column("amount").to_pylist()==[-5,2]
    assert table.column("=header").to_pylist()==[" \t=1+1","\ufeff@cmd"]


def test_invalid_envelopes_and_duplicate_parquet():
    for bad in [b"not-json",b'{"columns":["a"],"rows":[[1,2]],"row_count":1}',
                b'{"columns":["a"],"rows":[[NaN]],"row_count":1}']:
        with pytest.raises(export_codec.ExportError):
            export_codec.convert(bad,"csv")
    with pytest.raises(export_codec.ExportError):
        export_codec.parquet_bytes(["a","a"],[[1,2]])


def test_privacy_preview_disabled_by_default(monkeypatch):
    monkeypatch.setenv("MORPHY_JOBS_ENABLED","1")
    monkeypatch.setenv("MORPHY_RESULTS_ENABLED","1")
    monkeypatch.delenv("MORPHY_RESULT_PREVIEW_STAGING",raising=False)
    monkeypatch.delenv("MORPHY_RELEASE_REVIEW_STAGING",raising=False)
    monkeypatch.delenv("MORPHY_RELEASE_DRY_RUN_STAGING",raising=False)
    with TestClient(app) as client:
        assert client.get(f"/api/v2/jobs/{uuid4()}/privacy-preview",params={"org_id":str(uuid4())}).status_code==503
        assert client.get(f"/api/v2/jobs/{uuid4()}/release-review",params={"org_id":str(uuid4())}).status_code==503
        assert client.post(f"/api/v2/jobs/{uuid4()}/release-review/dry-run",params={"org_id":str(uuid4())},
                           json={"expected_revision":1}).status_code==503


def test_results_disabled(monkeypatch):
    monkeypatch.setenv("MORPHY_JOBS_ENABLED","1")
    monkeypatch.delenv("MORPHY_RESULTS_ENABLED",raising=False)
    with TestClient(app) as client:
        assert client.get(f"/api/v2/jobs/{uuid4()}/results",params={"org_id":str(uuid4())}).status_code==503


@pytest.mark.skipif(not os.getenv("MORPHY_INTEGRATION_DSN"),reason="Disposable PostgreSQL required")
def test_live_result_and_exports(monkeypatch,tmp_path):
    # Actual storage reader when present. The test-only AES-GCM reader lets this
    # independent API PR test the DB integration before the storage PR merges.
    try:
        from app.engine.results import store as store_module
    except ImportError:
        store_module=None
    dsn=os.environ["MORPHY_INTEGRATION_DSN"]
    actor,outsider,reviewer=uuid4(),uuid4(),uuid4()
    cfg=SimpleNamespace(control_dsn=dsn,encryption_key=b"j"*32,target_hosts=frozenset())
    key=b"r"*32
    async def setup():
        conn=await asyncpg.connect(dsn)
        try:
            assert await conn.fetchval("SELECT relrowsecurity FROM pg_class WHERE oid='morphy_private.result_privacy_receipts'::regclass")
            for role in ('anon','authenticated','service_role'):
                if await conn.fetchval("SELECT EXISTS(SELECT 1 FROM pg_roles WHERE rolname=$1)",role):
                    for privilege in ('SELECT','INSERT','UPDATE','DELETE'):
                        assert not await conn.fetchval("SELECT has_table_privilege($1::name,'morphy_private.result_privacy_receipts',$2::text)",role,privilege)
            assert await conn.fetchval("SELECT relrowsecurity FROM pg_class WHERE oid='morphy_private.privacy_release_reviews'::regclass")
            for client_role in ('anon','authenticated','service_role'):
                if await conn.fetchval("SELECT EXISTS(SELECT 1 FROM pg_roles WHERE rolname=$1)",client_role):
                    for privilege in ('SELECT','INSERT','UPDATE','DELETE'):
                        assert not await conn.fetchval("SELECT has_table_privilege($1::name,'morphy_private.privacy_release_reviews',$2::text)",client_role,privilege)
            assert await conn.fetchval("SELECT relrowsecurity FROM pg_class WHERE oid='morphy_private.release_review_attestations'::regclass")
            for client_role in ('anon','authenticated','service_role'):
                if await conn.fetchval("SELECT EXISTS(SELECT 1 FROM pg_roles WHERE rolname=$1)",client_role):
                    for privilege in ('SELECT','INSERT','UPDATE','DELETE'):
                        assert not await conn.fetchval("SELECT has_table_privilege($1::name,'morphy_private.release_review_attestations',$2::text)",client_role,privilege)
            assert await conn.fetchval("SELECT relrowsecurity FROM pg_class WHERE oid='morphy_private.privacy_release_gate_attempts'::regclass")
            for client_role in ('anon','authenticated','service_role'):
                if await conn.fetchval("SELECT EXISTS(SELECT 1 FROM pg_roles WHERE rolname=$1)",client_role):
                    for privilege in ('SELECT','INSERT','UPDATE','DELETE'):
                        assert not await conn.fetchval("SELECT has_table_privilege($1::name,'morphy_private.privacy_release_gate_attempts',$2::text)",client_role,privilege)
            assert await conn.fetchval("SELECT relrowsecurity FROM pg_class WHERE oid='morphy_private.privacy_dry_run_exposure_latch'::regclass")
            for client_role in ('anon','authenticated','service_role'):
                if await conn.fetchval("SELECT EXISTS(SELECT 1 FROM pg_roles WHERE rolname=$1)",client_role):
                    for privilege in ('SELECT','INSERT','UPDATE','DELETE'):
                        assert not await conn.fetchval("SELECT has_table_privilege($1::name,'morphy_private.privacy_dry_run_exposure_latch',$2::text)",client_role,privilege)
            async with conn.transaction():
                for user in (actor,outsider,reviewer):
                    await conn.execute("INSERT INTO auth.users(id) VALUES($1)",user)
                    await conn.execute("INSERT INTO public.profiles(id,username,display_name) VALUES($1,$2,'Result fixture')",
                                       user,"res_"+user.hex[:16])
                await conn.execute("SELECT set_config('request.jwt.claim.sub',$1,true)",str(actor))
                org=await conn.fetchval("SELECT public.create_workspace('Result fixture')")
                db=await conn.fetchval("SELECT public.register_database($1,'CSV fixture','sqlite')",org)
                role=await conn.fetchval("SELECT role_id FROM public.memberships WHERE org_id=$1 AND user_id=$2",org,actor)
                await conn.execute("INSERT INTO public.memberships(org_id,user_id,role_id) VALUES($1,$2,$3)",org,reviewer,role)
                await conn.execute("SELECT public.save_permission($1,$2,$3,NULL,'QUERY_ONLY',$4::jsonb,'[]')",org,db,role,'{"records":["name","amount"]}')
                await conn.execute("INSERT INTO morphy_private.connection_secrets VALUES($1,$2,'csv-v1')",
                    db,encrypt_uri("name,amount\n"+"=1+1,20\n"*5,cfg.encryption_key,db))
                return org,db,role
        finally: await conn.close()
    org,db,role=asyncio.run(setup())
    async def execute(sql,*args):
        conn=await asyncpg.connect(dsn)
        try: return await conn.execute(sql,*args)
        finally: await conn.close()
    async def publish(jid):
        conn=await asyncpg.connect(dsn)
        worker=uuid4()
        try:
            j=await conn.fetchrow("SELECT * FROM morphy_private.claim_query_job($1)",worker)
            assert j["id"]==jid
            # Synthetic fixture (not a worker write test): exact storage wire
            # format, including authenticated nonce/cipher/tag and metadata.
            obj=f"results/{uuid4()}.enc"
            payload=json.dumps({"columns":["name","amount"],"rows":[["=1+1",20]]*5,"row_count":5}).encode()
            nonce=os.urandom(12)
            aad=result_api.result_aad({"org_id":org,"id":jid,"object_key":obj,"manifest_epoch":j["lease_epoch"]})
            blob=nonce+AESGCM(key).encrypt(nonce,payload,aad)
            art=SimpleNamespace(plaintext_sha256=hashlib.sha256(payload).hexdigest(),
                ciphertext_sha256=hashlib.sha256(blob).hexdigest(),
                plaintext_bytes=len(payload),ciphertext_bytes=len(blob),
                content_type="application/json",key_version="aesgcm-v1",
                expires_at=datetime.now(timezone.utc)+timedelta(hours=1))
            path=tmp_path/obj
            path.parent.mkdir(exist_ok=True)
            path.write_bytes(blob)
            meta=vars(art).copy();meta["expires_at"]=art.expires_at.isoformat()
            path.with_suffix(".meta.json").write_text(json.dumps(meta),encoding="utf-8")
            assert await conn.fetchval("SELECT morphy_private.publish_query_result($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11)",
                jid,worker,j["lease_epoch"],obj,art.plaintext_sha256,art.ciphertext_sha256,
                art.plaintext_bytes,art.ciphertext_bytes,art.content_type,art.key_version,art.expires_at)
            return obj
        finally: await conn.close()
    monkeypatch.setenv("MORPHY_JOBS_ENABLED","1")
    monkeypatch.setenv("MORPHY_RESULTS_ENABLED","1")
    monkeypatch.setenv("MORPHY_RESULT_PREVIEW_STAGING","1")
    monkeypatch.setenv("MORPHY_RELEASE_REVIEW_STAGING","1")
    monkeypatch.setenv("MORPHY_RELEASE_ATTESTATION_STAGING","1")
    monkeypatch.setenv("MORPHY_RELEASE_DRY_RUN_STAGING","1")
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    reviewer_key=Ed25519PrivateKey.generate()
    proposer_key=Ed25519PrivateKey.generate()
    monkeypatch.setenv("MORPHY_RELEASE_REVIEWER_KEYS",json.dumps({
        f"{org}:{reviewer}":base64.b64encode(reviewer_key.public_key().public_bytes_raw()).decode(),
        f"{org}:{actor}":base64.b64encode(proposer_key.public_key().public_bytes_raw()).decode(),
    }))
    monkeypatch.setenv("MORPHY_RESULT_ROOT",str(tmp_path))
    monkeypatch.setenv("MORPHY_RESULT_KEY",base64.urlsafe_b64encode(key).decode())
    if store_module is None:
        class FixtureReader:
            async def get_decrypted(self,object_key,*,expected_plaintext_sha256,expected_ciphertext_sha256,key_version,aad):
                blob=(tmp_path/object_key).read_bytes()
                assert hashlib.sha256(blob).hexdigest()==expected_ciphertext_sha256
                assert key_version=="aesgcm-v1"
                data=AESGCM(key).decrypt(blob[:12],blob[12:],aad)
                assert hashlib.sha256(data).hexdigest()==expected_plaintext_sha256
                return data
        monkeypatch.setattr(result_api,"storage",FixtureReader)
    monkeypatch.delenv("VERCEL",raising=False)
    current=[actor]
    previous=dict(app.dependency_overrides)
    app.dependency_overrides[api.settings]=lambda:cfg
    app.dependency_overrides[api.identity]=lambda:current[0]
    params={"org_id":str(org)}
    obj=None
    try:
        with TestClient(app) as client:
            r=client.post("/api/v2/jobs",headers={"Idempotency-Key":"result-fixture"},json={
                "org_id":str(org),"database_id":str(db),"sql":"SELECT name,amount FROM records"})
            assert r.status_code==202,r.text
            jid=UUID(r.json()["id"])
            route=f"/api/v2/jobs/{jid}/results"
            assert client.get(route,params=params).status_code==404
            obj=asyncio.run(publish(jid))
            r=client.get(route,params=params)
            assert r.status_code==200,r.text
            assert r.json()["rows"]==[["=1+1",20]]*5
            assert "no-store" in r.headers["cache-control"]
            from app.engine import privacy_assessment
            original_assess=privacy_assessment.assess_query
            assessments=[]
            def capture_assessment(compiled,schema,**kwargs):
                report=original_assess(compiled,schema,**kwargs)
                assessments.append((compiled,report))
                return report
            monkeypatch.setattr(privacy_assessment,"assess_query",capture_assessment)
            preview=f"/api/v2/jobs/{jid}/privacy-preview"
            safe=client.get(preview,params=params)
            assert len(assessments)==1
            assert "governed" in assessments[0][0]
            assert len(assessments[0][1].columns)==2
            assert safe.status_code==200,safe.text
            assert safe.json()=={"status":"withheld","columns":[],"rows":[]}
            assert safe.headers["x-morphy-privacy-sha256"]==hashlib.sha256(safe.content).hexdigest()
            assert "no-store" in safe.headers["cache-control"]
            receipt_id=safe.headers["x-morphy-privacy-receipt-id"]
            receipt_route=f"/api/v2/jobs/{jid}/privacy-receipts/{receipt_id}"
            receipt=client.get(receipt_route,params=params)
            assert receipt.status_code==200,receipt.text
            assert receipt.json()["response_sha256"]==hashlib.sha256(safe.content).hexdigest()
            assert receipt.json()["event"]=="preview_prepared" and receipt.json()["disposition"]=="withheld"
            assert "no-store" in receipt.headers["cache-control"]
            review=f"/api/v2/jobs/{jid}/release-review"
            proposal={"expected_revision":0,"output_positions":[1],"request_row_cardinality":True}
            assert client.get(review,params=params).json()["status"]=="not_configured"
            assert client.put(review,params=params,json={**proposal,"output_positions":[0]}).status_code==422
            assert client.put(review,params=params,json={**proposal,"output_positions":[True]}).status_code==422
            proposed=client.put(review,params=params,json=proposal)
            assert proposed.status_code==200,proposed.text
            assert proposed.json()=={"status":"proposed","revision":1,"release_enabled":False,
                                     "requires_independent_approval":True}
            assert client.put(review,params=params,json=proposal).status_code==409
            dry_run=review+"/dry-run"
            assert client.post(dry_run,params=params,json={"expected_revision":1}).status_code==404
            assert client.get(preview,params=params).content==safe.content
            current[0]=outsider
            assert client.get(review,params=params).status_code==404
            assert client.put(review,params=params,json=proposal).status_code==404
            assert client.post(review+"/revoke",params=params,json={"expected_revision":1}).status_code==404
            current[0]=actor
            assert client.post(review+"/challenge",params=params).status_code==404
            current[0]=outsider
            assert client.post(review+"/challenge",params=params).status_code==404
            current[0]=reviewer
            assert client.get(route,params=params).status_code==404
            challenge=client.post(review+"/challenge",params=params)
            assert challenge.status_code==200,challenge.text
            token=challenge.json()["challenge"]
            raw=base64.b64decode(token)
            assert json.loads(raw)["reviewer_id"]==str(reviewer)
            assert json.loads(raw)["release_enabled"] is False
            proof={"challenge":token,"signature":base64.b64encode(reviewer_key.sign(raw)).decode()}
            bad={**proof,"signature":base64.b64encode(b"x"*64).decode()}
            assert client.post(review+"/attest",params=params,json=bad).status_code==422
            attested=client.post(review+"/attest",params=params,json=proof)
            assert attested.status_code==200,attested.text
            assert attested.json()=={"status":"attested","revision":1,"release_enabled":False}
            assert client.post(review+"/attest",params=params,json=proof).status_code==409
            assert client.post(dry_run,params=params,json={"expected_revision":1}).status_code==404
            current[0]=actor
            # The actual signed review is not a release grant. The dry run
            # independently rechecks the current key, authorization and bytes.
            key_registry=os.environ["MORPHY_RELEASE_REVIEWER_KEYS"]
            monkeypatch.setenv("MORPHY_RELEASE_REVIEWER_KEYS","{}")
            assert client.post(dry_run,params=params,json={"expected_revision":1}).status_code==404
            monkeypatch.setenv("MORPHY_RELEASE_REVIEWER_KEYS",key_registry)
            evaluated=client.post(dry_run,params=params,json={"expected_revision":1})
            assert evaluated.status_code==200,evaluated.text
            assert evaluated.json()=={"status":"dry_run_passed","revision":1,"release_enabled":False}
            assert client.post(dry_run,params=params,json={"expected_revision":1}).status_code==409
            # Retention/deletion of an attempt must not reset the workspace latch.
            asyncio.run(execute("DELETE FROM morphy_private.privacy_release_gate_attempts WHERE job_id=$1",jid))
            assert client.get(preview,params=params).content==safe.content
            revoked=client.post(review+"/revoke",params=params,json={"expected_revision":1})
            assert revoked.status_code==200,revoked.text
            assert revoked.json()["status"]=="revoked" and revoked.json()["revision"]==2
            assert client.put(review,params=params,json={**proposal,"expected_revision":1}).status_code==409
            assert client.post(dry_run,params=params,json={"expected_revision":1}).status_code==404
            current[0]=reviewer
            assert client.post(review+"/attest",params=params,json=proof).status_code==404
            current[0]=actor
            again=client.put(review,params=params,json={**proposal,"expected_revision":2})
            assert again.status_code==200,again.text
            assert again.json()["revision"]==3
            current[0]=reviewer
            assert client.post(review+"/attest",params=params,json=proof).status_code==422
            fresh=client.post(review+"/challenge",params=params)
            assert fresh.status_code==200,fresh.text
            token2=fresh.json()["challenge"]
            proof2={"challenge":token2,"signature":base64.b64encode(reviewer_key.sign(base64.b64decode(token2))).decode()}
            assert client.post(review+"/attest",params=params,json=proof2).status_code==200
            current[0]=actor
            denied=client.post(dry_run,params=params,json={"expected_revision":3})
            assert denied.status_code==200,denied.text
            assert denied.json()=={"status":"withheld","revision":3,"release_enabled":False}
            assert client.get(preview,params=params).headers["x-morphy-privacy-receipt-id"]==receipt_id
            assert client.get(receipt_route,params={"org_id":str(uuid4())}).status_code==404
            assert client.get(f"/api/v2/jobs/{jid}/privacy-receipts/{uuid4()}",params=params).status_code==404
            assert client.get(preview,params={"org_id":str(uuid4())}).status_code==404
            assert client.get(route,params={"org_id":str(uuid4())}).status_code==404
            request={"org_id":str(org),"job_id":str(jid),"format":"csv"}
            r=client.post("/api/v2/exports",json=request)
            assert r.status_code==201,r.text
            eid=r.json()["id"]
            assert obj not in r.text
            assert client.post("/api/v2/exports",json=request).json()["id"]==eid
            download=f"/api/v2/exports/{eid}/download"
            r=client.get(download,params=params)
            assert r.status_code==200,r.text
            assert list(csv.reader(io.StringIO(r.text)))==[["name","amount"]]+[["'=1+1","20"]]*5
            p=client.post("/api/v2/exports",json={**request,"format":"parquet"})
            assert p.status_code==201,p.text
            p=client.get(f"/api/v2/exports/{p.json()['id']}/download",params=params)
            assert p.status_code==200,p.text
            import pyarrow.parquet as pq
            assert pq.read_table(io.BytesIO(p.content)).to_pydict()=={"name":["=1+1"]*5,"amount":[20]*5}
            current[0]=outsider
            assert client.get(receipt_route,params=params).status_code==404
            assert client.get(preview,params=params).status_code==404
            assert client.get(route,params=params).status_code==404
            assert client.get(download,params=params).status_code==404
            assert client.post("/api/v2/exports",json=request).status_code==404
            current[0]=actor
            artifact=tmp_path/obj
            original=artifact.read_bytes()
            artifact.write_bytes(original[:-1]+bytes([original[-1]^1]))
            assert client.get(route,params=params).status_code==502
            assert client.get(preview,params=params).status_code==502
            artifact.write_bytes(original)
            # Revoke after the artifact has been decrypted, before final authorization.
            original_checked=result_api.checked_bytes
            async def revoke_after_read(row):
                data=await original_checked(row)
                await execute("DELETE FROM public.database_permissions WHERE database_id=$1",db)
                return data
            monkeypatch.setattr(result_api,"checked_bytes",revoke_after_read)
            assert client.get(preview,params=params).status_code==404
            assert client.get(download,params=params).status_code==404
            assert client.get(route,params=params).status_code==404
            monkeypatch.setattr(result_api,"checked_bytes",original_checked)
            # Restore the exact policy; move manifest dates to simulate expiry.
            awaitable=execute("INSERT INTO public.database_permissions(org_id,database_id,role_id,mode,table_columns,row_rules) VALUES($1,$2,$3,'QUERY_ONLY',$4::jsonb,'[]')",org,db,role,'{"records":["name","amount"]}')
            asyncio.run(awaitable)
            asyncio.run(execute("UPDATE morphy_private.result_manifests SET created_at=clock_timestamp()-interval '2 hours',expires_at=clock_timestamp()-interval '1 hour' WHERE job_id=$1",jid))
            assert client.get(route,params=params).status_code==404
            assert client.get(preview,params=params).status_code==404
            assert client.get(receipt_route,params=params).status_code==404
            assert client.get(download,params=params).status_code==404
    finally:
        app.dependency_overrides.clear();app.dependency_overrides.update(previous)
        asyncio.run(execute("DELETE FROM public.organizations WHERE id=$1",org))
        if obj:
            async def remove_fixture_ticket():
                conn=await asyncpg.connect(dsn)
                try:
                    if await conn.fetchval("SELECT to_regclass('morphy_private.result_cleanup_queue') IS NOT NULL"):
                        await conn.execute("DELETE FROM morphy_private.result_cleanup_queue WHERE object_key=$1",obj)
                finally: await conn.close()
            asyncio.run(remove_fixture_ticket())
        asyncio.run(execute("DELETE FROM auth.users WHERE id=ANY($1::uuid[])",[actor,outsider,reviewer]))




@pytest.mark.skipif(not os.getenv("MORPHY_INTEGRATION_DSN"),reason="requires disposable PostgreSQL")
def test_live_exposure_latch_atomic_and_rollback():
    from app.engine.privacy_exposure_latch import consume_evaluation

    async def scenario():
        dsn=os.environ["MORPHY_INTEGRATION_DSN"]
        actor=uuid4()
        setup=await asyncpg.connect(dsn)
        orgs=[]
        try:
            async with setup.transaction():
                await setup.execute("INSERT INTO auth.users(id) VALUES($1)",actor)
                await setup.execute("INSERT INTO public.profiles(id,username,display_name) VALUES($1,$2,'Latch fixture')",
                                    actor,"latch_"+actor.hex[:16])
                await setup.execute("SELECT set_config('request.jwt.claim.sub',$1,true)",str(actor))
                for name in ("Latch concurrency fixture","Latch rollback fixture"):
                    orgs.append(await setup.fetchval("SELECT public.create_workspace($1)",name))

            async def contender():
                conn=await asyncpg.connect(dsn)
                try:
                    async with conn.transaction():
                        await conn.fetchval("SELECT id FROM public.organizations WHERE id=$1 FOR UPDATE",orgs[0])
                        return await consume_evaluation(conn,orgs[0],"dry_run_passed")
                finally:
                    await conn.close()

            outcomes=await asyncio.gather(*(contender() for _ in range(8)))
            assert outcomes.count("dry_run_passed")==1
            assert outcomes.count("withheld")==7
            transaction=setup.transaction()
            await transaction.start()
            try:
                await setup.fetchval("SELECT id FROM public.organizations WHERE id=$1 FOR UPDATE",orgs[1])
                assert await consume_evaluation(setup,orgs[1],"withheld")=="withheld"
            finally:
                await transaction.rollback()
            async with setup.transaction():
                await setup.fetchval("SELECT id FROM public.organizations WHERE id=$1 FOR UPDATE",orgs[1])
                assert await consume_evaluation(setup,orgs[1],"dry_run_passed")=="dry_run_passed"
        finally:
            if orgs:
                await setup.execute("DELETE FROM public.organizations WHERE id=ANY($1::uuid[])",orgs)
            await setup.execute("DELETE FROM auth.users WHERE id=$1",actor)
            await setup.close()

    asyncio.run(scenario())
