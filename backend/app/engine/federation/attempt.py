"""Fenced trusted attempt execution; internal only, not a claim loop."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass,field
import time

from .. import api
from .authorization import _check_saved_access, _deny, _load_locked, _staging_guard, authorize_attempt
from .bridge import execute_federation_with_adapters
from .envelope import EnvelopeBinding, JOB_KIND, KEY_VERSION, unseal_snapshot
from .submission import verify_durable_rows


@dataclass(frozen=True,slots=True)
class CompletedAttempt:
    result: object = field(repr=False)
    deadline: float


async def verify_fenced_snapshot(conn,config,job_id,org_id,worker_id,epoch):
    """Read the actual job under the org lock; check the active lease and both sources.

    Caller holds a transaction. Do not trust worker-provided job metadata or
    caller-supplied snapshots. Publication must call this in the same transaction
    as its fenced publication function.
    """
    _staging_guard()
    if not await conn.fetchval("SELECT id FROM public.organizations WHERE id=$1 FOR UPDATE",org_id):
        _deny()
    job=await conn.fetchrow(
        """SELECT * FROM morphy_private.query_jobs
           WHERE id=$1 AND org_id=$2 AND worker_id=$3 AND lease_epoch=$4
             AND job_kind='federation_v1' AND key_version='job-aesgcm-v2'
             AND state='RUNNING' AND lease_expires_at>clock_timestamp() AND NOT cancel_requested
           FOR UPDATE""", job_id,org_id,worker_id,epoch,
    )
    if job is None:
        _deny()
    sources=await conn.fetch(
        """SELECT database_id FROM morphy_private.job_sources WHERE org_id=$1 AND job_id=$2
           ORDER BY source_role""",org_id,job_id,
    )
    if len(sources)!=2:
        _deny()
    binding=EnvelopeBinding(str(job_id),str(org_id),str(job["actor_id"]),JOB_KIND,
                            str(job["database_id"]),tuple(str(s["database_id"]) for s in sources))
    snapshot=unseal_snapshot(config.encryption_key,binding,bytes(job["request_ciphertext"]),key_version=KEY_VERSION)
    await verify_durable_rows(conn,job,snapshot)
    accesses=await _load_locked(conn,config,org_id,job["actor_id"],snapshot.plan)
    _check_saved_access(accesses,snapshot)
    return snapshot


async def _verify(config,job_id,org_id,worker_id,epoch):
    conn=await api.control(config)
    try:
        async with conn.transaction():
            return await verify_fenced_snapshot(conn,config,job_id,org_id,worker_id,epoch)
    finally:
        await conn.close()


async def execute_claimed_attempt(config,job_id,org_id,worker_id,epoch,*,cancel=None):
    """Execute only a live, already-claimed federation attempt with one deadline.

    Does not publish, claim, retry or expose results through a public API.
    A future worker must use the returned deadline and the same lease epoch
    for result reservation, encryption and publication.
    """
    _staging_guard()
    started=time.monotonic()
    snapshot=await _verify(config,job_id,org_id,worker_id,epoch)
    deadline=started+snapshot.plan.limits.timeout_seconds
    async with asyncio.timeout(max(0,deadline-time.monotonic())):
        from uuid import UUID
        trusted=await authorize_attempt(config,org_id,UUID(snapshot.actor_id),snapshot)
        # Recheck fencing and permission immediately before opening either adapter.
        fresh=await _verify(config,job_id,org_id,worker_id,epoch)
        if fresh.snapshot_digest()!=snapshot.snapshot_digest():
            _deny()
        result=await execute_federation_with_adapters(
            snapshot.plan,trusted.left,trusted.right,expected_snapshot=snapshot,
            attempt_deadline=deadline,cancel=cancel,
        )
        await _verify(config,job_id,org_id,worker_id,epoch)
        return CompletedAttempt(result,deadline)
