"""Bounded, durable retention of committed query results; no directory scan.

Run explicitly on the local/private durable backend. Independent of worker
process memory. Never use against production until the combined release is
reviewed. Only committed manifest keys or their cascade tombstones are removed.
"""
import argparse
import asyncio
import logging
import os
from dataclasses import dataclass

import asyncpg

from .config import Settings

log=logging.getLogger("morphy.retention")
BATCH=50


@dataclass
class Sweep:
    queued:int=0
    deleted:int=0
    retry:int=0
    deferred:int=0
    jobs_purged:int=0


async def enqueue_expired(conn,limit=BATCH):
    # No rows are removed here. The expired artifact stays discoverable until
    # storage deletion has succeeded. Skip any key already queued for retry.
    return int(await conn.fetchval("""
      WITH candidates AS (
        SELECT m.job_id,m.object_key FROM morphy_private.result_manifests m
        WHERE m.expires_at<=clock_timestamp()
          AND NOT EXISTS (SELECT 1 FROM morphy_private.result_cleanup_queue q WHERE q.object_key=m.object_key)
        ORDER BY m.expires_at,m.job_id LIMIT $1
        FOR UPDATE OF m SKIP LOCKED
      ), queued AS (
        INSERT INTO morphy_private.result_cleanup_queue(object_key,job_id)
        SELECT object_key,job_id FROM candidates ON CONFLICT(object_key) DO NOTHING RETURNING 1
      ) SELECT count(*) FROM queued
    """,limit))


async def delete_one(conn,store):
    """Lock one cleanup ticket; lock its manifest before touching storage.

    A crash after storage delete but before SQL commit is harmless: the next
    attempt invokes idempotent delete again. A concurrent cascade cannot
    deadlock on a held manifest lock: NOWAIT defers that ticket before I/O.
    """
    try:
        async with conn.transaction():
            q=await conn.fetchrow("""
                SELECT object_key,job_id,attempts FROM morphy_private.result_cleanup_queue
                WHERE next_attempt_at<=clock_timestamp()
                ORDER BY next_attempt_at,queued_at,object_key
                LIMIT 1 FOR UPDATE SKIP LOCKED
            """)
            if not q:
                return "idle"
            # Never delete an artifact whose reservation is still actively RESERVED.
            reservation=await conn.fetchrow("""
                SELECT state FROM morphy_private.result_artifact_reservations
                WHERE object_key=$1 FOR UPDATE NOWAIT
            """,q["object_key"])
            if reservation and reservation["state"]=="RESERVED":
                await conn.execute("""UPDATE morphy_private.result_cleanup_queue
                    SET next_attempt_at=clock_timestamp()+interval '1 minute'
                    WHERE object_key=$1""",q["object_key"])
                return "deferred"
            manifest=await conn.fetchrow("""
                SELECT job_id,expires_at<=clock_timestamp() AS expired
                FROM morphy_private.result_manifests WHERE object_key=$1 FOR UPDATE NOWAIT
            """,q["object_key"])
            if manifest and (not manifest["expired"] or manifest["job_id"]!=q["job_id"]):
                # Defensive fail-closed: never delete a live or mismatched manifest.
                await conn.execute("""UPDATE morphy_private.result_cleanup_queue
                    SET next_attempt_at=clock_timestamp()+interval '1 hour'
                    WHERE object_key=$1""",q["object_key"])
                return "deferred"
            try:
                await store.delete(q["object_key"])
            except Exception as error:
                # No paths, object IDs, plaintext or driver errors in logs.
                log.warning("Result cleanup retry: %s",type(error).__name__)
                delay=min(3600,60*2**min(q["attempts"],6))
                await conn.execute("""UPDATE morphy_private.result_cleanup_queue
                    SET attempts=least(attempts+1,1000000),
                        next_attempt_at=clock_timestamp()+make_interval(secs=>$2),
                        last_error='STORAGE_DELETE_FAILED' WHERE object_key=$1""",
                    q["object_key"],float(delay))
                return "retry"
            if manifest:
                await conn.execute("""DELETE FROM morphy_private.result_manifests
                    WHERE object_key=$1 AND job_id=$2 AND expires_at<=clock_timestamp()""",
                    q["object_key"],q["job_id"])
            # Trigger on manifest delete may produce this same ticket: remove
            # it only after storage delete and manifest removal both succeeded.
            await conn.execute("DELETE FROM morphy_private.result_artifact_reservations WHERE object_key=$1",q["object_key"])
            await conn.execute("DELETE FROM morphy_private.result_cleanup_queue WHERE object_key=$1",q["object_key"])
            return "deleted"
    except asyncpg.LockNotAvailableError:
        return "deferred"


async def purge_old_jobs(conn,limit=BATCH):
    # Seven days of terminal idempotency history. Never purge a manifest,
    # pending deletion ticket, queued/running job, or recently finished job.
    return int(await conn.fetchval("""
      WITH candidates AS (
        SELECT j.id FROM morphy_private.query_jobs j
        WHERE j.state IN ('SUCCEEDED','FAILED','CANCELLED')
          AND j.finished_at<=clock_timestamp()-interval '7 days'
          AND NOT EXISTS(SELECT 1 FROM morphy_private.result_manifests m WHERE m.job_id=j.id)
          AND NOT EXISTS(SELECT 1 FROM morphy_private.result_cleanup_queue q WHERE q.job_id=j.id)
        ORDER BY j.finished_at,j.id LIMIT $1 FOR UPDATE OF j SKIP LOCKED
      ), purged AS (
        DELETE FROM morphy_private.query_jobs j USING candidates c WHERE j.id=c.id RETURNING 1
      ) SELECT count(*) FROM purged
    """,limit))


async def sweep(conn,store,limit=BATCH):
    if type(limit) is not int or not 1<=limit<=100:
        raise ValueError("Retention batch must be 1..100")
    await conn.fetchval("SELECT morphy_private.reclaim_stale_reservations($1)",limit)
    report=Sweep(queued=await enqueue_expired(conn,limit))
    for _ in range(limit):
        status=await delete_one(conn,store)
        if status=="idle":
            break
        setattr(report,status,getattr(report,status)+1)
        if status=="deferred":
            # Prevent hot loop over a concurrently locked ticket.
            break
    report.jobs_purged=await purge_old_jobs(conn,limit)
    return report


async def run(once=False):
    if (os.getenv("MORPHY_RETENTION_ENABLED")!="1" or os.getenv("MORPHY_RESULTS_ENABLED")!="1"
        or os.getenv("MORPHY_JOBS_ENABLED")!="1" or os.getenv("VERCEL")):
        raise RuntimeError("Private retention is disabled")
    from .result_api import storage
    config=Settings.load()
    store=storage()
    while True:
        conn=None
        try:
            conn=await asyncpg.connect(config.control_dsn,timeout=8,command_timeout=15)
            report=await sweep(conn,store)
            log.info("Retention queued=%d deleted=%d retry=%d deferred=%d jobs_purged=%d",
                     report.queued,report.deleted,report.retry,report.deferred,report.jobs_purged)
        except (asyncpg.PostgresError,OSError,TimeoutError) as error:
            log.warning("Retention control plane unavailable: %s",type(error).__name__)
            if once:
                raise
        finally:
            if conn:
                await conn.close(timeout=3)
        if once:
            return
        await asyncio.sleep(60)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--once",action="store_true")
    args=parser.parse_args()
    logging.basicConfig(level=logging.INFO)
    asyncio.run(run(args.once))


if __name__=="__main__":
    main()
