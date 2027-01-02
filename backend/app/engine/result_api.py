"""Private, opt-in result and export API. No public object URLs or raw keys."""
import base64
import binascii
import hashlib
import hmac
import json
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Literal
from uuid import UUID

from cryptography.exceptions import InvalidTag
from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, ConfigDict
from sqlglot.errors import SqlglotError
from starlette.concurrency import run_in_threadpool

from . import api, job_auth, jobs_api, export_codec, quota, privacy_results

router = APIRouter(prefix="/api/v2", tags=["Private results"], route_class=api.EngineRoute)
HEADERS = {"Cache-Control":"private, no-store", "Pragma":"no-cache",
           "X-Content-Type-Options":"nosniff", "Content-Security-Policy":"default-src 'none'"}
MANIFEST_FIELDS=("object_key","plaintext_sha256","ciphertext_sha256","plaintext_bytes",
                 "ciphertext_bytes","content_type","result_key_version","expires_at","manifest_epoch")


def enabled():
    jobs_api.enabled()
    if os.getenv("MORPHY_RESULTS_ENABLED")!="1":
        raise HTTPException(503,"Private results are disabled.")


def unavailable():
    return HTTPException(404,"Result unavailable.")


def storage():
    # Lazy import permits independent review from the storage PR. API and worker
    # must share an explicitly configured private volume and independent key.
    try:
        from .results.store import LocalEncryptedStore
        root=Path(os.environ["MORPHY_RESULT_ROOT"])
        key=base64.b64decode(os.environ["MORPHY_RESULT_KEY"],altchars=b"-_",validate=True)
        if not root.is_absolute() or not root.is_dir() or len(key)!=32:
            raise ValueError("Invalid private result configuration")
        return LocalEncryptedStore(root,key,key_version=os.getenv("MORPHY_RESULT_KEY_VERSION","aesgcm-v1"))
    except (ImportError,ValueError,KeyError,OSError,binascii.Error):
        raise HTTPException(503,"Private result storage unavailable.") from None


def result_aad(row):
    return job_auth.canonical(["morphy-result-v1",str(row["org_id"]),str(row["id"]),
                              row["object_key"],row["manifest_epoch"]])


async def manifest(conn, actor, org_id, identifier, *, export=False):
    await jobs_api.identity_context(conn,actor)
    joined=" JOIN morphy_private.result_exports e ON e.job_id=j.id" if export else ""
    match="e.id=$3" if export else "j.id=$3"
    extras=",e.id AS export_id,e.format AS export_format" if export else ""
    row=await conn.fetchrow(
        f"""SELECT j.*, m.object_key,m.plaintext_sha256,m.ciphertext_sha256,
        m.plaintext_bytes,m.ciphertext_bytes,m.content_type,m.key_version AS result_key_version,
        m.expires_at,m.lease_epoch AS manifest_epoch {extras}
        FROM morphy_private.query_jobs j
        JOIN morphy_private.result_manifests m ON m.job_id=j.id AND m.org_id=j.org_id
        {joined}
        WHERE {jobs_api.VISIBLE} AND {match}
          AND j.state='SUCCEEDED' AND NOT j.cancel_requested
          AND m.lease_epoch=j.lease_epoch AND m.expires_at>clock_timestamp()
        """,actor,org_id,identifier)
    if not row or row["content_type"]!="application/json":
        raise unavailable()
    return dict(row)


async def initial_manifest(config,actor,org_id,identifier,*,export=False,operation="result_read",include_privacy_assessment=False):
    conn=await api.control(config)
    try:
        async with conn.transaction():
            row=await manifest(conn,actor,org_id,identifier,export=export)
    finally:
        await conn.close()
    await quota.enforce(config, org_id, actor, "export" if export else operation)
    try:
        job=SimpleNamespace(**row)
        prepared=(await job_auth.verify_job(config,job,include_privacy_assessment=True)
                  if include_privacy_assessment else await job_auth.verify_job(config,job))
    except (HTTPException, ValueError, PermissionError, TypeError, KeyError, InvalidTag, SqlglotError):
        # Revoked, changed or invalid jobs are not downloadable; no plan oracle.
        raise unavailable() from None
    return row,prepared


async def checked_bytes(row):
    try:
        store=storage()
        payload=await store.get_decrypted(row["object_key"],
            expected_plaintext_sha256=row["plaintext_sha256"],
            expected_ciphertext_sha256=row["ciphertext_sha256"],
            key_version=row["result_key_version"],aad=result_aad(row))
        if (not isinstance(payload,bytes) or len(payload)!=row["plaintext_bytes"]
            or len(payload)>min(job_auth.MAX_BYTES,row["max_result_bytes"])
            or not hmac.compare_digest(hashlib.sha256(payload).hexdigest(),row["plaintext_sha256"])):
            raise ValueError("Manifest mismatch")
        return payload
    except HTTPException:
        raise
    except Exception:
        # Storage implementations may throw filesystem/crypto/metadata exceptions.
        # Never expose paths, digests, object names or potentially sensitive payload.
        raise HTTPException(502,"Result artifact unavailable or invalid.") from None


