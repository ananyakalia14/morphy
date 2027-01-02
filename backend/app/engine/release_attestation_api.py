"""Independent, signed review evidence. No active release grant."""
import hmac
import os
from types import SimpleNamespace
from uuid import UUID

from cryptography.exceptions import InvalidTag
from fastapi import APIRouter,Depends,HTTPException,Response
from pydantic import BaseModel,ConfigDict,Field
from sqlglot.errors import SqlglotError

from . import api,job_auth,result_api,release_review,quota,release_review_api as reviews
from . import release_attestation as attestation

router=APIRouter(prefix="/api/v2",tags=["Staging independent release review"],route_class=api.EngineRoute)


def enabled():
    reviews.enabled()
    if os.getenv("MORPHY_RELEASE_ATTESTATION_STAGING")!="1":
        raise HTTPException(503,"Independent release review disabled.")


class Proof(BaseModel):
    model_config=ConfigDict(extra="forbid")
    challenge:str=Field(min_length=1,max_length=10924)
    signature:str=Field(min_length=1,max_length=88)


def _key(org,actor):
    try:
        return attestation.reviewer_key(os.getenv("MORPHY_RELEASE_REVIEWER_KEYS",""),org,actor)
    except attestation.AttestationDenied:
        raise result_api.unavailable() from None


async def _snapshot(conn,config,org,job,reviewer):
    await reviews.admin(conn,org,reviewer,lock=True)
    key=_key(org,reviewer)
    review=await conn.fetchrow("""SELECT * FROM morphy_private.privacy_release_reviews
       WHERE org_id=$1 AND job_id=$2 AND status='proposed' AND actor_id<>$3""",org,job,reviewer)
    if review is None:
        raise result_api.unavailable()
    review=dict(review)
    # Both administrators must still be authorized, and the original job owner
    # must retain access; do not confer job visibility on the reviewer.
    owner=review["actor_id"]
    await reviews.admin(conn,org,owner)
    row=await result_api.manifest(conn,owner,org,job)
    binding=job_auth.keyed(config.encryption_key,b"release-review",
        release_review.binding_fields(row,tuple(review["output_positions"]),review["request_row_cardinality"]))
    if not hmac.compare_digest(binding,review["binding_hmac"]):
        raise result_api.unavailable()
    await reviews.admin(conn,org,reviewer)
    if await conn.fetchval("""SELECT EXISTS(SELECT 1 FROM morphy_private.release_review_attestations
        WHERE job_id=$1 AND revision=$2)""",job,review["revision"]):
        raise HTTPException(409,"Release review already attested.")
    return review,row,key


async def _now(conn):
    return await conn.fetchval("SELECT floor(extract(epoch FROM clock_timestamp()))::bigint")


@router.post("/jobs/{job_id}/release-review/challenge")
async def challenge(job_id:UUID,org_id:UUID,response:Response,_=Depends(enabled),
                    actor=Depends(api.identity),config=Depends(api.settings)):
    response.headers.update(result_api.HEADERS)
    conn=await api.control(config)
    try:
        async with conn.transaction():
            review,row,key=await _snapshot(conn,config,org_id,job_id,actor)
            token=attestation.issue(job_auth.key_for(config.encryption_key,b"release-attestation"),
                                    review,actor,key,await _now(conn))
            return {"challenge":token,"expires_in_seconds":attestation.TTL,"release_enabled":False}
    finally:
        await conn.close()


def _verify(config,review,actor,key,body,now):
    try:
        return attestation.verify(job_auth.key_for(config.encryption_key,b"release-attestation"),
                                  review,actor,key,body.challenge,body.signature,now)
    except attestation.AttestationDenied:
        raise HTTPException(422,"Release review attestation unavailable.") from None


