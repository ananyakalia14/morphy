import asyncio
import json
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest

from app.mcp_server import EngineClient,MCPUnavailable,_origin,build_server,load_client


@pytest.mark.parametrize("url",["https://api.example.com","http://127.0.0.1@evil.test",
                               "http://localhost/path","http://localhost?key=secret"])
def test_no_remote_origin(url):
    with pytest.raises(MCPUnavailable):
        _origin(url)


def test_disabled_by_default(monkeypatch):
    monkeypatch.delenv("MORPHY_MCP_LOCAL_ENABLED",raising=False)
    with pytest.raises(MCPUnavailable):
        load_client()


def test_schema_and_draft_use_actor_token_and_fixed_source(monkeypatch):
    source=uuid4()
    calls=[]
    def handler(req):
        calls.append(req)
        assert req.headers["authorization"]=="Bearer fixture-token"
        assert req.url.host=="127.0.0.1"
        if req.method=="GET":
            assert req.url.path==f"/api/engine/databases/{source}/schema"
            return httpx.Response(200,json={"dialect":"sqlite","tables":{"records":{"amount":"text"}},
                                          "other":"do-not-forward"})
        assert req.url.path==f"/api/engine/databases/{source}/generate"
        assert json.loads(req.content)=={"question":"total amount"}
        return httpx.Response(200,json={"sql":"SELECT SUM(amount) FROM records","requires_execution":True,
                                      "internal":"do-not-forward"})
    orig=httpx.AsyncClient
    monkeypatch.setattr("app.mcp_server.httpx.AsyncClient",
                        lambda **kw:orig(transport=httpx.MockTransport(handler),**kw))
    c=EngineClient("http://localhost:8000","fixture-token",frozenset({source}))
    assert "fixture-token" not in repr(c)
    assert asyncio.run(c.get_schema(str(source)))=={"dialect":"sqlite","tables":{"records":{"amount":"text"}}}
    draft=asyncio.run(c.generate_query(str(source),"total amount"))
    assert draft["requires_execution"] and "internal" not in draft
    with pytest.raises(MCPUnavailable):
        asyncio.run(c.get_schema(str(uuid4())))
    with pytest.raises(MCPUnavailable):
        asyncio.run(c.generate_query(str(source),"x"*2001))
    assert len(calls)==2


def test_backend_denial_has_no_raw_error(monkeypatch):
    source=uuid4()
    orig=httpx.AsyncClient
    monkeypatch.setattr("app.mcp_server.httpx.AsyncClient",lambda **kw:orig(
        transport=httpx.MockTransport(lambda req:httpx.Response(403,json={"detail":"secret-marker"})),**kw))
    with pytest.raises(MCPUnavailable) as exc:
        asyncio.run(EngineClient("http://localhost:8000","fixture-token",frozenset({source})).get_schema(str(source)))
    assert "secret-marker" not in str(exc.value)


def test_sdk_protocol_tool_list_and_call():
    from mcp import Client
    class FakeEngine:
        async def get_schema(self,source_id):
            return {"dialect":"sqlite","tables":{"records":{"amount":"text"}}}
        async def generate_query(self,source_id,question):
            return {"sql":"SELECT amount FROM records","requires_execution":True}
    async def scenario():
        async with Client(build_server(FakeEngine())) as client:
            listing=await client.list_tools()
            assert {t.name for t in listing.tools}=={"get_schema","generate_query"}
            result=await client.call_tool("get_schema",{"source_id":str(uuid4())})
            assert not result.is_error
            # SDK 2.x can return JSON text for an untyped dict response.
            payload=result.structured_content or json.loads(result.content[0].text)
            assert payload["tables"]=={"records":{"amount":"text"}}
    asyncio.run(scenario())



