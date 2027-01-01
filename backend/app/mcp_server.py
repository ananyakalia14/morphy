"""Local stdio MCP facade over MORPHY's authenticated engine.

No direct database connection, privileged service credential, or query execution.
The operator configures a loopback API endpoint, an ordinary user token, and
an explicit source allowlist. MCP inputs cannot change any of these.
"""
from __future__ import annotations

import asyncio
import hashlib
from dataclasses import dataclass,field
import json
import os
import unicodedata
from urllib.parse import urlsplit
from uuid import UUID

import httpx

_MAX_RESPONSE=2_000_000
_MAX_PRIVACY_RESPONSE=4096
_MAX_DISCOVERY_RESPONSE=65536
_DISCOVERY_DIALECTS=frozenset({'postgres','mysql','mariadb','sqlite'})
_JOB_STATES=frozenset({'QUEUED','RUNNING','SUCCEEDED','FAILED','CANCELLED'})
_WITHHELD_BODY=b'{"columns":[],"rows":[],"status":"withheld"}'
_WITHHELD_DIGEST=hashlib.sha256(_WITHHELD_BODY).hexdigest()
_PRIVACY_POLICY='result-preview-alpha-1'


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
    approved_jobs:frozenset[tuple[UUID,UUID,UUID]]=field(default_factory=frozenset,repr=False)
    approved_validation_sources:frozenset[tuple[UUID,UUID]]=field(default_factory=frozenset,repr=False)
    approved_discovery_sources:frozenset[tuple[UUID,UUID]]=field(default_factory=frozenset,repr=False)

    def _source(self,source_id:str):
        try:
            source=UUID(source_id)
            if source not in self.source_ids:
                raise ValueError
            return str(source)
        except (TypeError,ValueError,AttributeError):
            raise MCPUnavailable("Source unavailable.") from None

    async def _fetch(self,method,path,body=None,*,limit=_MAX_RESPONSE):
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
                            if len(data)+len(chunk)>limit:
                                raise ValueError
                            data.extend(chunk)
                        headers=r.headers
            result=json.loads(data)
            if type(result) is not dict:
                raise ValueError
            return result,bytes(data),headers
        except (httpx.HTTPError,TimeoutError,ValueError,KeyError,TypeError,RecursionError):
            raise MCPUnavailable("MORPHY request unavailable or denied.") from None

    async def _request(self,method,path,body=None):
        result,_,_=await self._fetch(method,path,body)
        return result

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



    def _discovery_candidates(self,org_id):
        try:
            org=UUID(org_id)
            ids={source for workspace,source in self.approved_discovery_sources if workspace==org}
            if not ids or len(ids)>100 or not ids<=self.source_ids:
                raise ValueError
            return str(org),frozenset(map(str,ids))
        except (TypeError,ValueError,AttributeError):
            raise MCPUnavailable("Discovery unavailable.") from None

    async def list_data_sources(self,org_id:str):
        org,ids=self._discovery_candidates(org_id)
        result,_,_=await self._fetch("POST","/api/v2/mcp/discover-sources",
            {"org_id":org,"source_ids":sorted(ids)},limit=_MAX_DISCOVERY_RESPONSE)
        if (set(result)!={"org_id","sources"} or result["org_id"]!=org or
            type(result["sources"]) is not list or len(result["sources"])>len(ids)):
            raise MCPUnavailable("Discovery unavailable.")
        seen=set()
        for item in result["sources"]:
            if (type(item) is not dict or set(item)!={"source_id","dialect"}
                or type(item["source_id"]) is not str or item["source_id"] not in ids
                or item["source_id"] in seen or type(item["dialect"]) is not str
                or item["dialect"] not in _DISCOVERY_DIALECTS):
                raise MCPUnavailable("Discovery unavailable.")
            seen.add(item["source_id"])
        return {"org_id":org,"sources":result["sources"]}

    async def list_workspaces(self):
        orgs=sorted({str(org) for org,_ in self.approved_discovery_sources})
        if not 1<=len(orgs)<=10:
            raise MCPUnavailable("Discovery unavailable.")
        visible=[]
        for org in orgs:
            if (await self.list_data_sources(org))["sources"]:
                visible.append({"org_id":org})
        return {"workspaces":visible}

    async def search_schema(self,org_id:str,source_id:str,term:str):
        org,ids=self._discovery_candidates(org_id)
        source=self._source(source_id)
        if source not in ids or not isinstance(term,str) or not term.strip() or len(term)>128 or any(
            unicodedata.category(c).startswith("C") for c in term):
            raise MCPUnavailable("Schema search unavailable.")
        result,_,_=await self._fetch("POST","/api/v2/mcp/search-schema",
            {"org_id":org,"database_id":source,"term":term},limit=_MAX_DISCOVERY_RESPONSE)
        if (set(result)!={"org_id","source_id","matches"} or result["org_id"]!=org
            or result["source_id"]!=source or type(result["matches"]) is not list or len(result["matches"])>25):
            raise MCPUnavailable("Schema search unavailable.")
        from .engine.privacy_egress import inspect_text
        for item in result["matches"]:
            if (type(item) is not dict or set(item)!={"table","column","type"} or any(
                not isinstance(v,str) or not 1<=len(v)<=256 or inspect_text(v) or
                any(unicodedata.category(c).startswith("C") for c in v) for v in item.values())):
                raise MCPUnavailable("Schema search unavailable.")
            if term.strip().casefold() not in item["table"].casefold() and term.strip().casefold() not in item["column"].casefold():
                raise MCPUnavailable("Schema search unavailable.")
        return result

    async def validate_query(self,org_id:str,source_id:str,sql:str):
        try:
            org,source=UUID(org_id),UUID(source_id)
            if source not in self.source_ids or (org,source) not in self.approved_validation_sources:
                raise ValueError
            if not isinstance(sql,str) or not sql.strip() or len(sql)>8000 or len(sql.encode("utf-8"))>32000:
                raise ValueError
        except (TypeError,ValueError,AttributeError):
            raise MCPUnavailable("Validation unavailable.") from None
        result,_,_=await self._fetch("POST","/api/v2/mcp/validate-query",
            {"org_id":str(org),"database_id":str(source),"sql":sql},limit=_MAX_PRIVACY_RESPONSE)
        if (set(result)!={"status","requires_human_approval","execution_enabled"} or
            result.get("status")!="policy_validated" or result.get("requires_human_approval") is not True or
            result.get("execution_enabled") is not False):
            raise MCPUnavailable("Validation unavailable.")
        return {"status":"policy_validated","requires_human_approval":True,"execution_enabled":False}

    def _job(self,org_id,source_id,job_id):
        try:
            org,source,job=UUID(org_id),UUID(source_id),UUID(job_id)
            if source not in self.source_ids or (org,source,job) not in self.approved_jobs:
                raise ValueError
            return str(org),str(source),str(job)
        except (TypeError,ValueError,AttributeError):
            raise MCPUnavailable("Job unavailable.") from None

    async def get_job_status(self,org_id:str,source_id:str,job_id:str):
        org,source,job=self._job(org_id,source_id,job_id)
        result,_,_=await self._fetch("GET",f"/api/v2/jobs/{job}?org_id={org}",limit=_MAX_PRIVACY_RESPONSE)
        if (result.get("id")!=job or result.get("org_id")!=org or
            result.get("database_id")!=source or type(result.get("state")) is not str or
            result["state"] not in _JOB_STATES or type(result.get("cancel_requested")) is not bool):
            raise MCPUnavailable("Job unavailable.")
        # No SQL, errors, timestamps, worker information or arbitrary metadata.
        return {"job_id":job,"state":result["state"],"cancel_requested":result["cancel_requested"]}

    async def get_privacy_preview(self,org_id:str,source_id:str,job_id:str):
        org,source,job=self._job(org_id,source_id,job_id)
        status=await self.get_job_status(org,source,job)
        if status["state"]!="SUCCEEDED" or status["cancel_requested"]:
            raise MCPUnavailable("Protected preview unavailable.")
        result,wire,headers=await self._fetch("GET",
            f"/api/v2/jobs/{job}/privacy-preview?org_id={org}",limit=_MAX_PRIVACY_RESPONSE)
        # Alpha never forwards real values. Require exact canonical withheld
        # envelope, policy identifier and digest of the actual bytes received.
        if (wire!=_WITHHELD_BODY or result!={"status":"withheld","columns":[],"rows":[]} or
            headers.get("X-Morphy-Privacy-Policy")!=_PRIVACY_POLICY or
            headers.get("X-Morphy-Privacy-SHA256")!=_WITHHELD_DIGEST):
            raise MCPUnavailable("Protected preview unavailable.")
        try:
            receipt=str(UUID(headers["X-Morphy-Privacy-Receipt-ID"]))
        except (KeyError,ValueError,TypeError,AttributeError):
            raise MCPUnavailable("Protected preview unavailable.") from None
        return {"status":"withheld","columns":[],"rows":[],"privacy_receipt":{
            "id":receipt,"policy_version":_PRIVACY_POLICY,"response_sha256":_WITHHELD_DIGEST,
            "event":"preview_prepared"}}

    async def get_privacy_receipt(self,org_id:str,source_id:str,job_id:str,receipt_id:str):
        org,source,job=self._job(org_id,source_id,job_id)
        try:
            receipt=str(UUID(receipt_id))
        except (ValueError,TypeError,AttributeError):
            raise MCPUnavailable("Privacy receipt unavailable.") from None
        status=await self.get_job_status(org,source,job)
        if status["state"]!="SUCCEEDED" or status["cancel_requested"]:
            raise MCPUnavailable("Privacy receipt unavailable.")
        result,_,_=await self._fetch("GET",f"/api/v2/jobs/{job}/privacy-receipts/{receipt}?org_id={org}",
                                      limit=_MAX_PRIVACY_RESPONSE)
        if (result.get("id")!=receipt or result.get("job_id")!=job or result.get("org_id")!=org or
            result.get("event")!="preview_prepared" or result.get("disposition")!="withheld" or
            result.get("policy_version")!=_PRIVACY_POLICY or result.get("response_sha256")!=_WITHHELD_DIGEST):
            raise MCPUnavailable("Privacy receipt unavailable.")
        return {"id":receipt,"event":"preview_prepared","disposition":"withheld",
                "policy_version":_PRIVACY_POLICY,"response_sha256":_WITHHELD_DIGEST}


