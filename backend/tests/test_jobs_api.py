"""V2 HTTP and reauthorization regression, with optional disposable PostgreSQL."""
import asyncio
import os
from types import SimpleNamespace
from uuid import uuid4

import asyncpg
import pytest
from cryptography.exceptions import InvalidTag
from fastapi.testclient import TestClient

from app.main import app
from app.engine import api, job_auth
from app.engine.security import encrypt_uri


def test_envelope_and_hash_domains():
    key=b"x"*32
    org, source, actor=uuid4(),uuid4(),uuid4()
    payload={"sql":"select private_literal", "credential_hash":"x"}
    encrypted=job_auth.seal(key,org,source,actor,payload)
    assert b"private_literal" not in encrypted
    assert job_auth.unseal(key,org,source,actor,encrypted)==payload
    with pytest.raises(InvalidTag):
        job_auth.unseal(key,org,source,uuid4(),encrypted)
    assert job_auth.keyed(key,b"request","same") != job_auth.keyed(key,b"idempotency","same")
    p={"mode":"QUERY_ONLY","table_columns":{"records":["a","b"]},"row_rules":[]}
    assert job_auth.policy_digest(p)==job_auth.policy_digest({**p,"table_columns":{"records":["b","a"]}})


def test_mcp_validation_disabled_by_default(monkeypatch):
    monkeypatch.setenv("MORPHY_JOBS_ENABLED","1")
    monkeypatch.delenv("MORPHY_MCP_VALIDATION_STAGING",raising=False)
    monkeypatch.delenv("MORPHY_MCP_DISCOVERY_STAGING",raising=False)
    with TestClient(app) as client:
        assert client.post("/api/v2/mcp/validate-query",json={"org_id":str(uuid4()),"database_id":str(uuid4()),"sql":"SELECT 1"}).status_code==503
        assert client.post("/api/v2/mcp/discover-sources",json={"org_id":str(uuid4()),"source_ids":[str(uuid4())]}).status_code==503


def test_job_feature_off_by_default(monkeypatch):
    monkeypatch.delenv("MORPHY_JOBS_ENABLED",raising=False)
    with TestClient(app) as client:
        assert client.get("/api/v2/jobs",params={"org_id":str(uuid4())}).status_code==503


