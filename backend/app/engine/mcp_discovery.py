"""Staging discovery and permission-filtered schema search. No query execution."""
import os
import unicodedata
from uuid import UUID

from fastapi import APIRouter,Depends,HTTPException,Response
from pydantic import BaseModel,ConfigDict,Field,SecretStr
from starlette.concurrency import run_in_threadpool

from . import api,job_auth,jobs_api,quota,result_api
from .privacy_egress import inspect_text

router=APIRouter(prefix="/api/v2/mcp",tags=["Staging MCP discovery"],route_class=api.EngineRoute)
DIALECTS=frozenset({"postgres","mysql","mariadb","sqlite"})
MAX_MATCHES=25
MAX_FIELDS=2048


def enabled():
    jobs_api.enabled()
    if os.getenv("MORPHY_MCP_DISCOVERY_STAGING")!="1":
        raise HTTPException(503,"MCP discovery disabled.")


class DiscoveryRequest(BaseModel):
    model_config=ConfigDict(extra="forbid")
    org_id:UUID
    source_ids:list[UUID]=Field(min_length=1,max_length=100)


class SearchRequest(BaseModel):
    model_config=ConfigDict(extra="forbid")
    org_id:UUID
    database_id:UUID
    term:SecretStr=Field(min_length=1,max_length=128)


async def _member(conn,org,actor):
    return await conn.fetchval("SELECT EXISTS(SELECT 1 FROM public.memberships WHERE org_id=$1 AND user_id=$2)",org,actor)


def _empty(org):
    return {"org_id":str(org),"sources":[]}


@router.post("/discover-sources")
async def discover(body:DiscoveryRequest,response:Response,_=Depends(enabled),
                   actor=Depends(api.identity),config=Depends(api.settings)):
    response.headers.update(result_api.HEADERS)
    ids=sorted(set(body.source_ids))
    if len(ids)!=len(body.source_ids):
        raise HTTPException(422,"Invalid source candidates.")
    conn=await api.control(config)
    try:
        if not await _member(conn,body.org_id,actor):
            return _empty(body.org_id)
    finally:
        await conn.close()
    await quota._enforce(config,body.org_id,actor,"schema")
    conn=await api.control(config)
    try:
        async with conn.transaction():
            await conn.fetchval("SELECT id FROM public.organizations WHERE id=$1 FOR UPDATE",body.org_id)
            if not await _member(conn,body.org_id,actor):
                return _empty(body.org_id)
            await jobs_api.identity_context(conn,actor)
            rows=await conn.fetch("""SELECT t.id,t.dialect
                FROM public.target_databases t
                JOIN morphy_private.connection_secrets s ON s.database_id=t.id
                WHERE t.org_id=$1 AND t.id=ANY($2::uuid[])
                  AND t.dialect=ANY($3::text[])
                  AND s.key_version=CASE WHEN t.dialect='sqlite' THEN 'csv-v1' ELSE 'aesgcm-v1' END
                  AND octet_length(s.encrypted_credential)>0
                  AND public.effective_permission(t.id)->>'mode' IN ('QUERY_ONLY','SCHEMA_EDIT')
                ORDER BY t.id""",body.org_id,ids,sorted(DIALECTS))
            return {"org_id":str(body.org_id),"sources":[{"source_id":str(row["id"]),"dialect":row["dialect"]} for row in rows]}
    finally:
        await conn.close()


def safe_metadata(value):
    return (isinstance(value,str) and 1<=len(value)<=256 and
            not any(unicodedata.category(c).startswith("C") for c in value)
            and not inspect_text(value))


def find_schema_matches(schema,policy,term):
    """Only permitted matching names and types, never raw sample data."""
    if not isinstance(term,str) or not term.strip() or len(term)>128 or any(
        unicodedata.category(c).startswith("C") for c in term):
        raise ValueError("Invalid search term.")
    term=term.strip().casefold()
    allowed=policy["table_columns"]
    if sum(len(cols) for cols in allowed.values())>MAX_FIELDS:
        raise ValueError("Schema exceeds search limit.")
    matches=[]
    for table,columns in sorted(allowed.items()):
        if table not in schema or not safe_metadata(table):
            continue
        for column in sorted(set(columns)):
            typ=schema[table].get(column)
            if not safe_metadata(column) or not safe_metadata(typ):
                continue
            if term in table.casefold() or term in column.casefold():
                matches.append({"table":table,"column":column,"type":typ})
                if len(matches)>=MAX_MATCHES:
                    return matches
    return matches


@router.post("/search-schema")
async def search(body:SearchRequest,response:Response,_=Depends(enabled),
                 actor=Depends(api.identity),config=Depends(api.settings)):
    response.headers.update(result_api.HEADERS)
    term=body.term.get_secret_value()
    if not term.strip() or any(unicodedata.category(c).startswith("C") for c in term):
        raise HTTPException(422,"Invalid search term.")
    source=await job_auth.load_source(config,actor,body.database_id,body.org_id)
    await quota._enforce(config,body.org_id,actor,"schema")
    kind="csv-v1" if source.dialect=="sqlite" else source.dialect
    if kind=="csv-v1":
        reflected,_=await run_in_threadpool(api.read_csv,source.uri)
    else:
        async with api.remote_connection(source.uri,kind) as target:
            reflected=await api.remote_reflection(target,kind)
    try:
        matches=await run_in_threadpool(find_schema_matches,reflected,source.policy,term)
    except (TypeError,ValueError,KeyError):
        raise HTTPException(422,"Schema search unavailable.") from None
    conn=await api.control(config)
    try:
        async with conn.transaction():
            fresh=await job_auth.source_in_transaction(conn,config,actor,body.database_id,body.org_id,lock=True)
            if (fresh.dialect!=source.dialect or fresh.credential_hash!=source.credential_hash or
                job_auth.policy_digest(fresh.policy)!=job_auth.policy_digest(source.policy)):
                raise HTTPException(409,"Source or permission changed during search.")
            await result_api.audit(conn,body.org_id,actor,"mcp.schema_searched",body.database_id)
    finally:
        await conn.close()
    return {"org_id":str(body.org_id),"source_id":str(body.database_id),"matches":matches}
