"""Additive v2 job control API, disabled unless explicitly opted in locally."""
import os
from uuid import UUID

import asyncpg
from fastapi import APIRouter, Depends, Header, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field, SecretStr
from sqlglot.errors import SqlglotError

from . import api, job_auth, quota

router = APIRouter(prefix="/api/v2/jobs", tags=["Asynchronous jobs"],
                   route_class=api.EngineRoute)
PUBLIC_FIELDS = ("id", "org_id", "database_id", "state", "attempt", "max_attempts",
                 "cancel_requested", "error_code", "created_at", "updated_at", "finished_at")
COLUMNS = ",".join("j."+f for f in PUBLIC_FIELDS)
# Never return payload, hashes, worker ids, lease, credentials or object keys.
VISIBLE = """
  j.actor_id=$1 AND j.org_id=$2 AND j.job_kind='sql_v1'
  AND EXISTS (SELECT 1 FROM public.memberships m WHERE m.org_id=j.org_id AND m.user_id=$1)
  AND public.effective_permission(j.database_id)->>'mode' IN ('QUERY_ONLY','SCHEMA_EDIT')
"""


def enabled():
    if os.getenv("MORPHY_JOBS_ENABLED") != "1" or os.getenv("VERCEL"):
        raise HTTPException(503, "Asynchronous jobs are disabled.")
    return True


class SubmitJob(BaseModel):
    model_config = ConfigDict(extra="forbid")
    org_id: UUID
    database_id: UUID
    sql: SecretStr = Field(min_length=1, max_length=8000)
    max_result_bytes: int = Field(default=job_auth.MAX_BYTES, ge=1, le=job_auth.MAX_BYTES, strict=True)


def public(row):
    return {f: row[f] for f in PUBLIC_FIELDS}


@router.post("", status_code=202)
async def submit(payload: SubmitJob, idempotency_key: str = Header(
    alias="Idempotency-Key", min_length=8, max_length=128),
    _=Depends(enabled), actor=Depends(api.identity), config=Depends(api.settings)):
    if not idempotency_key.isascii() or not all(33<=ord(c)<=126 for c in idempotency_key):
        raise HTTPException(422, "Invalid idempotency key.")
    sql = payload.sql.get_secret_value()
    if not sql.strip() or len(sql.encode("utf-8")) > 32000:
        raise HTTPException(422, "Invalid SQL input.")
    source = await job_auth.load_source(config, actor, payload.database_id, payload.org_id)
    await quota.enforce(config, payload.org_id, actor, "job_submit")
    key_hash = job_auth.keyed(config.encryption_key, b"idempotency",
                             [str(actor), str(payload.org_id), idempotency_key])
    request_hash = job_auth.keyed(config.encryption_key, b"request",
        [str(payload.database_id), sql, payload.max_result_bytes])
    try:
        p = await job_auth.prepare(source, sql)
    except (ValueError, PermissionError, SqlglotError):
        raise HTTPException(422, "Query is invalid or outside your policy.") from None
    encrypted = job_auth.seal(config.encryption_key, payload.org_id, payload.database_id, actor,
                              {"sql": sql, "credential_hash": source.credential_hash})
    conn = await api.control(config)
    try:
        async with conn.transaction():
            # Recheck under the same org lock used by v1 policy and credential writes.
            current = await job_auth.source_in_transaction(conn, config, actor,
                payload.database_id, payload.org_id, lock=True)
            if (current.dialect != source.dialect or current.credential_hash != source.credential_hash
                or job_auth.policy_digest(current.policy) != p.policy_version):
                raise HTTPException(409, "Source or policy changed. Submit again.")
            # The idempotency constraint also makes parallel submissions safe.
            row = await conn.fetchrow(
                "SELECT * FROM morphy_private.enqueue_query_job($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11)",
                payload.org_id,payload.database_id,actor,key_hash,request_hash,encrypted,
                job_auth.KEY_VERSION,p.plan_hash,p.policy_version,p.schema_version,payload.max_result_bytes)
            return public(row)
    except asyncpg.UniqueViolationError:
        raise HTTPException(409, "Idempotency key already used for a different request.") from None
    finally:
        await conn.close()


async def identity_context(conn, actor):
    await conn.execute("SELECT set_config('request.jwt.claim.sub',$1,true)", str(actor))


@router.get("")
async def list_jobs(org_id: UUID, limit: int = Query(50, ge=1, le=100),
                    offset: int = Query(0, ge=0, le=1000),
                    _=Depends(enabled), actor=Depends(api.identity), config=Depends(api.settings)):
    conn = await api.control(config)
    try:
        async with conn.transaction():
            await identity_context(conn, actor)
            rows = await conn.fetch(
                f"SELECT {COLUMNS} FROM morphy_private.query_jobs j WHERE {VISIBLE} "
                "ORDER BY j.created_at DESC,j.id DESC LIMIT $3 OFFSET $4",
                actor,org_id,limit,offset)
            return {"jobs":[public(row) for row in rows]}
    finally:
        await conn.close()


async def visible_job(conn, actor, org_id, job_id):
    await identity_context(conn, actor)
    row = await conn.fetchrow(
        f"SELECT {COLUMNS} FROM morphy_private.query_jobs j WHERE {VISIBLE} AND j.id=$3",
        actor,org_id,job_id)
    if not row:
        raise HTTPException(404, "Job unavailable.")
    return row


@router.get("/{job_id}")
async def get_job(job_id: UUID, org_id: UUID, _=Depends(enabled),
                  actor=Depends(api.identity), config=Depends(api.settings)):
    conn = await api.control(config)
    try:
        async with conn.transaction():
            return public(await visible_job(conn, actor, org_id, job_id))
    finally:
        await conn.close()


@router.post("/{job_id}/cancel")
async def cancel_job(job_id: UUID, org_id: UUID, _=Depends(enabled),
                     actor=Depends(api.identity), config=Depends(api.settings)):
    conn = await api.control(config)
    try:
        async with conn.transaction():
            # Recheck visibility after acquiring the org lock; no job-id oracle.
            await conn.fetchval("SELECT id FROM public.organizations WHERE id=$1 FOR UPDATE", org_id)
            row = await visible_job(conn, actor, org_id, job_id)
            changed = await conn.fetchval("SELECT morphy_private.cancel_query_job($1,$2,$3)",
                                          job_id,org_id,actor)
            if changed:
                await conn.execute(
                    "INSERT INTO public.audit_events(org_id,actor_id,action,subject_id) "
                    "VALUES($1,$2,'job.cancel_requested',$3)",org_id,actor,job_id)
            return public(await visible_job(conn, actor, org_id, job_id))
    finally:
        await conn.close()