@pytest.mark.skipif(not os.getenv("MORPHY_INTEGRATION_DSN"),reason="Disposable PostgreSQL required")
def test_live_job_api(monkeypatch):
    dsn=os.environ["MORPHY_INTEGRATION_DSN"]
    actor, outsider=uuid4(),uuid4()
    cfg=SimpleNamespace(control_dsn=dsn,encryption_key=b"j"*32,target_hosts=frozenset())
    async def setup():
        conn=await asyncpg.connect(dsn)
        try:
            async with conn.transaction():
                for user in (actor,outsider):
                    await conn.execute("INSERT INTO auth.users(id) VALUES($1)",user)
                    await conn.execute("INSERT INTO public.profiles(id,username,display_name) VALUES($1,$2,'Job API fixture')",
                                       user,"job_"+user.hex[:16])
                await conn.execute("SELECT set_config('request.jwt.claim.sub',$1,true)",str(actor))
                org=await conn.fetchval("SELECT public.create_workspace('Job API fixture')")
                db=await conn.fetchval("SELECT public.register_database($1,'CSV fixture','sqlite')",org)
                role=await conn.fetchval("SELECT role_id FROM public.memberships WHERE org_id=$1 AND user_id=$2",org,actor)
                await conn.execute("SELECT public.save_permission($1,$2,$3,NULL,'QUERY_ONLY',$4::jsonb,'[]')",
                                   org,db,role,'{"records":["region","amount"]}')
                await conn.execute("INSERT INTO morphy_private.connection_secrets VALUES($1,$2,'csv-v1')",
                    db,encrypt_uri("region,amount,private_note\nAPAC,20,hidden\n",cfg.encryption_key,db))
                return org,db,role
        finally: await conn.close()
    org,db,role=asyncio.run(setup())
    async def cleanup():
        conn=await asyncpg.connect(dsn)
        try:
            await conn.execute("DELETE FROM public.organizations WHERE id=$1",org)
            await conn.execute("DELETE FROM auth.users WHERE id=ANY($1::uuid[])",[actor,outsider])
        finally: await conn.close()
    async def get_record(job_id):
        conn=await asyncpg.connect(dsn)
        try:
            row=await conn.fetchrow("SELECT * FROM morphy_private.query_jobs WHERE id=$1",job_id)
            return SimpleNamespace(**dict(row))
        finally: await conn.close()
    async def revoke():
        conn=await asyncpg.connect(dsn)
        try:
            await conn.execute("DELETE FROM public.database_permissions WHERE database_id=$1",db)
        finally: await conn.close()
    monkeypatch.setenv("MORPHY_JOBS_ENABLED","1")
    monkeypatch.setenv("MORPHY_MCP_VALIDATION_STAGING","1")
    monkeypatch.setenv("MORPHY_MCP_DISCOVERY_STAGING","1")
    monkeypatch.delenv("VERCEL",raising=False)
    current=[actor]
    previous=dict(app.dependency_overrides)
    app.dependency_overrides[api.settings]=lambda:cfg
    app.dependency_overrides[api.identity]=lambda:current[0]
    request={"org_id":str(org),"database_id":str(db),"sql":"SELECT amount FROM records"}
    headers={"Idempotency-Key":"synthetic-job-1"}
    try:
        with TestClient(app) as client:
            validate="/api/v2/mcp/validate-query"
            discover="/api/v2/mcp/discover-sources"
            search="/api/v2/mcp/search-schema"
            candidates={"org_id":str(org),"source_ids":[str(db),str(uuid4())]}
            result=client.post(discover,json=candidates)
            assert result.status_code==200,result.text
            assert result.json()=={"org_id":str(org),"sources":[{"source_id":str(db),"dialect":"sqlite"}]}
            assert "no-store" in result.headers["cache-control"]
            assert client.post(discover,json={**candidates,"org_id":str(uuid4())}).json()["sources"]==[]
            assert client.post(discover,json={**candidates,"source_ids":[str(db),str(db)]}).status_code==422
            search_body={"org_id":str(org),"database_id":str(db),"term":"amount"}
            searched=client.post(search,json=search_body)
            assert searched.status_code==200,searched.text
            assert [(m["table"],m["column"]) for m in searched.json()["matches"]]==[("records","amount")]
            assert "hidden" not in searched.text
            assert client.post(search,json={**search_body,"term":"private_note"}).json()["matches"]==[]
            assert client.post(search,json={**search_body,"term":"\u0000"}).status_code==422
            validated=client.post(validate,json=request)
            assert validated.status_code==200,validated.text
            assert validated.json()=={"status":"policy_validated","requires_human_approval":True,"execution_enabled":False}
            assert "no-store" in validated.headers["cache-control"]
            denied=client.post(validate,json={**request,"sql":"SELECT private_note FROM records"})
            assert denied.status_code==422 and "private_note" not in denied.text
            assert client.post(validate,json={**request,"sql":"DELETE FROM records"}).status_code==422
            assert client.post(validate,json={**request,"org_id":str(uuid4())}).status_code==404
            assert client.get("/api/v2/jobs",params={"org_id":str(org)}).json()=={"jobs":[]}
            r=client.post("/api/v2/jobs",json=request,headers=headers)
            assert r.status_code==202,r.text
            body=r.json(); jid=body["id"]
            assert body["state"]=="QUEUED"
            assert not {"request_ciphertext","plan_hash","worker_id","object_key","sql"} & body.keys()
            assert client.post("/api/v2/jobs",json=request,headers=headers).json()["id"]==jid
            assert client.post("/api/v2/jobs",json={**request,"sql":"SELECT region FROM records"},headers=headers).status_code==409
            denied=client.post("/api/v2/jobs",json={**request,"sql":"SELECT private_note FROM records"},
                               headers={"Idempotency-Key":"synthetic-denied"})
            assert denied.status_code==422 and "private_note" not in denied.text
            assert client.get("/api/v2/jobs",params={"org_id":str(org)}).json()["jobs"][0]["id"]==jid
            from uuid import UUID
            job=asyncio.run(get_record(UUID(jid)))
            assert b"SELECT amount" not in job.request_ciphertext
            assert asyncio.run(job_auth.verify_job(cfg,job)).plan_hash==job.plan_hash
            current[0]=outsider
            assert client.post(discover,json=candidates).json()["sources"]==[]
            assert client.post(search,json=search_body).status_code==404
            assert client.post(validate,json=request).status_code==404
            assert client.get(f"/api/v2/jobs/{jid}",params={"org_id":str(org)}).status_code==404
            assert client.post(f"/api/v2/jobs/{jid}/cancel",params={"org_id":str(org)}).status_code==404
            assert client.post("/api/v2/jobs",json=request,headers=headers).status_code==404
            current[0]=actor
            assert client.post(f"/api/v2/jobs/{jid}/cancel",params={"org_id":str(org)}).json()["state"]=="CANCELLED"
            asyncio.run(revoke())
            assert client.post(discover,json=candidates).json()["sources"]==[]
            assert client.post(search,json=search_body).status_code==404
            assert client.post(validate,json=request).status_code==404
            assert client.get(f"/api/v2/jobs/{jid}",params={"org_id":str(org)}).status_code==404
            assert client.get("/api/v2/jobs",params={"org_id":str(org)}).json()=={"jobs":[]}
            from fastapi import HTTPException
            with pytest.raises(HTTPException):
                asyncio.run(job_auth.verify_job(cfg,job))
    finally:
        app.dependency_overrides.clear(); app.dependency_overrides.update(previous)
        asyncio.run(cleanup())

def test_schema_search_filters_secret_like_metadata_and_unpermitted_columns():
    from app.engine.mcp_discovery import find_schema_matches
    schema={"records":{"amount":"text","private_note":"text","person@example.test":"text","bad":"secret=hidden"}}
    policy={"table_columns":{"records":["amount","person@example.test","bad"]}}
    assert find_schema_matches(schema,policy,"records")==[{"table":"records","column":"amount","type":"text"}]
    assert find_schema_matches(schema,policy,"private")==[]
