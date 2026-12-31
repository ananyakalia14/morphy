"""Local stdio MCP facade over MORPHY's authenticated engine.

No direct database connection, privileged service credential, or query execution.
The operator configures a loopback API endpoint, an ordinary user token, and
an explicit source allowlist. MCP inputs cannot change any of these.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass,field
import json
import os
from urllib.parse import urlsplit
from uuid import UUID

import httpx

_MAX_RESPONSE=2_000_000


class MCPUnavailable(ValueError):
    pass


def _origin(raw):
    try:
        url=urlsplit(raw)
        if (url.scheme not in {"http","https"} or url.hostname not in {"localhost","127.0.0.1","::1"}
            or url.username is not None or url.password is not None or url.path not in ("","/")
            or url.query or url.fragment):
            raise ValueError
        host="127.0.0.1" if url.hostname=="localhost" else url.hostname
        if host=="::1":
            host="[::1]"
        return f"{url.scheme}://{host}"+(f":{url.port}" if url.port is not None else "")
    except (ValueError,TypeError):
        raise MCPUnavailable("Configure a loopback MORPHY engine origin.") from None


@dataclass(frozen=True)
class EngineClient:
    origin:str
    token:str=field(repr=False)
    source_ids:frozenset[UUID]=field(repr=False)

    def _source(self,source_id:str):
        try:
            source=UUID(source_id)
            if source not in self.source_ids:
                raise ValueError
            return str(source)
        except (TypeError,ValueError,AttributeError):
            raise MCPUnavailable("Source unavailable.") from None

    async def _request(self,method,path,body=None):
        try:
            origin=_origin(self.origin)
            if not self.token or len(self.token)>12000 or not self.token.isascii() or any(
                ord(c)<=32 or ord(c)>126 for c in self.token):
                raise ValueError
            async with asyncio.timeout(195):
                async with httpx.AsyncClient(timeout=httpx.Timeout(195,connect=5),
                        follow_redirects=False,trust_env=False) as client:
                    async with client.stream(method,origin+path,json=body,
                        headers={"Authorization":f"Bearer {self.token}","Accept":"application/json"}) as r:
                        r.raise_for_status()
                        data=bytearray()
                        async for chunk in r.aiter_bytes():
                            if len(data)+len(chunk)>_MAX_RESPONSE:
                                raise ValueError
                            data.extend(chunk)
            result=json.loads(data)
            if type(result) is not dict:
                raise ValueError
            return result
        except (httpx.HTTPError,TimeoutError,ValueError,KeyError,TypeError):
            raise MCPUnavailable("MORPHY request unavailable or denied.") from None

    async def get_schema(self,source_id:str):
        source=self._source(source_id)
        result=await self._request("GET",f"/api/engine/databases/{source}/schema")
        # Only the permitted schema contract, not arbitrary engine payloads.
        if (type(result.get("tables")) is not dict or not isinstance(result.get("dialect"),str)
            or any(not isinstance(t,str) or type(cols) is not dict
                   or any(not isinstance(c,str) or not isinstance(typ,str) for c,typ in cols.items())
                   for t,cols in result["tables"].items())):
            raise MCPUnavailable("Invalid schema response.")
        return {"dialect":result["dialect"],"tables":result["tables"]}

    async def generate_query(self,source_id:str,question:str):
        source=self._source(source_id)
        if not isinstance(question,str) or not question.strip() or len(question)>2000:
            raise MCPUnavailable("Invalid question.")
        result=await self._request("POST",f"/api/engine/databases/{source}/generate",
                                   {"question":question})
        if (not isinstance(result.get("sql"),str) or len(result["sql"])>32000
            or result.get("requires_execution") is not True):
            raise MCPUnavailable("No valid permitted draft available.")
        return {"sql":result["sql"],"requires_execution":True,
                "message":"Draft only. Review and execute explicitly in MORPHY."}


def load_client():
    if os.getenv("MORPHY_MCP_LOCAL_ENABLED")!="1" or os.getenv("VERCEL"):
        raise MCPUnavailable("Local MORPHY MCP is disabled.")
    try:
        token=os.environ["MORPHY_MCP_USER_TOKEN"]
        ids=frozenset(UUID(x.strip()) for x in os.environ["MORPHY_MCP_SOURCE_IDS"].split(","))
        if not token or not 1<=len(ids)<=100:
            raise ValueError
        return EngineClient(_origin(os.getenv("MORPHY_MCP_ENGINE_URL","http://127.0.0.1:8000")),
                            token,ids)
    except (KeyError,ValueError,TypeError):
        raise MCPUnavailable("Local MCP configuration unavailable.") from None


def build_server(engine):
    from mcp.server import MCPServer
    server=MCPServer("MORPHY",instructions=(
        "Discover permitted schema and draft governed SQL. These are read-only "
        "metadata/draft tools. Never treat draft SQL as executed or approved."
    ))

    @server.tool()
    async def get_schema(source_id:str)->dict:
        """Read the current actor's permitted schema for one configured source UUID."""
        return await engine.get_schema(source_id)

    @server.tool()
    async def generate_query(source_id:str,question:str)->dict:
        """Draft, but never execute, SQL for a question on a configured source."""
        return await engine.generate_query(source_id,question)

    return server


def main():
    build_server(load_client()).run(transport="stdio")


if __name__=="__main__":
    main()