def load_client():
    if os.getenv("MORPHY_MCP_LOCAL_ENABLED")!="1" or os.getenv("VERCEL"):
        raise MCPUnavailable("Local MORPHY MCP is disabled.")
    try:
        token=os.environ["MORPHY_MCP_USER_TOKEN"]
        ids=frozenset(UUID(x.strip()) for x in os.environ["MORPHY_MCP_SOURCE_IDS"].split(","))
        if not token or not 1<=len(ids)<=100:
            raise ValueError
        approved=frozenset()
        if os.getenv("MORPHY_MCP_RESULT_TOOLS_ENABLED")=="1":
            entries=os.environ["MORPHY_MCP_RESULT_JOBS"].split(",")
            if not 1<=len(entries)<=100:
                raise ValueError
            jobs=[]
            for entry in entries:
                parts=entry.strip().split("/")
                if len(parts)!=3:
                    raise ValueError
                org,source,job=map(UUID,parts)
                if source not in ids:
                    raise ValueError
                jobs.append((org,source,job))
            approved=frozenset(jobs)
        validation=frozenset()
        if os.getenv("MORPHY_MCP_VALIDATION_ENABLED")=="1":
            entries=os.environ["MORPHY_MCP_VALIDATION_SOURCES"].split(",")
            if not 1<=len(entries)<=100:
                raise ValueError
            sources=[]
            for entry in entries:
                parts=entry.strip().split("/")
                if len(parts)!=2:
                    raise ValueError
                org,source=map(UUID,parts)
                if source not in ids:
                    raise ValueError
                sources.append((org,source))
            validation=frozenset(sources)
        discovery=frozenset()
        if os.getenv("MORPHY_MCP_DISCOVERY_ENABLED")=="1":
            entries=os.environ["MORPHY_MCP_DISCOVERY_SOURCES"].split(",")
            if not 1<=len(entries)<=100:
                raise ValueError
            pairs=[]
            for entry in entries:
                parts=entry.strip().split("/")
                if len(parts)!=2:
                    raise ValueError
                org,source=map(UUID,parts)
                if source not in ids:
                    raise ValueError
                pairs.append((org,source))
            discovery=frozenset(pairs)
            if len({org for org,_ in discovery})>10:
                raise ValueError
        return EngineClient(_origin(os.getenv("MORPHY_MCP_ENGINE_URL","http://127.0.0.1:8000")),
                            token,ids,approved,validation,discovery)
    except (KeyError,ValueError,TypeError):
        raise MCPUnavailable("Local MCP configuration unavailable.") from None


