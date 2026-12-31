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