def fixture_client(monkeypatch, *, preview=None, preview_headers=None, job_override=None, receipt_override=None):
    from app.mcp_server import _WITHHELD_BODY,_WITHHELD_DIGEST,_PRIVACY_POLICY
    org,source,job,receipt=(uuid4() for _ in range(4))
    calls=[]
    def handler(req):
        calls.append(req)
        assert req.method=="GET" and req.headers["authorization"]=="Bearer fixture-token"
        assert str(req.url.params["org_id"])==str(org)
        assert req.url.host=="127.0.0.1"
        if req.url.path==f"/api/v2/jobs/{job}":
            record={"id":str(job),"org_id":str(org),"database_id":str(source),"state":"SUCCEEDED",
                    "cancel_requested":False,"internal":"secret-marker"}
            return httpx.Response(200,json={**record,**(job_override or {})})
        if req.url.path==f"/api/v2/jobs/{job}/privacy-preview":
            headers={"X-Morphy-Privacy-Policy":_PRIVACY_POLICY,
                     "X-Morphy-Privacy-SHA256":_WITHHELD_DIGEST,
                     "X-Morphy-Privacy-Receipt-ID":str(receipt)}
            return httpx.Response(200,content=preview if preview is not None else _WITHHELD_BODY,
                                  headers={**headers,**(preview_headers or {})})
        assert req.url.path==f"/api/v2/jobs/{job}/privacy-receipts/{receipt}"
        record={"id":str(receipt),"job_id":str(job),"org_id":str(org),"event":"preview_prepared",
                "disposition":"withheld","policy_version":_PRIVACY_POLICY,
                "response_sha256":_WITHHELD_DIGEST,"raw":"secret-marker"}
        return httpx.Response(200,json={**record,**(receipt_override or {})})
    orig=httpx.AsyncClient
    monkeypatch.setattr("app.mcp_server.httpx.AsyncClient",
                        lambda **kw:orig(transport=httpx.MockTransport(handler),**kw))
    client=EngineClient("http://localhost:8000","fixture-token",frozenset({source}),
                        frozenset({(org,source,job)}))
    return client,tuple(map(str,(org,source,job))),str(receipt),calls


def test_approved_job_status_and_receipt(monkeypatch):
    c,args,receipt,calls=fixture_client(monkeypatch)
    assert asyncio.run(c.get_job_status(*args))=={"job_id":args[2],"state":"SUCCEEDED","cancel_requested":False}
    preview=asyncio.run(c.get_privacy_preview(*args))
    assert preview["status"]=="withheld" and preview["rows"]==[] and preview["columns"]==[]
    assert preview["privacy_receipt"]["id"]==receipt
    stored=asyncio.run(c.get_privacy_receipt(*args,receipt))
    assert stored["id"]==receipt and stored["response_sha256"]==preview["privacy_receipt"]["response_sha256"]
    assert "secret-marker" not in repr((preview,stored))
    assert len(calls)==5
    with pytest.raises(MCPUnavailable):
        asyncio.run(c.get_privacy_preview(str(uuid4()),args[1],args[2]))
    with pytest.raises(MCPUnavailable):
        asyncio.run(c.get_privacy_receipt(*args,"invalid"))
    assert len(calls)==5


@pytest.mark.parametrize("preview,headers",[
    (b'{"columns":["name"],"rows":[["secret-marker"]],"status":"projected"}',None),
    (b'{"columns":[],"rows":[],"status":"withheld","hidden":"secret-marker"}',None),
    (None,{"X-Morphy-Privacy-SHA256":"bad"}),
    (None,{"X-Morphy-Privacy-Policy":"unknown"}),
    (None,{"X-Morphy-Privacy-Receipt-ID":"invalid"}),
    (b"x"*4097,None),
])
def test_unexpected_privacy_responses_fail_closed(monkeypatch,preview,headers):
    c,args,receipt,calls=fixture_client(monkeypatch,preview=preview,preview_headers=headers)
    with pytest.raises(MCPUnavailable) as err:
        asyncio.run(c.get_privacy_preview(*args))
    assert "secret-marker" not in str(err.value)
    assert len(calls)==2


@pytest.mark.parametrize("override",[{"state":"RUNNING"},{"cancel_requested":True},
                                     {"database_id":str(uuid4())},{"org_id":str(uuid4())}])
def test_status_rejects_preview_before_fetch(monkeypatch,override):
    c,args,receipt,calls=fixture_client(monkeypatch,job_override=override)
    with pytest.raises(MCPUnavailable):
        asyncio.run(c.get_privacy_preview(*args))
    assert len(calls)==1


