"""Staging-only atomic typed enqueue. No HTTP route or federation claim."""
from __future__ import annotations

import hmac
from uuid import UUID, uuid4

import asyncpg
from fastapi import HTTPException

from .. import api, job_auth, quota
from .authorization import _deny, _load_prepared_locked, _staging_guard
from .envelope import EnvelopeBinding, JOB_KIND, KEY_VERSION, seal_snapshot, unseal_snapshot


def _binding(job_id, snapshot):
    left,right = (s.database_id for s in snapshot.sources)
    return EnvelopeBinding(str(job_id),snapshot.org_id,snapshot.actor_id,JOB_KIND,left,(left,right))


def _combined_versions(snapshot):
    return (job_auth.digest([s.policy_digest for s in snapshot.sources]),
            job_auth.digest([s.schema_digest for s in snapshot.sources]))


async def verify_durable_rows(conn, job, snapshot):
    """Assert exact sealed envelope/source/approval binding before any dispatch."""
    rows = await conn.fetch(
        """SELECT * FROM morphy_private.job_sources WHERE org_id=$1 AND job_id=$2
           ORDER BY source_role""", job["org_id"],job["id"],
    )
    if len(rows)!=2:
        _deny()
    policy,schema = _combined_versions(snapshot)
    if (job["job_kind"],job["key_version"],str(job["org_id"]),str(job["actor_id"]),
            str(job["database_id"]),job["plan_hash"],job["policy_version"],job["schema_version"],
            job["max_result_bytes"]) != (
            JOB_KIND,KEY_VERSION,snapshot.org_id,snapshot.actor_id,
            snapshot.sources[0].database_id,snapshot.snapshot_digest(),policy,schema,
            snapshot.plan.limits.output_bytes):
        _deny()
    for row,source in zip(rows,snapshot.sources):
        if (row["job_kind"],row["source_role"],str(row["database_id"]),row["dialect"],
            row["source_schema"],row["policy_digest"],row["schema_digest"],
            row["credential_fingerprint"],row["compiled_plan_hash"],row["compiler_version"],
            row["grant_revision"]) != (
            JOB_KIND,source.role,source.database_id,source.dialect,source.schema,
            source.policy_digest,source.schema_digest,source.credential_fingerprint,
            source.compiled_plan_hash,source.compiler_version,source.grant_revision):
            _deny()
    approval = await conn.fetchrow(
        """SELECT a.* FROM morphy_private.federation_approvals a
           JOIN morphy_private.federation_prepared_snapshots p ON p.approval_id=a.id
           WHERE a.org_id=$1 AND a.actor_id=$2 AND a.consumed_job_id=$3
             AND a.approved_at IS NOT NULL AND a.consumed_at IS NOT NULL""",
        job["org_id"],job["actor_id"],job["id"],
    )
    plan=snapshot.plan
    if approval is None or (
        approval["snapshot_hash"],str(approval["left_database_id"]),str(approval["right_database_id"]),
        approval["left_table"],approval["left_column"],approval["right_table"],approval["right_column"],
        approval["left_revision"],approval["right_revision"]) != (
        snapshot.snapshot_digest(),plan.left.database_id,plan.right.database_id,
        plan.left.table,plan.join.left_column,plan.right.table,plan.join.right_column,
        snapshot.sources[0].grant_revision,snapshot.sources[1].grant_revision):
        _deny()
    return approval


async def _existing(conn,config,org_id,actor_id,approval,snapshot,key_hash,request_hash):
    job=await conn.fetchrow(
        """SELECT * FROM morphy_private.query_jobs
           WHERE org_id=$1 AND actor_id=$2 AND idempotency_key_hash=$3 FOR UPDATE""",
        org_id,actor_id,key_hash,
    )
    if job is None:
        if approval["consumed_at"] is not None:
            _deny()
        return None
    if (job["job_kind"]!=JOB_KIND or job["key_version"]!=KEY_VERSION
        or not hmac.compare_digest(job["request_hash"],request_hash)
        or approval["consumed_job_id"]!=job["id"]):
        raise HTTPException(409,"Idempotency key already used for a different request.")
    saved=unseal_snapshot(config.encryption_key,_binding(job["id"],snapshot),
                          bytes(job["request_ciphertext"]),key_version=job["key_version"])
    if not hmac.compare_digest(saved.snapshot_digest(),snapshot.snapshot_digest()):
        _deny()
    await verify_durable_rows(conn,job,saved)
    return job


