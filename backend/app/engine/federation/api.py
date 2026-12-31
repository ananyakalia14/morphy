"""Staging-only authenticated federation API; intentionally separate from SQL v2."""
from __future__ import annotations

import asyncio
import hmac
import os
from typing import Literal
from uuid import UUID

import asyncpg
from fastapi import APIRouter,Depends,Header,HTTPException,Query,Response
from pydantic import BaseModel,ConfigDict,Field,StrictBool
from starlette.concurrency import run_in_threadpool

from .. import api,export_codec,jobs_api,quota,result_api
from .authorization import (
    FederationAuthorizationDenied,_check_saved_access,_load_locked,_snapshot,_read_access,
    approve_prepared,prepare_for_approval,prepared_preview,
)
from .bridge import _default_adapter_factory
from .codec import FederationError
from sqlglot.errors import SqlglotError
from .envelope import EnvelopeBinding,JOB_KIND,KEY_VERSION,unseal_snapshot
from .plan import parse_plan
from .submission import submit_prepared,verify_durable_rows

router=APIRouter(prefix="/api/v2/federation",tags=["Staging federation"],route_class=api.EngineRoute)


def enabled():
    jobs_api.enabled()
    if os.getenv("MORPHY_FEDERATION_STAGING")!="1":
        raise HTTPException(503,"Federation is disabled.")


def results_enabled():
    enabled()
    result_api.enabled()


def unavailable():
    return HTTPException(404,"Federation request unavailable.")


class Scoped(BaseModel):
    model_config=ConfigDict(extra="forbid")
    org_id:UUID


class Prepare(Scoped):
    plan:dict=Field(repr=False)


class Confirm(Scoped):
    confirm:StrictBool


@router.post("/preparations",status_code=201)
async def prepare(body:Prepare,response:Response,_=Depends(enabled),actor=Depends(api.identity),config=Depends(api.settings)):
    response.headers.update(result_api.HEADERS)
    try:
        plan=parse_plan(body.plan)
    except (ValueError,TypeError,KeyError):
        raise HTTPException(422,"Invalid federation plan.") from None
    try:
        prepared=await prepare_for_approval(config,body.org_id,actor,plan)
        return await prepared_preview(config,body.org_id,actor,prepared.approval_id)
    except FederationAuthorizationDenied:
        raise unavailable() from None


@router.get("/preparations/{approval_id}")
async def preview(approval_id:UUID,org_id:UUID,response:Response,_=Depends(enabled),actor=Depends(api.identity),config=Depends(api.settings)):
    response.headers.update(result_api.HEADERS)
    try:
        return await prepared_preview(config,org_id,actor,approval_id)
    except FederationAuthorizationDenied:
        raise unavailable() from None


@router.post("/preparations/{approval_id}/approve")
async def approve(approval_id:UUID,body:Confirm,response:Response,_=Depends(enabled),actor=Depends(api.identity),config=Depends(api.settings)):
    response.headers.update(result_api.HEADERS)
    if body.confirm is not True:
        raise HTTPException(422,"Explicit confirmation required.")
    try:
        return await approve_prepared(config,body.org_id,actor,approval_id)
    except FederationAuthorizationDenied:
        raise unavailable() from None


@router.post("/preparations/{approval_id}/submit",status_code=202)
async def submit(approval_id:UUID,body:Scoped,response:Response,
                 idempotency_key:str=Header(alias="Idempotency-Key",min_length=8,max_length=128),
                 _=Depends(enabled),actor=Depends(api.identity),config=Depends(api.settings)):
    response.headers.update(result_api.HEADERS)
    try:
        return await submit_prepared(config,body.org_id,actor,approval_id,idempotency_key)
    except FederationAuthorizationDenied:
        raise unavailable() from None


async def _visible(conn,config,org,actor,jid):
    """Only the original actor with BOTH current source authorizations."""
    if not await conn.fetchval("SELECT id FROM public.organizations WHERE id=$1 FOR UPDATE",org):
        raise unavailable()
    await conn.execute("SELECT set_config('request.jwt.claim.sub',$1,true)",str(actor))
    row=await conn.fetchrow(
        """SELECT * FROM morphy_private.query_jobs
           WHERE id=$1 AND org_id=$2 AND actor_id=$3 AND job_kind='federation_v1'
             AND key_version='job-aesgcm-v2' FOR UPDATE""",jid,org,actor)
    if row is None:
        raise unavailable()
    sources=await conn.fetch("SELECT database_id FROM morphy_private.job_sources WHERE org_id=$1 AND job_id=$2 ORDER BY source_role",org,jid)
    if len(sources)!=2:
        raise unavailable()
    try:
        binding=EnvelopeBinding(str(jid),str(org),str(actor),JOB_KIND,str(row["database_id"]),
                                tuple(str(s["database_id"]) for s in sources))
        snapshot=unseal_snapshot(config.encryption_key,binding,bytes(row["request_ciphertext"]),key_version=KEY_VERSION)
        await verify_durable_rows(conn,row,snapshot)
        accesses=await _load_locked(conn,config,org,actor,snapshot.plan)
        _check_saved_access(accesses,snapshot)
        return row,snapshot
    except (ValueError,TypeError,KeyError,asyncpg.InsufficientPrivilegeError):
        raise unavailable() from None
    except HTTPException as exc:
        if exc.status_code==503:
            raise
        raise unavailable() from None


