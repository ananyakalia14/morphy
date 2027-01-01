"""Disposable staging-only provider configuration; no provider network calls."""
import asyncio
from dataclasses import replace
import os
from types import SimpleNamespace
from uuid import uuid4

import asyncpg
import httpx
import pytest

from app.main import app
from app.engine import api,provider_settings
from app.engine.privacy_egress import prepare_egress
from app.engine.provider_settings import KEY_VERSION,open_key,seal_key


def test_key_bound_to_workspace_provider_and_model():
    master=os.urandom(32)
    org=uuid4()
    sealed=seal_key(master,org,"groq","openai/gpt-oss-20b",None,"fixture-key")
    assert open_key(master,org,"groq","openai/gpt-oss-20b",None,sealed,KEY_VERSION)=="fixture-key"
    assert b"fixture-key" not in sealed
    for candidate,model in [(uuid4(),"openai/gpt-oss-20b"),(org,"changed")]:
        with pytest.raises(ValueError):
            open_key(master,candidate,"groq",model,None,sealed,KEY_VERSION)


@pytest.mark.skipif(not os.getenv("MORPHY_INTEGRATION_DSN"),reason="Disposable migrated control database required")
def test_workspace_admin_byok_storage_and_removal(monkeypatch):
    monkeypatch.delenv("VERCEL",raising=False)
    monkeypatch.setenv("MORPHY_PROVIDER_CONFIG_STAGING","1")
    monkeypatch.setenv("MORPHY_PROVIDER_PROBE_STAGING","1")
    async def scenario():
        actor,outsider=uuid4(),uuid4()
        config=SimpleNamespace(control_dsn=os.environ["MORPHY_INTEGRATION_DSN"],encryption_key=os.urandom(32))
        conn=await asyncpg.connect(config.control_dsn)
        org=None
        old=dict(app.dependency_overrides)
        try:
            async with conn.transaction():
                for member in (actor,outsider):
                    await conn.execute("INSERT INTO auth.users(id) VALUES($1)",member)
                    await conn.execute("INSERT INTO public.profiles(id,username,display_name) VALUES($1,$2,'BYOK fixture')",
                                       member,"byok_"+member.hex[:12])
                await conn.execute("SELECT set_config('request.jwt.claim.sub',$1,true)",str(actor))
                org=await conn.fetchval("SELECT public.create_workspace('BYOK fixture')")
            app.dependency_overrides[api.settings]=lambda:config
            app.dependency_overrides[api.identity]=lambda:actor
            path=f"/api/v2/ai/workspaces/{org}/provider"
            body={"provider":"groq","model":"openai/gpt-oss-20b","api_key":"synthetic-provider-key",
                  "free_account_confirmed":True}
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url="http://fixture") as client:
                assert (await client.get(path)).json()=={"configured":False,"inference_enabled":False}
                result=await client.put(path,json=body)
                assert result.status_code==200 and result.json()["status"]=="STORED_UNVERIFIED"
                assert "synthetic-provider-key" not in result.text
                assert result.json()["inference_enabled"] is False
                encrypted=await conn.fetchval("SELECT encrypted_key FROM morphy_private.workspace_ai_provider WHERE org_id=$1",org)
                assert b"synthetic-provider-key" not in encrypted
                assert open_key(config.encryption_key,org,"groq",body["model"],None,encrypted,KEY_VERSION)==body["api_key"]
                result=await client.put(path,json={**body,"api_key":"rotated-fixture-key"})
                assert result.json()["revision"]==2
                assert (await client.put(path,json={**body,"free_account_confirmed":False})).status_code==422
                assert (await client.put(path,json={**body,"provider":"openrouter","model":"vendor/paid"})).status_code==422
                probes=[]
                class Probe:
                    def __init__(self,sink):
                        self.sink=sink
                    async def complete(self,messages):
                        probes.append(messages)
                        assert messages==[{"role":"user","content":'Return only the JSON object {"ok":true}.'}]
                        prepared=prepare_egress({"model":body["model"],"messages":messages,
                                                "stream":False,"temperature":0,"max_tokens":128})
                        self.sink(replace(prepared.receipt,status="dispatch_attempted"))
                        self.sink(replace(prepared.receipt,status="http_response_received"))
                        return '{"ok":true}'
                def factory(provider,model,key,account_id,*,max_tokens,receipt_sink):
                    assert (provider,model,key,account_id,max_tokens)==("groq",body["model"],"rotated-fixture-key",None,128)
                    return Probe(receipt_sink)
                monkeypatch.setattr(provider_settings,"explicit_benchmark_provider",factory)
                probe_path=path+"/probe"
                assert (await client.post(probe_path,json={"free_account_confirmed":False})).status_code==422
                probed=await client.post(probe_path,json={"free_account_confirmed":True})
                assert probed.status_code==200,probed.text
                assert probed.json()["probe_status"]=="RESPONDED" and probed.json()["inference_enabled"] is False
                assert "rotated-fixture-key" not in probed.text and len(probes)==1
                receipt=probed.json()["privacy_receipt"]
                assert receipt["status"]=="http_response_received" and len(receipt["payload_sha256"])==64
                class ChangedProbe(Probe):
                    async def complete(self,messages):
                        answer=await super().complete(messages)
                        await conn.execute("UPDATE morphy_private.workspace_ai_provider SET revision=revision+1 WHERE org_id=$1",org)
                        return answer
                monkeypatch.setattr(provider_settings,"explicit_benchmark_provider",lambda *args,**kwargs:ChangedProbe(kwargs["receipt_sink"]))
                assert (await client.post(probe_path,json={"free_account_confirmed":True})).status_code==409
                app.dependency_overrides[api.identity]=lambda:outsider
                assert (await client.post(probe_path,json={"free_account_confirmed":True})).status_code==404
                assert len(probes)==2
                for method in ("GET","PUT","DELETE"):
                    denied=await client.request(method,path,**({"json":body} if method=="PUT" else {}))
                    assert denied.status_code==404
                app.dependency_overrides[api.identity]=lambda:actor
                for provider,model in (("gemini","gemini-2.5-flash-lite"),("nvidia","nvidia/nemotron-3.5-lightning-30b-a3b")):
                    configured=await client.put(path,json={**body,"provider":provider,"model":model})
                    assert configured.status_code==200,configured.text
                    assert configured.json()["provider"]==provider
                monkeypatch.delenv("MORPHY_PROVIDER_PROBE_STAGING",raising=False)
                assert (await client.post(probe_path,json={"free_account_confirmed":True})).status_code==503
                assert (await client.delete(path)).json()=={"configured":False,"inference_enabled":False}
                assert not await conn.fetchval("SELECT 1 FROM morphy_private.workspace_ai_provider WHERE org_id=$1",org)
                monkeypatch.delenv("MORPHY_PROVIDER_CONFIG_STAGING",raising=False)
                assert (await client.get(path)).status_code==503
            assert not await conn.fetchval("SELECT has_table_privilege('authenticated','morphy_private.workspace_ai_provider','SELECT')")
        finally:
            app.dependency_overrides.clear()
            app.dependency_overrides.update(old)
            if org:
                await conn.execute("DELETE FROM public.organizations WHERE id=$1",org)
            await conn.execute("DELETE FROM auth.users WHERE id=ANY($1::uuid[])",[actor,outsider])
            await conn.close()
    asyncio.run(scenario())