def _public(job):
    return {k:job[k] for k in ("id","org_id","job_kind","state","created_at")}


async def submit_prepared(config,org_id:UUID,actor_id:UUID,approval_id:UUID,idempotency_key:str):
    """Submit a previously approved server-owned snapshot, atomically, once.

    Legacy workers cannot claim these jobs. Replays require both current
    source authorizations and exact original approval/key combination.
    """
    _staging_guard()
    if type(idempotency_key) is not str or not 8<=len(idempotency_key)<=128 or not all(33<=ord(c)<=126 for c in idempotency_key):
        raise HTTPException(422,"Invalid idempotency key.")
    try:
        # Ownership and both permissions before charging quota.
        conn=await api.control(config)
        try:
            async with conn.transaction():
                await _load_prepared_locked(conn,config,org_id,actor_id,approval_id)
        finally:
            await conn.close()
        await quota.enforce_federation(config,org_id,actor_id,"federation_submit")
        conn=await api.control(config)
        try:
            async with conn.transaction():
                approval,snapshot=await _load_prepared_locked(conn,config,org_id,actor_id,approval_id)
                # Shared legacy hash domain preserves cross-kind collision protection.
                key_hash=job_auth.keyed(config.encryption_key,b"idempotency",
                                      [str(actor_id),str(org_id),idempotency_key])
                request_hash=job_auth.keyed(config.encryption_key,b"federation-submit-v1",
                                           [str(approval_id),snapshot.snapshot_digest()])
                existing=await _existing(conn,config,org_id,actor_id,approval,snapshot,key_hash,request_hash)
                if existing is not None:
                    return _public(existing)
                await conn.execute("SELECT morphy_private.lock_federation_approval($1,$2,$3,true)",
                                   org_id,approval_id,snapshot.snapshot_digest())
                jid=uuid4()
                ciphertext=seal_snapshot(config.encryption_key,_binding(jid,snapshot),snapshot)
                policy,schema=_combined_versions(snapshot)
                job=await conn.fetchrow(
                    """INSERT INTO morphy_private.query_jobs
                    (id,org_id,database_id,actor_id,job_kind,idempotency_key_hash,request_hash,
                     request_ciphertext,key_version,plan_hash,policy_version,schema_version,max_result_bytes)
                    VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13) RETURNING *""",
                    jid,org_id,UUID(snapshot.sources[0].database_id),actor_id,JOB_KIND,key_hash,request_hash,
                    ciphertext,KEY_VERSION,snapshot.snapshot_digest(),policy,schema,snapshot.plan.limits.output_bytes,
                )
                for source in snapshot.sources:
                    await conn.execute(
                        """INSERT INTO morphy_private.job_sources
                           (org_id,job_id,source_role,database_id,dialect,source_schema,policy_digest,
                            schema_digest,credential_fingerprint,compiled_plan_hash,compiler_version,grant_revision)
                           VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12)""",
                        org_id,jid,source.role,UUID(source.database_id),source.dialect,source.schema,
                        source.policy_digest,source.schema_digest,source.credential_fingerprint,
                        source.compiled_plan_hash,source.compiler_version,source.grant_revision,
                    )
                await conn.execute("SELECT morphy_private.consume_federation_approval($1,$2,$3,$4)",
                                   org_id,approval_id,snapshot.snapshot_digest(),jid)
                await verify_durable_rows(conn,job,snapshot)
                await conn.execute(
                    """INSERT INTO public.audit_events(org_id,actor_id,action,subject_id)
                       VALUES($1,$2,'federation.job_enqueued',$3)""",org_id,actor_id,jid)
                return _public(job)
        finally:
            await conn.close()
    except asyncpg.UniqueViolationError:
        raise HTTPException(409,"Idempotency key already used for a different request.") from None
    except HTTPException as exc:
        if exc.status_code in (409,422,429,503):
            raise
        _deny()
    except (asyncpg.PostgresError,asyncpg.InterfaceError,ValueError,TypeError,KeyError,OSError,TimeoutError):
        _deny()
