"""Staged policy-only SQL validation for explicitly configured local MCP clients."""
import os
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field, SecretStr
from sqlglot.errors import SqlglotError
from . import api, job_auth, jobs_api, quota, result_api

router=APIRouter(prefix="/api/v2/mcp",tags=["Staging MCP validation"],route_class=api.EngineRoute)


def enabled():
    jobs_api.enabled()
    if os.getenv("MORPHY_MCP_VALIDATION_STAGING")!="1":
        raise HTTPException(503,"MCP query validation is disabled.")


class ValidationRequest(BaseModel):
    model_config=ConfigDict(extra="forbid")
    org_id:UUID
    database_id:UUID
    sql:SecretStr=Field(min_length=1,max_length=8000)


@router.post("/validate-query")
async def validate_query(body:ValidationRequest,response:Response,_=Depends(enabled),
                         actor=Depends(api.identity),config=Depends(api.settings)):
    response.headers.update(result_api.HEADERS)
    sql=body.sql.get_secret_value()
    if not sql.strip() or len(sql.encode("utf-8"))>32000:
        raise HTTPException(422,"Invalid SQL input.")
    source=await job_auth.load_source(config,actor,body.database_id,body.org_id)
    await quota.enforce_mcp_validation(config,body.org_id,actor)
    try:
        # Metadata reflection and policy compilation only: never execute SQL.
        prepared=await job_auth.prepare(source,sql)
    except (ValueError,PermissionError,TypeError,KeyError,SqlglotError):
        raise HTTPException(422,"Query could not be validated under the current policy.") from None
    conn=await api.control(config)
    try:
        async with conn.transaction():
            fresh=await job_auth.source_in_transaction(conn,config,actor,body.database_id,body.org_id,lock=True)
            if (fresh.dialect!=source.dialect or fresh.credential_hash!=source.credential_hash or
                job_auth.policy_digest(fresh.policy)!=prepared.policy_version):
                raise HTTPException(409,"Source or permission changed during validation.")
            await result_api.audit(conn,body.org_id,actor,"mcp.query_policy_validated",body.database_id)
    finally:
        await conn.close()
    # Not a grant or approval token; no SQL, plan hash, row count or results.
    return {"status":"policy_validated","requires_human_approval":True,"execution_enabled":False}