@router.post("/jobs/{job_id}/release-review/attest")
async def attest(job_id:UUID,org_id:UUID,body:Proof,response:Response,_=Depends(enabled),
                 actor=Depends(api.identity),config=Depends(api.settings)):
    response.headers.update(result_api.HEADERS)
    conn=await api.control(config)
    try:
        async with conn.transaction():
            review,row,key=await _snapshot(conn,config,org_id,job_id,actor)
            _verify(config,review,actor,key,body,await _now(conn))
    finally:
        await conn.close()
    # Signature is checked before costly reflection. Reauthorize the exact
    # original job under its owner's current credentials and policy.
    await quota._enforce(config,org_id,actor,"result_read")
    try:
        prepared=await job_auth.verify_job(config,SimpleNamespace(**row))
    except (HTTPException,ValueError,PermissionError,TypeError,KeyError,InvalidTag,SqlglotError):
        raise result_api.unavailable() from None
    conn=await api.control(config)
    try:
        async with conn.transaction():
            fresh,_manifest,key_now=await _snapshot(conn,config,org_id,job_id,actor)
            if fresh!=review or key_now!=key:
                raise HTTPException(409,"Release review changed.")
            await result_api.final_check(conn,config,review["actor_id"],org_id,job_id,row,prepared)
            await reviews.admin(conn,org_id,actor)
            raw,signature=_verify(config,fresh,actor,key_now,body,await _now(conn))
            saved=await conn.fetchval("""INSERT INTO morphy_private.release_review_attestations
                (job_id,org_id,revision,proposer_id,reviewer_id,challenge,signature,reviewer_public_key)
                VALUES($1,$2,$3,$4,$5,$6,$7,$8) ON CONFLICT(job_id,revision) DO NOTHING RETURNING revision""",
                job_id,org_id,fresh["revision"],fresh["actor_id"],actor,raw,signature,key_now)
            if saved is None:
                raise HTTPException(409,"Release review already attested.")
            await result_api.audit(conn,org_id,actor,"privacy.release_review_attested",job_id)
            return {"status":"attested","revision":saved,"release_enabled":False}
    finally:
        await conn.close()


@router.get("/jobs/{job_id}/release-review/attestations/verify")
async def verify_attestation(job_id:UUID,org_id:UUID,response:Response,_=Depends(enabled),
                             actor=Depends(api.identity),config=Depends(api.settings)):
    """Independently verify stored attestation evidence against current keys & binding.

    Read-only evidence check only; never returns raw challenge, signature, SQL,
    or public key material, and never enables release.
    """
    response.headers.update(result_api.HEADERS)
    conn=await api.control(config)
    try:
        async with conn.transaction():
            await reviews.admin(conn,org_id,actor,lock=True)
            review=await conn.fetchrow("""SELECT * FROM morphy_private.privacy_release_reviews
                WHERE org_id=$1 AND job_id=$2""",org_id,job_id)
            if review is None:
                raise result_api.unavailable()
            review=dict(review)
            evidence=await conn.fetchrow("""SELECT * FROM morphy_private.release_review_attestations
                WHERE org_id=$1 AND job_id=$2 AND revision=$3""",org_id,job_id,review["revision"])
            if evidence is None:
                return {"verified":False,"revision":review["revision"],
                        "reason_code":"no_attestation_for_revision","release_enabled":False}
            evidence=dict(evidence)
            try:
                owner=review["actor_id"]
                await reviews.admin(conn,org_id,owner)
                await reviews.admin(conn,org_id,evidence["reviewer_id"])
                row=await result_api.manifest(conn,owner,org_id,job_id)
                binding=job_auth.keyed(config.encryption_key,b"release-review",
                    release_review.binding_fields(row,tuple(review["output_positions"]),review["request_row_cardinality"]))
                if not hmac.compare_digest(binding,review["binding_hmac"]):
                    raise attestation.AttestationDenied()
                fingerprint=attestation.verify_stored_evidence(
                    job_auth.key_for(config.encryption_key,b"release-attestation"),
                    review,evidence,os.getenv("MORPHY_RELEASE_REVIEWER_KEYS",""))
                return {"verified":True,"revision":review["revision"],
                        "reviewer_key_fingerprint":fingerprint,"release_enabled":False}
            except (attestation.AttestationDenied,HTTPException):
                return {"verified":False,"revision":review["revision"],
                        "reason_code":"attestation_invalid_or_stale","release_enabled":False}
    finally:
        await conn.close()