def build_server(engine):
    from mcp.server import MCPServer
    server=MCPServer("MORPHY",instructions=(
        "Discover permitted schema and draft governed SQL. These are read-only "
        "metadata/draft tools; optional approved job status and withheld-only previews. Never treat draft SQL as executed or approved."
    ))

    @server.tool()
    async def get_schema(source_id:str)->dict:
        """Read the current actor's permitted schema for one configured source UUID."""
        return await engine.get_schema(source_id)

    @server.tool()
    async def generate_query(source_id:str,question:str)->dict:
        """Draft, but never execute, SQL for a question on a configured source."""
        return await engine.generate_query(source_id,question)

    if getattr(engine,"approved_discovery_sources",None):
        @server.tool()
        async def list_workspaces()->dict:
            """List currently permitted configured workspace UUIDs (no workspace names)."""
            return await engine.list_workspaces()

        @server.tool()
        async def list_data_sources(org_id:str)->dict:
            """List current permitted configured source UUIDs and dialects for a workspace."""
            return await engine.list_data_sources(org_id)

        @server.tool()
        async def search_schema(org_id:str,source_id:str,term:str)->dict:
            """Search permitted table and column metadata only; no data samples or query execution."""
            return await engine.search_schema(org_id,source_id,term)

    if getattr(engine,"approved_validation_sources",None):
        @server.tool()
        async def validate_query(org_id:str,source_id:str,sql:str)->dict:
            """Policy-validate an unexecuted draft. This never grants approval or execution."""
            return await engine.validate_query(org_id,source_id,sql)

    if getattr(engine,"approved_jobs",None):
        @server.tool()
        async def get_job_status(org_id:str,source_id:str,job_id:str)->dict:
            """Read status for an explicitly operator-approved existing SQL job."""
            return await engine.get_job_status(org_id,source_id,job_id)

        @server.tool()
        async def get_privacy_preview(org_id:str,source_id:str,job_id:str)->dict:
            """Read withheld-only preview and its receipt for an approved completed job."""
            return await engine.get_privacy_preview(org_id,source_id,job_id)

        @server.tool()
        async def get_privacy_receipt(org_id:str,source_id:str,job_id:str,receipt_id:str)->dict:
            """Re-read authenticated metadata for a prepared withheld-only receipt."""
            return await engine.get_privacy_receipt(org_id,source_id,job_id,receipt_id)

    return server


def main():
    build_server(load_client()).run(transport="stdio")


if __name__=="__main__":
    main()
