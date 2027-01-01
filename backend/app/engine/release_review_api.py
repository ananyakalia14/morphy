"""Opt-in admin-owned release review proposals. No approval or dispatch endpoint."""
import os
from typing import Annotated
from uuid import UUID

import asyncpg
from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field, StrictBool
from starlette.concurrency import run_in_threadpool

from . import api, job_auth, result_api, release_review, export_codec

router=APIRouter(prefix="/api/v2",tags=["Staging result release reviews"],route_class=api.EngineRoute)
Revision=Annotated[int,Field(strict=True,ge=0,le=2147483646)]
Position=Annotated[int,Field(strict=True,ge=0,le=255)]


def enabled():
    result_api.privacy_preview_enabled()
    if os.getenv("MORPHY_RELEASE_REVIEW_STAGING")!="1":
        raise HTTPException(503,"Release review configuration disabled.")


class Proposal(BaseModel):
    model_config=ConfigDict(extra="forbid")
    expected_revision:Revision
    output_positions:list[Position]=Field(min_length=1,max_length=256)
    request_row_cardinality:StrictBool


class Revocation(BaseModel):
    model_config=ConfigDict(extra="forbid")
    expected_revision:Revision


async def admin(conn,org,actor,*,lock=False):
    if lock and not await conn.fetchval("SELECT id FROM public.organizations WHERE id=$1 FOR UPDATE",org):
        raise result_api.unavailable()
    await conn.execute("SELECT set_config('request.jwt.claim.sub',$1,true)",str(actor))
    try:
        await conn.execute("SELECT morphy_private.require_admin($1)",org)
    except asyncpg.InsufficientPrivilegeError:
        raise result_api.unavailable() from None


async def read_review(conn,org,job,actor):
    return await conn.fetchrow("""SELECT status,revision,updated_at FROM morphy_private.privacy_release_reviews
          WHERE org_id=$1 AND job_id=$2 AND actor_id=$3""",org,job,actor)


def public_status(row):
    return {"status":row["status"] if row else "not_configured",
            "revision":row["revision"] if row else 0,
            "release_enabled":False,"requires_independent_approval":True}


def check_revision(row,expected):
    if (row["revision"] if row else 0)!=expected:
        raise HTTPException(409,"Release review changed.")


@router.get("/jobs/{job_id}/release-review")
async def get_review(job_id:UUID,org_id:UUID,response:Response,_=Depends(enabled),
                     actor=Depends(api.identity),config=Depends(api.settings)):
    response.headers.update(result_api.HEADERS)
    conn=await api.control(config)
    try:
        async with conn.transaction():
            await admin(conn,org_id,actor,lock=True)
            await result_api.manifest(conn,actor,org_id,job_id)
            return public_status(await read_review(conn,org_id,job_id,actor))
    finally:
        await conn.close()


@router.put("/jobs/{job_id}/release-review")
async def propose(job_id:UUID,org_id:UUID,body:Proposal,response:Response,_=Depends(enabled),
                  actor=Depends(api.identity),config=Depends(api.settings)):
    response.headers.update(result_api.HEADERS)
    # Admin check before any schema reflection or result access.
    conn=await api.control(config)
    try:
        async with conn.transaction():
            await admin(conn,org_id,actor,lock=True)
            check_revision(await read_review(conn,org_id,job_id,actor),body.expected_revision)
    finally:
        await conn.close()
    row,prepared=await result_api.initial_manifest(config,actor,org_id,job_id,include_privacy_assessment=True)
    payload=await result_api.checked_bytes(row)
    try:
        positions=await run_in_threadpool(release_review.candidate_positions,payload,
                 prepared.privacy_assessment,tuple(body.output_positions),body.request_row_cardinality)
    except (release_review.ReviewDenied,export_codec.ExportError):
        raise HTTPException(422,"Result is not eligible for this review proposal.") from None
    binding=job_auth.keyed(config.encryption_key,b"release-review",
        release_review.binding_fields(row,positions,body.request_row_cardinality))
    conn=await api.control(config)
    try:
        async with conn.transaction():
            await admin(conn,org_id,actor,lock=True)
            await result_api.final_check(conn,config,actor,org_id,job_id,row,prepared)
            old=await read_review(conn,org_id,job_id,actor)
            check_revision(old,body.expected_revision)
            saved=await conn.fetchrow("""INSERT INTO morphy_private.privacy_release_reviews AS r
                (org_id,job_id,actor_id,manifest_epoch,binding_hmac,output_positions,request_row_cardinality,status,revision)
                VALUES($1,$2,$3,$4,$5,$6,$7,'proposed',1)
                ON CONFLICT(job_id) DO UPDATE SET manifest_epoch=excluded.manifest_epoch,
                  binding_hmac=excluded.binding_hmac,output_positions=excluded.output_positions,
                  request_row_cardinality=excluded.request_row_cardinality,status='proposed',
                  revision=r.revision+1,updated_at=clock_timestamp()
                WHERE r.org_id=excluded.org_id AND r.actor_id=excluded.actor_id AND r.revision=$8
                RETURNING status,revision,updated_at""",org_id,job_id,actor,row["manifest_epoch"],
                binding,list(positions),body.request_row_cardinality,body.expected_revision)
            if saved is None:
                raise HTTPException(409,"Release review changed.")
            await result_api.audit(conn,org_id,actor,"privacy.release_review_proposed",job_id)
            return public_status(saved)
    finally:
        await conn.close()


@router.post("/jobs/{job_id}/release-review/revoke")
async def revoke(job_id:UUID,org_id:UUID,body:Revocation,response:Response,_=Depends(enabled),
                 actor=Depends(api.identity),config=Depends(api.settings)):
    response.headers.update(result_api.HEADERS)
    conn=await api.control(config)
    try:
        async with conn.transaction():
            await admin(conn,org_id,actor,lock=True)
            old=await read_review(conn,org_id,job_id,actor)
            check_revision(old,body.expected_revision)
            if old is None or old["status"]=="revoked":
                return public_status(old)
            saved=await conn.fetchrow("""UPDATE morphy_private.privacy_release_reviews
                SET status='revoked',revision=revision+1,updated_at=clock_timestamp()
                WHERE org_id=$1 AND job_id=$2 AND actor_id=$3 AND revision=$4
                RETURNING status,revision,updated_at""",org_id,job_id,actor,body.expected_revision)
            if saved is None:
                raise HTTPException(409,"Release review changed.")
            await result_api.audit(conn,org_id,actor,"privacy.release_review_revoked",job_id)
            return public_status(saved)
    finally:
        await conn.close()