@pytest.mark.skipif(not os.getenv("MORPHY_INTEGRATION_DSN"),reason="Disposable migrated control database required")
def test_synthetic_model_evaluations_for_all_providers(monkeypatch):
    from app.engine import provider_evaluation as evaluation,provider_evaluation_api as eval_api
    import json

    monkeypatch.delenv("VERCEL",raising=False)
    for flag in ("MORPHY_PROVIDER_CONFIG_STAGING","MORPHY_PROVIDER_PROBE_STAGING","MORPHY_PROVIDER_EVALUATION_STAGING"):
        monkeypatch.setenv(flag,"1")

    async def scenario():
        actor,outsider=uuid4(),uuid4()
        config=SimpleNamespace(control_dsn=os.environ["MORPHY_INTEGRATION_DSN"],encryption_key=os.urandom(32))
        conn=await asyncpg.connect(config.control_dsn)
        org=None
        previous=dict(app.dependency_overrides)
        calls=[]
        selected={}
        mode=["normal"]

        class FakeProvider:
            def __init__(self,model,sink):
                self.model,self.sink=model,sink
            async def complete(self,messages):
                matching=[case for case in evaluation.QUESTIONS if messages==evaluation.messages(case)]
                assert len(matching)==1
                case=matching[0]
                calls.append(case)
                prepared=prepare_egress({"model":self.model,"messages":messages,"stream":False,
                                         "temperature":0,"max_tokens":evaluation.MAX_TOKENS})
                self.sink(replace(prepared.receipt,status="dispatch_attempted"))
                self.sink(replace(prepared.receipt,status="http_response_received",
                    payload_sha256="0"*64 if mode[0]=="bad_receipt" else prepared.receipt.payload_sha256))
                if mode[0]=="rotate":
                    await conn.execute("UPDATE morphy_private.workspace_ai_provider SET revision=revision+1 WHERE org_id=$1",org)
                return {"aggregate":json.dumps({"status":"query","sql":"SELECT SUM(amount) FROM orders WHERE status='paid'"}),
                        "join":json.dumps({"status":"query","sql":"SELECT c.region,SUM(o.amount) FROM orders o JOIN customers c ON o.customer_id=c.id WHERE o.status='paid' GROUP BY c.region ORDER BY c.region"}),
                        "refusal":'{"status":"refused"}'}[case]

        def factory(provider,model,key,account_id,*,max_tokens,receipt_sink):
            assert (provider,model,key,account_id)==(selected["provider"],selected["model"],selected["api_key"],selected.get("account_id"))
            assert max_tokens==evaluation.MAX_TOKENS
            return FakeProvider(model,receipt_sink)

        monkeypatch.setattr(eval_api,"explicit_benchmark_provider",factory)
        try:
            async with conn.transaction():
                for member in (actor,outsider):
                    await conn.execute("INSERT INTO auth.users(id) VALUES($1)",member)
                    await conn.execute("INSERT INTO public.profiles(id,username,display_name) VALUES($1,$2,'Evaluation fixture')",
                                       member,"eval_"+member.hex[:12])
                await conn.execute("SELECT set_config('request.jwt.claim.sub',$1,true)",str(actor))
                org=await conn.fetchval("SELECT public.create_workspace('Evaluation fixture')")
            app.dependency_overrides[api.settings]=lambda:config
            app.dependency_overrides[api.identity]=lambda:actor
            path=f"/api/v2/ai/workspaces/{org}/provider"
            route=path+"/evaluations"
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url="http://fixture") as client:
                cases=[("groq","openai/gpt-oss-20b",None,"aggregate"),
                       ("cloudflare","@cf/google/gemma-4-26b-a4b-it","a"*32,"join"),
                       ("openrouter","fixture/model:free",None,"refusal"),
                       ("gemini","gemini-2.5-flash-lite",None,"aggregate"),
                       ("nvidia","nvidia/nemotron-3.5-lightning-30b-a3b",None,"join")]
                for provider,model,account,case in cases:
                    selected.clear()
                    selected.update(provider=provider,model=model,api_key="synthetic-evaluation-key",
                                    free_account_confirmed=True)
                    if account:
                        selected["account_id"]=account
                    saved=await client.put(path,json=selected)
                    assert saved.status_code==200,saved.text
                    result=await client.post(route,json={"case_id":case,"free_account_confirmed":True})
                    assert result.status_code==201,result.text
                    data=result.json()
                    assert data["provider"]==provider and data["case_id"]==case and data["outcome"]=="passed"
                    assert data["inference_enabled"] is False and data["synthetic_only"] is True
                    assert not any(v in result.text for v in ("synthetic-evaluation-key","SELECT","payload_sha256"))
                assert len(calls)==5
                assert (await client.post(route,json={"case_id":"aggregate","free_account_confirmed":False})).status_code==422
                assert (await client.post(route,json={"case_id":"aggregate","free_account_confirmed":True,
                                                       "question":"private customer"})).status_code==422
                assert len(calls)==5
                mode[0]="bad_receipt"
                assert (await client.post(route,json={"case_id":"aggregate","free_account_confirmed":True})).status_code==503
                # Six requests consume the generation minute bucket. Move only
                # this disposable fixture counter into the prior minute to exercise rotation.
                await conn.execute("UPDATE morphy_private.api_quota_counters SET minute_start=clock_timestamp()-interval '2 minutes' WHERE org_id=$1 AND operation='generate'",org)
                mode[0]="rotate"
                assert (await client.post(route,json={"case_id":"aggregate","free_account_confirmed":True})).status_code==409
                await conn.execute("UPDATE morphy_private.api_quota_counters SET day_count=200 WHERE org_id=$1 AND operation='generate' AND actor_id=$2",org,actor)
                assert (await client.post(route,json={"case_id":"aggregate","free_account_confirmed":True})).status_code==429
                assert len(calls)==7
                history=await client.get(route)
                assert history.status_code==200,history.text
                assert len(history.json()["evaluations"])==5
                assert not any(v in history.text for v in ("synthetic-evaluation-key","SELECT","payload_sha256"))
                app.dependency_overrides[api.identity]=lambda:outsider
                assert (await client.get(route)).status_code==404
                assert (await client.post(route,json={"case_id":"aggregate","free_account_confirmed":True})).status_code==404
                app.dependency_overrides[api.identity]=lambda:actor
                monkeypatch.delenv("MORPHY_PROVIDER_EVALUATION_STAGING",raising=False)
                assert (await client.get(route)).status_code==503
            assert not await conn.fetchval("SELECT has_table_privilege('authenticated','morphy_private.workspace_ai_evaluations','SELECT')")
        finally:
            app.dependency_overrides.clear();app.dependency_overrides.update(previous)
            if org:
                await conn.execute("DELETE FROM public.organizations WHERE id=$1",org)
            await conn.execute("DELETE FROM auth.users WHERE id=ANY($1::uuid[])",[actor,outsider])
            await conn.close()
    asyncio.run(scenario())