def _public(row):
    return {k:row[k] for k in (*jobs_api.PUBLIC_FIELDS,"job_kind")}


@router.get("/jobs/{job_id}")
async def status(job_id:UUID,org_id:UUID,response:Response,_=Depends(enabled),actor=Depends(api.identity),config=Depends(api.settings)):
    response.headers.update(result_api.HEADERS)
    conn=await api.control(config)
    try:
        async with conn.transaction():
            row,_snapshot0=await _visible(conn,config,org_id,actor,job_id)
            return _public(row)
    finally:
        await conn.close()


@router.post("/jobs/{job_id}/cancel")
async def cancel(job_id:UUID,body:Scoped,response:Response,_=Depends(enabled),actor=Depends(api.identity),config=Depends(api.settings)):
    response.headers.update(result_api.HEADERS)
    conn=await api.control(config)
    try:
        async with conn.transaction():
            await _visible(conn,config,body.org_id,actor,job_id)
            changed=await conn.fetchval("SELECT morphy_private.cancel_query_job($1,$2,$3)",job_id,body.org_id,actor)
            if changed:
                await result_api.audit(conn,body.org_id,actor,"federation.cancel_requested",job_id)
            row,_snapshot0=await _visible(conn,config,body.org_id,actor,job_id)
            return _public(row)
    finally:
        await conn.close()


async def _manifest(conn,config,org,actor,jid):
    row,snapshot=await _visible(conn,config,org,actor,jid)
    if row["state"]!="SUCCEEDED" or row["cancel_requested"]:
        raise unavailable()
    artifact=await conn.fetchrow(
        """SELECT object_key,plaintext_sha256,ciphertext_sha256,plaintext_bytes,ciphertext_bytes,
           content_type,key_version AS result_key_version,expires_at,lease_epoch AS manifest_epoch
           FROM morphy_private.result_manifests WHERE job_id=$1 AND org_id=$2 AND lease_epoch=$3
            AND expires_at>clock_timestamp() AND content_type='application/json'""",jid,org,row["lease_epoch"])
    if artifact is None:
        raise unavailable()
    return {**dict(row),**dict(artifact)},snapshot


async def _read_result(config,org,actor,jid,format):
    conn=await api.control(config)
    try:
        async with conn.transaction():
            row,snapshot=await _manifest(conn,config,org,actor,jid)
    finally:
        await conn.close()
    # Mandatory even with the optional legacy quota flag disabled. Shared
    # result/export categories bound the combined load across SQL and federation.
    await quota._enforce(config,org,actor,"export" if format else "result_read")
    # Fresh reflection before reading any result artifact; no source data reads.
    try:
        async with asyncio.timeout(snapshot.plan.limits.timeout_seconds):
            accesses=await _read_access(config,org,actor,snapshot.plan)
            _check_saved_access(accesses,snapshot)
            fresh=await _snapshot(org,actor,snapshot.plan,accesses,_default_adapter_factory)
            if not hmac.compare_digest(snapshot.snapshot_digest(),fresh.snapshot_digest()):
                raise unavailable()
    except (ValueError,TypeError,KeyError,OSError,TimeoutError,asyncpg.PostgresError,FederationError,SqlglotError):
        raise unavailable() from None
    payload=await result_api.checked_bytes(row)
    try:
        if format:
            payload=await run_in_threadpool(export_codec.convert,payload,format)
        else:
            await run_in_threadpool(export_codec.decode_result,payload)
    except ImportError:
        raise HTTPException(503,"Export format unavailable.") from None
    except (export_codec.ExportError,ValueError,TypeError,OverflowError,UnicodeError):
        raise HTTPException(422,"Invalid result or export envelope.") from None
    conn=await api.control(config)
    try:
        async with conn.transaction():
            current,current_snapshot=await _manifest(conn,config,org,actor,jid)
            if current_snapshot.snapshot_digest()!=snapshot.snapshot_digest() or any(
                current[f]!=row[f] for f in result_api.MANIFEST_FIELDS):
                raise unavailable()
            await result_api.audit(conn,org,actor,"federation.export_read" if format else "federation.result_read",jid)
    finally:
        await conn.close()
    headers=dict(result_api.HEADERS)
    mime="application/json"
    if format:
        mime="text/csv" if format=="csv" else "application/vnd.apache.parquet"
        headers["Content-Disposition"]=f'attachment; filename="morphy-federation.{format}"'
    return Response(payload,media_type=mime,headers=headers)


@router.get("/jobs/{job_id}/results")
async def result(job_id:UUID,org_id:UUID,_=Depends(results_enabled),actor=Depends(api.identity),config=Depends(api.settings)):
    return await _read_result(config,org_id,actor,job_id,None)


@router.get("/jobs/{job_id}/export")
async def export(job_id:UUID,org_id:UUID,format:Literal["csv","parquet"]=Query("csv"),
                 _=Depends(results_enabled),actor=Depends(api.identity),config=Depends(api.settings)):
    return await _read_result(config,org_id,actor,job_id,format)