@pytest.mark.parametrize("override",[{"job_id":str(uuid4())},{"disposition":"projected"},{"response_sha256":"bad"}])
def test_receipt_wrong_job_or_disposition_rejected(monkeypatch,override):
    c,args,receipt,calls=fixture_client(monkeypatch,receipt_override=override)
    with pytest.raises(MCPUnavailable):
        asyncio.run(c.get_privacy_receipt(*args,receipt))
    assert len(calls)==2


def test_result_tools_operator_config(monkeypatch):
    org,source,job=(uuid4() for _ in range(3))
    monkeypatch.setenv("MORPHY_MCP_LOCAL_ENABLED","1")
    monkeypatch.setenv("MORPHY_MCP_USER_TOKEN","fixture-token")
    monkeypatch.setenv("MORPHY_MCP_SOURCE_IDS",str(source))
    monkeypatch.delenv("VERCEL",raising=False)
    monkeypatch.delenv("MORPHY_MCP_RESULT_TOOLS_ENABLED",raising=False)
    assert not load_client().approved_jobs
    monkeypatch.setenv("MORPHY_MCP_RESULT_TOOLS_ENABLED","1")
    monkeypatch.setenv("MORPHY_MCP_RESULT_JOBS",f"{org}/{source}/{job}")
    assert load_client().approved_jobs==frozenset({(org,source,job)})
    monkeypatch.setenv("MORPHY_MCP_RESULT_JOBS",f"{org}/{uuid4()}/{job}")
    with pytest.raises(MCPUnavailable):
        load_client()


def test_sdk_protected_tools_list_and_call(monkeypatch):
    from mcp import Client
    c,args,receipt,calls=fixture_client(monkeypatch)
    async def scenario():
        async with Client(build_server(c)) as client:
            listing=await client.list_tools()
            assert {t.name for t in listing.tools}=={"get_schema","generate_query","get_job_status",
                                                       "get_privacy_preview","get_privacy_receipt"}
            result=await client.call_tool("get_privacy_preview",dict(zip(("org_id","source_id","job_id"),args)))
            assert not result.is_error
            payload=result.structured_content or json.loads(result.content[0].text)
            assert payload["privacy_receipt"]["id"]==receipt and payload["rows"]==[]
    asyncio.run(scenario())


def test_preview_wire_contract_matches_backend():
    from app.mcp_server import _WITHHELD_BODY,_WITHHELD_DIGEST,_PRIVACY_POLICY
    from app.engine.privacy_results import protect_result
    actual=protect_result(json.dumps({"columns":["name"],"rows":[["synthetic"]],"row_count":1}).encode())
    assert actual.body==_WITHHELD_BODY
    assert actual.sha256==_WITHHELD_DIGEST and actual.policy_version==_PRIVACY_POLICY



def test_validate_query_scope_and_no_execution(monkeypatch):
    org,source=uuid4(),uuid4()
    calls=[]
    def handler(req):
        calls.append(req)
        assert req.method=="POST" and req.url.path=="/api/v2/mcp/validate-query"
        assert json.loads(req.content)=={"org_id":str(org),"database_id":str(source),"sql":"SELECT amount FROM records"}
        return httpx.Response(200,json={"status":"policy_validated","requires_human_approval":True,"execution_enabled":False})
    orig=httpx.AsyncClient
    monkeypatch.setattr("app.mcp_server.httpx.AsyncClient",lambda **kw:orig(transport=httpx.MockTransport(handler),**kw))
    c=EngineClient("http://localhost:8000","fixture-token",frozenset({source}),
                   approved_validation_sources=frozenset({(org,source)}))
    assert asyncio.run(c.validate_query(str(org),str(source),"SELECT amount FROM records"))=={
        "status":"policy_validated","requires_human_approval":True,"execution_enabled":False}
    with pytest.raises(MCPUnavailable):
        asyncio.run(c.validate_query(str(uuid4()),str(source),"SELECT amount FROM records"))
    with pytest.raises(MCPUnavailable):
        asyncio.run(c.validate_query(str(org),str(source),"x"*8001))
    assert len(calls)==1


