"""Staging fixed synthetic benchmark using the selected encrypted BYOK configuration."""
import os
import time
from typing import Literal
from uuid import UUID

from fastapi import APIRouter,Depends,HTTPException,Response
from pydantic import BaseModel,ConfigDict,StrictBool
from starlette.concurrency import run_in_threadpool

from . import api,quota,provider_settings as settings,provider_evaluation as evaluation
from .hosted_benchmark_provider import explicit_benchmark_provider
from .model_provider import ProviderUnavailable
from .privacy_egress import prepare_egress
from .result_api import HEADERS

router=APIRouter(prefix="/api/v2/ai",tags=["Staging synthetic provider evaluation"],route_class=api.EngineRoute)
HISTORY_LIMIT=100


def enabled():
    settings.probe_enabled()
    if os.getenv("MORPHY_PROVIDER_EVALUATION_STAGING")!="1":
        raise HTTPException(503,"Synthetic provider evaluation disabled.")


class EvaluationRequest(BaseModel):
    model_config=ConfigDict(extra="forbid")
    case_id:Literal["aggregate","join","refusal"]
    free_account_confirmed:StrictBool


def _public(row):
    return {k:row[k] for k in ("id","provider","model","config_revision","case_id",
                              "outcome","latency_ms","created_at")}


@router.get("/workspaces/{org_id}/provider/evaluations")
async def history(org_id:UUID,response:Response,_=Depends(enabled),
                  actor=Depends(api.identity),config=Depends(api.settings)):
    response.headers.update(HEADERS)
    conn=await api.control(config)
    try:
        async with conn.transaction():
            await settings._admin(conn,org_id,actor)
            rows=await conn.fetch("""SELECT id,provider,model,config_revision,case_id,outcome,latency_ms,created_at
                FROM morphy_private.workspace_ai_evaluations WHERE org_id=$1
                ORDER BY created_at DESC,id DESC LIMIT $2""",org_id,HISTORY_LIMIT)
            return {"evaluations":[_public(row) for row in rows],"synthetic_only":True,"inference_enabled":False}
    finally:
        await conn.close()


@router.post("/workspaces/{org_id}/provider/evaluations",status_code=201)
async def run_evaluation(org_id:UUID,body:EvaluationRequest,response:Response,_=Depends(enabled),
                         actor=Depends(api.identity),config=Depends(api.settings)):
    response.headers.update(HEADERS)
    if body.free_account_confirmed is not True:
        raise HTTPException(422,"Confirm free account and disabled automatic billing.")
    snapshot=await settings._probe_config(config,org_id,actor)
    await quota.enforce_provider_probe(config,org_id,actor)
    if await settings._probe_config(config,org_id,actor)!=snapshot:
        raise HTTPException(409,"Provider configuration changed.")
    messages=evaluation.messages(body.case_id)
    try:
        expected=prepare_egress({"model":snapshot["model"],"messages":messages,"stream":False,
                                  "temperature":0,"max_tokens":evaluation.MAX_TOKENS})
        key=settings.open_key(config.encryption_key,org_id,snapshot["provider"],snapshot["model"],
                             snapshot["account_id"],snapshot["encrypted_key"],snapshot["key_version"])
        events=[]
        engine=explicit_benchmark_provider(snapshot["provider"],snapshot["model"],key,snapshot["account_id"],
                    max_tokens=evaluation.MAX_TOKENS,receipt_sink=events.append)
        start=time.perf_counter()
        answer=await engine.complete(messages)
        latency=max(0,min(120000,round((time.perf_counter()-start)*1000)))
    except (ProviderUnavailable,ValueError,TypeError):
        raise HTTPException(503,"Synthetic provider evaluation unavailable.") from None
    if (len(events)!=2 or events[0].status!="dispatch_attempted" or
        events[1].status!="http_response_received" or events[0].receipt_id!=events[1].receipt_id or
        any(e.payload_sha256!=expected.receipt.payload_sha256 or
            e.payload_bytes!=expected.receipt.payload_bytes for e in events)):
        raise HTTPException(503,"Synthetic provider receipt unavailable.")
    outcome=await run_in_threadpool(evaluation.score,body.case_id,answer)
    conn=await api.control(config)
    try:
        async with conn.transaction():
            await conn.fetchval("SELECT id FROM public.organizations WHERE id=$1 FOR UPDATE",org_id)
            await settings._admin(conn,org_id,actor)
            current=await conn.fetchrow("""SELECT provider,model,account_id,encrypted_key,key_version,revision
                FROM morphy_private.workspace_ai_provider WHERE org_id=$1 FOR UPDATE""",org_id)
            if not current or dict(current)!=snapshot:
                raise HTTPException(409,"Provider configuration changed.")
            row=await conn.fetchrow("""INSERT INTO morphy_private.workspace_ai_evaluations
                (org_id,provider,model,config_revision,case_id,outcome,latency_ms,payload_sha256)
                VALUES($1,$2,$3,$4,$5,$6,$7,$8)
                RETURNING id,provider,model,config_revision,case_id,outcome,latency_ms,created_at""",
                org_id,snapshot["provider"],snapshot["model"],snapshot["revision"],body.case_id,
                outcome,latency,expected.receipt.payload_sha256)
            await conn.execute("""DELETE FROM morphy_private.workspace_ai_evaluations WHERE org_id=$1 AND id IN
                (SELECT id FROM morphy_private.workspace_ai_evaluations WHERE org_id=$1
                 ORDER BY created_at DESC,id DESC OFFSET $2)""",org_id,HISTORY_LIMIT)
            await conn.execute("SELECT morphy_private.log($1,'ai.provider_evaluated',$1)",org_id)
            return {**_public(row),"synthetic_only":True,"inference_enabled":False}
    finally:
        await conn.close()