async def final_check(conn,config,actor,org,identifier,row,prepared,*,export=False):
    # Acquire the organization lock before fetching credentials/policy anew.
    source=await job_auth.source_in_transaction(conn,config,actor,row["database_id"],org,lock=True)
    if (source.dialect!=prepared.source.dialect or
        source.credential_hash!=prepared.source.credential_hash or
        job_auth.policy_digest(source.policy)!=prepared.policy_version):
        raise unavailable()
    fresh=await manifest(conn,actor,org,identifier,export=export)
    if (fresh["id"]!=row["id"] or fresh["plan_hash"]!=row["plan_hash"]
        or any(fresh[f]!=row[f] for f in MANIFEST_FIELDS)
        or (export and fresh["export_format"]!=row["export_format"])):
        raise unavailable()
    return fresh


async def audit(conn,org,actor,action,job_id):
    await conn.execute("INSERT INTO public.audit_events(org_id,actor_id,action,subject_id) VALUES($1,$2,$3,$4)",
                       org,actor,action,job_id)


@router.get("/jobs/{job_id}/results")
async def get_result(job_id:UUID,org_id:UUID,_=Depends(enabled),
                     actor=Depends(api.identity),config=Depends(api.settings)):
    row,prepared=await initial_manifest(config,actor,org_id,job_id)
    payload=await checked_bytes(row)
    try:
        await run_in_threadpool(export_codec.decode_result,payload)
    except export_codec.ExportError:
        raise HTTPException(502,"Invalid result envelope.") from None
    conn=await api.control(config)
    try:
        async with conn.transaction():
            await final_check(conn,config,actor,org_id,job_id,row,prepared)
            await audit(conn,org_id,actor,"job.result_read",job_id)
    finally:
        await conn.close()
    return Response(payload,media_type="application/json",headers=HEADERS)


def privacy_preview_enabled():
    enabled()
    if os.getenv("MORPHY_RESULT_PREVIEW_STAGING")!="1" or os.getenv("VERCEL"):
        raise HTTPException(503,"External result privacy preview is disabled.")


@router.get("/jobs/{job_id}/privacy-preview")
async def privacy_preview(job_id:UUID,org_id:UUID,_=Depends(privacy_preview_enabled),
                          actor=Depends(api.identity),config=Depends(api.settings)):
    # Exactly the same authorization, integrity, quota and revocation checks
    # as ordinary result reads. No external client can supply classifications.
    row,prepared=await initial_manifest(config,actor,org_id,job_id,include_privacy_assessment=True)
    payload=await checked_bytes(row)
    try:
        # Advisory metadata is not a release grant, even for NONE classifications.
        safe=await run_in_threadpool(privacy_results.protect_assessed_result,payload,
                                     prepared.privacy_assessment)
    except (export_codec.ExportError,privacy_results.ResultPrivacyError):
        raise HTTPException(502,"Invalid result envelope.") from None
    conn=await api.control(config)
    try:
        async with conn.transaction():
            await final_check(conn,config,actor,org_id,job_id,row,prepared)
            receipt_id=await record_privacy_receipt(conn,row,actor,safe)
            await audit(conn,org_id,actor,"job.result_privacy_preview",job_id)
    finally:
        await conn.close()
    return Response(safe.body,media_type="application/json",headers={**HEADERS,
        "X-Morphy-Privacy-Policy":safe.policy_version,
        "X-Morphy-Privacy-SHA256":safe.sha256,"X-Morphy-Privacy-Receipt-ID":str(receipt_id)})


async def record_privacy_receipt(conn,row,actor,safe):
    # Deduplicate identical withheld previews per actor/artifact revision.
    # Called only after the final locked current-policy check.
    if (json.loads(safe.body)!={"status":"withheld","columns":[],"rows":[]} or
        not hmac.compare_digest(hashlib.sha256(safe.body).hexdigest(),safe.sha256)):
        raise HTTPException(503,"Privacy receipt unavailable.")
    params=(row["id"],row["org_id"],actor,row["manifest_epoch"],safe.policy_version,safe.sha256)
    receipt_id=await conn.fetchval("""INSERT INTO morphy_private.result_privacy_receipts
        (job_id,org_id,actor_id,manifest_epoch,policy_version,response_sha256,disposition)
        VALUES($1,$2,$3,$4,$5,$6,'withheld')
        ON CONFLICT(job_id,actor_id,manifest_epoch,policy_version,response_sha256)
        DO NOTHING RETURNING id""",*params)
    if receipt_id is None:
        receipt_id=await conn.fetchval("""SELECT id FROM morphy_private.result_privacy_receipts
            WHERE job_id=$1 AND org_id=$2 AND actor_id=$3 AND manifest_epoch=$4
              AND policy_version=$5 AND response_sha256=$6""",*params)
    if receipt_id is None:
        raise HTTPException(503,"Privacy receipt unavailable.")
    return receipt_id