@pytest.mark.parametrize("unsafe",[
    {"status":"policy_validated","requires_human_approval":False,"execution_enabled":False},
    {"status":"policy_validated","requires_human_approval":True,"execution_enabled":True},
    {"status":"policy_validated","requires_human_approval":True,"execution_enabled":False,"sql":"private"}
])
def test_validation_cannot_grant_execution(monkeypatch,unsafe):
    org,source=uuid4(),uuid4()
    orig=httpx.AsyncClient
    monkeypatch.setattr("app.mcp_server.httpx.AsyncClient",lambda **kw:orig(transport=httpx.MockTransport(
        lambda req:httpx.Response(200,json=unsafe)),**kw))
    c=EngineClient("http://localhost:8000","fixture-token",frozenset({source}),
                   approved_validation_sources=frozenset({(org,source)}))
    with pytest.raises(MCPUnavailable):
        asyncio.run(c.validate_query(str(org),str(source),"SELECT amount FROM records"))


def test_validation_tool_config(monkeypatch):
    org,source=uuid4(),uuid4()
    monkeypatch.setenv("MORPHY_MCP_LOCAL_ENABLED","1")
    monkeypatch.setenv("MORPHY_MCP_USER_TOKEN","fixture-token")
    monkeypatch.setenv("MORPHY_MCP_SOURCE_IDS",str(source))
    monkeypatch.delenv("VERCEL",raising=False)
    monkeypatch.delenv("MORPHY_MCP_RESULT_TOOLS_ENABLED",raising=False)
    monkeypatch.delenv("MORPHY_MCP_VALIDATION_ENABLED",raising=False)
    assert not load_client().approved_validation_sources
    monkeypatch.setenv("MORPHY_MCP_VALIDATION_ENABLED","1")
    monkeypatch.setenv("MORPHY_MCP_VALIDATION_SOURCES",f"{org}/{source}")
    assert load_client().approved_validation_sources==frozenset({(org,source)})
    monkeypatch.setenv("MORPHY_MCP_VALIDATION_SOURCES",f"{org}/{uuid4()}")
    with pytest.raises(MCPUnavailable):
        load_client()


def test_sdk_validation_tool_listing():
    from mcp import Client
    org,source=uuid4(),uuid4()
    c=EngineClient("http://localhost:8000","fixture-token",frozenset({source}),
                   approved_validation_sources=frozenset({(org,source)}))
    async def scenario():
        async with Client(build_server(c)) as client:
            listing=await client.list_tools()
            assert {t.name for t in listing.tools}=={"get_schema","generate_query","validate_query"}
    asyncio.run(scenario())

def test_discovery_scope_search_http(monkeypatch):
    org,source,other_org,other_source=(uuid4() for _ in range(4))
    calls=[]
    def handler(req):
        calls.append(req)
        assert req.headers["authorization"]=="Bearer fixture-token"
        body=json.loads(req.content)
        if req.url.path.endswith("/discover-sources"):
            if body["org_id"]==str(org):
                assert body["source_ids"]==[str(source)]
                return httpx.Response(200,json={"org_id":str(org),"sources":[{"source_id":str(source),"dialect":"sqlite"}]})
            assert body=={"org_id":str(other_org),"source_ids":[str(other_source)]}
            return httpx.Response(200,json={"org_id":str(other_org),"sources":[]})
        assert req.url.path.endswith("/search-schema")
        assert body=={"org_id":str(org),"database_id":str(source),"term":"amount"}
        return httpx.Response(200,json={"org_id":str(org),"source_id":str(source),
                                       "matches":[{"table":"records","column":"amount","type":"text"}]})
    original=httpx.AsyncClient
    monkeypatch.setattr("app.mcp_server.httpx.AsyncClient",lambda **kw:original(transport=httpx.MockTransport(handler),**kw))
    engine=EngineClient("http://localhost:8000","fixture-token",frozenset({source,other_source}),
        approved_discovery_sources=frozenset({(org,source),(other_org,other_source)}))
    async def scenario():
        assert await engine.list_workspaces()=={"workspaces":[{"org_id":str(org)}]}
        result=await engine.search_schema(str(org),str(source),"amount")
        assert result["matches"]==[{"table":"records","column":"amount","type":"text"}]
        with pytest.raises(MCPUnavailable):
            await engine.list_data_sources(str(uuid4()))
        with pytest.raises(MCPUnavailable):
            await engine.search_schema(str(org),str(other_source),"amount")
    asyncio.run(scenario())
    assert len(calls)==3


