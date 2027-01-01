"""Staging administrator dry-run of the governed release boundary; no data output."""
import hmac
import os
from types import SimpleNamespace
from uuid import UUID

from cryptography.exceptions import InvalidTag
from fastapi import APIRouter,Depends,HTTPException,Response
from pydantic import BaseModel,ConfigDict
from sqlglot.errors import SqlglotError
from starlette.concurrency import run_in_threadpool

from . import api,job_auth,result_api,release_review,release_gate,quota,privacy_exposure_latch
from . import release_review_api as reviews,release_attestation_api as attestations

router=APIRouter(prefix="/api/v2",tags=["Staging release dry run"],route_class=api.EngineRoute)


def enabled():
    attestations.enabled()
    if os.getenv("MORPHY_RELEASE_DRY_RUN_STAGING")!="1":
        raise HTTPException(503,"Release dry run disabled.")


class DryRun(BaseModel):
    model_config=ConfigDict(extra="forbid")
    expected_revision:reviews.Revision


async def _snapshot(conn,config,org,job,actor,revision):
    await reviews.admin(conn,org,actor,lock=True)
    review=await conn.fetchrow("""SELECT * FROM morphy_private.privacy_release_reviews
        WHERE org_id=$1 AND job_id=$2 AND actor_id=$3 AND status='proposed'""",org,job,actor)
    if review is None:
        raise result_api.unavailable()
    review=dict(review)
    reviews.check_revision(review,revision)
    evidence=await conn.fetchrow("""SELECT * FROM morphy_private.release_review_attestations
        WHERE org_id=$1 AND job_id=$2 AND revision=$3 AND proposer_id=$4""",org,job,revision,actor)
    if evidence is None:
        raise result_api.unavailable()
    evidence=dict(evidence)
    reviewer=evidence["reviewer_id"]
    await reviews.admin(conn,org,reviewer)
    current_key=attestations._key(org,reviewer)
    await reviews.admin(conn,org,actor)
    row=await result_api.manifest(conn,actor,org,job)
    binding=job_auth.keyed(config.encryption_key,b"release-review",
        release_review.binding_fields(row,tuple(review["output_positions"]),review["request_row_cardinality"]))
    if not hmac.compare_digest(binding,review["binding_hmac"]):
        raise result_api.unavailable()
    try:
        release_gate.verify_evidence(job_auth.key_for(config.encryption_key,b"release-attestation"),
                                     review,evidence,current_key,await attestations._now(conn))
    except release_gate.GateDenied:
        raise result_api.unavailable() from None
    if await conn.fetchval("""SELECT EXISTS(SELECT 1 FROM morphy_private.privacy_release_gate_attempts
        WHERE job_id=$1 AND revision=$2)""",job,revision):
        raise HTTPException(409,"Release dry run already evaluated.")
    return review,evidence,row


@router.post("/jobs/{job_id}/release-review/dry-run")
async def dry_run(job_id:UUID,org_id:UUID,body:DryRun,response:Response,_=Depends(enabled),
                  actor=Depends(api.identity),config=Depends(api.settings)):
    response.headers.update(result_api.HEADERS)
    conn=await api.control(config)
    try:
        async with conn.transaction():
            review,evidence,row=await _snapshot(conn,config,org_id,job_id,actor,body.expected_revision)
    finally:
        await conn.close()
    # Mandatory actor quota before re-reflection and artifact decryption.
    await quota._enforce(config,org_id,actor,"result_read")
    try:
        prepared=await job_auth.verify_job(config,SimpleNamespace(**row),include_privacy_assessment=True)
    except (HTTPException,ValueError,PermissionError,TypeError,KeyError,InvalidTag,SqlglotError):
        raise result_api.unavailable() from None
    payload=await result_api.checked_bytes(row)
    decision=await run_in_threadpool(release_gate.evaluate,payload,prepared.privacy_assessment,review)
    conn=await api.control(config)
    try:
        async with conn.transaction():
            fresh,proof,_row=await _snapshot(conn,config,org_id,job_id,actor,body.expected_revision)
            if fresh!=review or proof!=evidence:
                raise HTTPException(409,"Release review changed.")
            await result_api.final_check(conn,config,actor,org_id,job_id,row,prepared)
            await reviews.admin(conn,org_id,actor)
            try:
                release_gate.verify_evidence(job_auth.key_for(config.encryption_key,b"release-attestation"),
                    fresh,proof,attestations._key(org_id,proof["reviewer_id"]),await attestations._now(conn))
            except release_gate.GateDenied:
                raise result_api.unavailable() from None
            # Reserve once per workspace, across all sources/actors/revisions.
            # A denial consumes the slot too; the decision and reservation
            # commit atomically, and a failed transaction rolls both back.
            decision=await privacy_exposure_latch.consume_evaluation(conn,org_id,decision)
            saved=await conn.fetchval("""INSERT INTO morphy_private.privacy_release_gate_attempts
                (org_id,job_id,revision,actor_id,disposition) VALUES($1,$2,$3,$4,$5)
                ON CONFLICT(job_id,revision) DO NOTHING RETURNING revision""",
                org_id,job_id,body.expected_revision,actor,decision)
            if saved is None:
                raise HTTPException(409,"Release dry run already evaluated.")
            await result_api.audit(conn,org_id,actor,"privacy.release_gate_evaluated",job_id)
            return {"status":decision,"revision":saved,"release_enabled":False}
    finally:
        await conn.close()