@router.get("/jobs/{job_id}/privacy-receipts/{receipt_id}")
async def get_privacy_receipt(job_id:UUID,receipt_id:UUID,org_id:UUID,
                              response:Response,_=Depends(privacy_preview_enabled),
                              actor=Depends(api.identity),config=Depends(api.settings)):
    row,prepared=await initial_manifest(config,actor,org_id,job_id)
    conn=await api.control(config)
    try:
        async with conn.transaction():
            fresh=await final_check(conn,config,actor,org_id,job_id,row,prepared)
            record=await conn.fetchrow("""SELECT id,job_id,org_id,policy_version,response_sha256,
                    disposition,prepared_at FROM morphy_private.result_privacy_receipts
                WHERE id=$1 AND job_id=$2 AND org_id=$3 AND actor_id=$4 AND manifest_epoch=$5
                """,receipt_id,job_id,org_id,actor,fresh["manifest_epoch"])
            if not record:
                raise unavailable()
            await audit(conn,org_id,actor,"job.privacy_receipt_read",job_id)
    finally:
        await conn.close()
    response.headers.update(HEADERS)
    return {**dict(record),"event":"preview_prepared"}


class ExportRequest(BaseModel):
    model_config=ConfigDict(extra="forbid")
    org_id:UUID
    job_id:UUID
    format:Literal["csv","parquet"]


@router.post("/exports",status_code=201)
async def create_export(body:ExportRequest,response:Response,_=Depends(enabled),
                        actor=Depends(api.identity),config=Depends(api.settings)):
    response.headers.update(HEADERS)
    row,prepared=await initial_manifest(config,actor,body.org_id,body.job_id,operation="export")
    # Check artifact integrity before issuing a conversion handle. Do not persist
    # plaintext or promise conversion completion; download converts on demand.
    payload=await checked_bytes(row)
    try:
        await run_in_threadpool(export_codec.decode_result,payload)
        if body.format=="parquet":
            import pyarrow.parquet
    except ImportError:
        raise HTTPException(503,"Parquet support unavailable.") from None
    except export_codec.ExportError:
        raise HTTPException(502,"Invalid result envelope.") from None
    conn=await api.control(config)
    try:
        async with conn.transaction():
            fresh=await final_check(conn,config,actor,body.org_id,body.job_id,row,prepared)
            await conn.execute("""INSERT INTO morphy_private.result_exports(job_id,format)
                VALUES($1,$2) ON CONFLICT(job_id,format) DO NOTHING""",body.job_id,body.format)
            eid=await conn.fetchval("SELECT id FROM morphy_private.result_exports WHERE job_id=$1 AND format=$2",
                                    body.job_id,body.format)
            await audit(conn,body.org_id,actor,"job.export_requested",body.job_id)
            return {"id":eid,"job_id":body.job_id,"format":body.format,"expires_at":fresh["expires_at"],
                    "status":"AVAILABLE_ON_DEMAND"}
    finally:
        await conn.close()


@router.get("/exports/{export_id}/download")
async def download(export_id:UUID,org_id:UUID,_=Depends(enabled),
                   actor=Depends(api.identity),config=Depends(api.settings)):
    row,prepared=await initial_manifest(config,actor,org_id,export_id,export=True)
    payload=await checked_bytes(row)
    format=row["export_format"]
    try:
        converted=await run_in_threadpool(export_codec.convert,payload,format)
    except ImportError:
        raise HTTPException(503,"Parquet support unavailable.") from None
    except (export_codec.ExportError,ValueError,TypeError,OverflowError,UnicodeError):
        raise HTTPException(422,"Result cannot be exported within format limits.") from None
    conn=await api.control(config)
    try:
        async with conn.transaction():
            await final_check(conn,config,actor,org_id,export_id,row,prepared,export=True)
            await audit(conn,org_id,actor,"job.export_downloaded",row["id"])
    finally:
        await conn.close()
    mime="text/csv" if format=="csv" else "application/vnd.apache.parquet"
    return Response(converted,media_type=mime,headers={**HEADERS,
        "Content-Disposition":f'attachment; filename="morphy-result.{format}"'})