@pytest.mark.parametrize("kind",["foreign_source","duplicate","extra","unknown_dialect","secret_name","nonmatch"])
def test_discovery_and_search_malformed_response_fail_closed(monkeypatch,kind):
    org,source=uuid4(),uuid4()
    def handler(req):
        if req.url.path.endswith("/discover-sources"):
            items=[{"source_id":str(source),"dialect":"sqlite"}]
            if kind=="foreign_source": items[0]["source_id"]=str(uuid4())
            elif kind=="duplicate": items.append(items[0])
            elif kind=="extra": items[0]["credential"]="must-not-forward"
            elif kind=="unknown_dialect": items[0]["dialect"]="unknown"
            return httpx.Response(200,json={"org_id":str(org),"sources":items})
        column="user@example.test" if kind=="secret_name" else "unrelated"
        return httpx.Response(200,json={"org_id":str(org),"source_id":str(source),
                                       "matches":[{"table":"records","column":column,"type":"text"}]})
    original=httpx.AsyncClient
    monkeypatch.setattr("app.mcp_server.httpx.AsyncClient",lambda **kw:original(transport=httpx.MockTransport(handler),**kw))
    engine=EngineClient("http://localhost:8000","fixture-token",frozenset({source}),
                        approved_discovery_sources=frozenset({(org,source)}))
    with pytest.raises(MCPUnavailable):
        if kind in {"secret_name","nonmatch"}:
            asyncio.run(engine.search_schema(str(org),str(source),"amount"))
        else:
            asyncio.run(engine.list_data_sources(str(org)))


def test_discovery_operator_config(monkeypatch):
    org,source=uuid4(),uuid4()
    monkeypatch.setenv("MORPHY_MCP_LOCAL_ENABLED","1")
    monkeypatch.setenv("MORPHY_MCP_USER_TOKEN","fixture-token")
    monkeypatch.setenv("MORPHY_MCP_SOURCE_IDS",str(source))
    for name in ("VERCEL","MORPHY_MCP_DISCOVERY_ENABLED","MORPHY_MCP_VALIDATION_ENABLED","MORPHY_MCP_RESULT_TOOLS_ENABLED"):
        monkeypatch.delenv(name,raising=False)
    assert not load_client().approved_discovery_sources
    monkeypatch.setenv("MORPHY_MCP_DISCOVERY_ENABLED","1")
    monkeypatch.setenv("MORPHY_MCP_DISCOVERY_SOURCES",f"{org}/{source}")
    assert load_client().approved_discovery_sources==frozenset({(org,source)})
    monkeypatch.setenv("MORPHY_MCP_DISCOVERY_SOURCES",f"{org}/{uuid4()}")
    with pytest.raises(MCPUnavailable):
        load_client()

def test_sdk_discovery_tool_listing_and_call():
    from mcp import Client
    class FakeEngine:
        approved_discovery_sources=frozenset({(uuid4(),uuid4())})
        async def list_workspaces(self):
            return {"workspaces":[]}
        async def list_data_sources(self,org_id):
            return {"org_id":org_id,"sources":[]}
        async def search_schema(self,org_id,source_id,term):
            return {"org_id":org_id,"source_id":source_id,"matches":[]}
        async def get_schema(self,source_id):
            return {"dialect":"sqlite","tables":{}}
        async def generate_query(self,source_id,question):
            return {"sql":"SELECT 1","requires_execution":True}
    async def scenario():
        async with Client(build_server(FakeEngine())) as client:
            assert {t.name for t in (await client.list_tools()).tools}=={
                "get_schema","generate_query","list_workspaces","list_data_sources","search_schema"}
            result=await client.call_tool("list_workspaces",{})
            assert not result.is_error
            assert (result.structured_content or json.loads(result.content[0].text))=={"workspaces":[]}
    asyncio.run(scenario())
