"""Production daemon entrypoint and readiness probe for MORPHY JobWorker (P4-07).

Usage:
  python -m app.engine.jobs --kind federation --healthcheck  # disposable staging only
  python -m app.engine.jobs --healthcheck
  python -m app.engine.jobs --once
  python -m app.engine.jobs --poll-interval 1.0 --heartbeat-interval 10.0

Strictly fail-closed: refuses to run on Vercel or without explicit feature flags,
valid 32-byte encryption key, private writable result volume, and Settings.load().
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import binascii
from contextlib import suppress
import json
import logging
import os
from pathlib import Path
import signal
import sys
import tempfile
from typing import Any, Callable

from ..config import Settings
from ..job_auth import WorkerReauthorizer
from ..results import LocalEncryptedStore
from .logging_utils import configure_worker_logging
from .worker import DEFAULT_HEARTBEAT_INTERVAL_S, DEFAULT_POLL_INTERVAL_S, JobWorker

log = logging.getLogger("morphy.worker.main")

REQUIRED_RELATIONS = (
    "morphy_private.query_jobs",
    "morphy_private.result_manifests",
    "morphy_private.result_cleanup_queue",
    "morphy_private.result_artifact_reservations",
)


def load_worker_runtime_env(env: dict[str, str] | None = None, *, kind: str = "sql") -> tuple[Settings, Path, bytes, str]:
    """Validate worker feature flags, private storage volume, key, and control settings."""
    source = os.environ if env is None else env
    if source.get("VERCEL"):
        raise RuntimeError("Background job worker cannot run inside serverless Vercel.")
    if kind not in {"sql", "federation", "mongodb"}:
        raise ValueError("Unsupported worker kind.")
    if kind == "federation" and source.get("MORPHY_FEDERATION_STAGING") != "1":
        raise RuntimeError("Federation worker requires MORPHY_FEDERATION_STAGING=1 in disposable staging.")
    if kind == "mongodb" and source.get("MORPHY_MONGODB_STAGING") != "1":
        raise RuntimeError("MongoDB worker requires MORPHY_MONGODB_STAGING=1 in disposable staging.")
    if source.get("MORPHY_JOBS_ENABLED") != "1":
        raise RuntimeError("Job worker is disabled (set MORPHY_JOBS_ENABLED=1).")
    if source.get("MORPHY_RESULTS_ENABLED") != "1":
        raise RuntimeError("Private result storage is disabled (set MORPHY_RESULTS_ENABLED=1).")

    raw_root = source.get("MORPHY_RESULT_ROOT", "")
    root = Path(raw_root) if raw_root else None
    if root is None or not root.is_absolute() or not root.is_dir():
        raise ValueError("MORPHY_RESULT_ROOT must be an existing absolute directory.")

    raw_key = source.get("MORPHY_RESULT_KEY", "")
    try:
        key = base64.b64decode(raw_key, altchars=b"-_", validate=True)
    except (binascii.Error, ValueError):
        raise ValueError("MORPHY_RESULT_KEY must be valid base64 encoding 32 bytes.") from None
    if len(key) != 32:
        raise ValueError("MORPHY_RESULT_KEY must decode to exactly 32 bytes.")

    key_version = source.get("MORPHY_RESULT_KEY_VERSION", "aesgcm-v1").strip()
    if not key_version or len(key_version) > 64:
        raise ValueError("MORPHY_RESULT_KEY_VERSION must be 1..64 characters.")

    settings = Settings.load()
    return settings, root, key, key_version


def _check_storage_writable(root: Path) -> None:
    fd, tmp_name = tempfile.mkstemp(prefix=".morphy-probe-", dir=str(root))
    try:
        os.write(fd, b"ok")
        os.close(fd)
        fd = -1
    finally:
        if fd >= 0:
            with suppress(OSError):
                os.close(fd)
        with suppress(OSError):
            os.unlink(tmp_name)


async def _default_pg_connect(dsn: str) -> Any:
    import asyncpg

    return await asyncpg.connect(dsn, timeout=5, command_timeout=5)


async def check_readiness(
    *,
    env: dict[str, str] | None = None,
    connector: Callable[[str], Any] = _default_pg_connect,
    kind: str = "sql",
) -> dict[str, Any]:
    """Verify worker configuration, writable private result root, and DB schema readiness."""
    try:
        settings, root, _, _ = load_worker_runtime_env(env, kind=kind)
    except (RuntimeError, ValueError) as error:
        return {"ok": False, "reason": str(error)}

    try:
        _check_storage_writable(root)
    except OSError as error:
        return {"ok": False, "reason": f"Result root not writable ({type(error).__name__})."}

    conn = None
    try:
        conn = await connector(settings.control_dsn)
        missing = []
        relations = REQUIRED_RELATIONS
        if kind == "federation":
            relations += ("morphy_private.job_sources", "morphy_private.federation_approvals",
                          "morphy_private.federation_prepared_snapshots", "morphy_private.federation_source_grants")
        for rel in relations:
            exists = await conn.fetchval("SELECT to_regclass($1) IS NOT NULL", rel)
            if not exists:
                missing.append(rel)
        if kind == "federation":
            for signature in ("morphy_private.claim_federation_job(uuid)",
                              "morphy_private.consume_federation_approval(uuid,uuid,text,uuid)",
                              "morphy_private.check_federation_enqueue_complete()"):
                if not await conn.fetchval("SELECT to_regprocedure($1) IS NOT NULL", signature):
                    missing.append(signature)
        if kind == "mongodb":
            if not await conn.fetchval("SELECT to_regclass($1) IS NOT NULL", "morphy_private.mongo_schema_snapshots"):
                missing.append("morphy_private.mongo_schema_snapshots")
            if not await conn.fetchval("SELECT to_regprocedure($1) IS NOT NULL", "morphy_private.claim_mongo_job(uuid)"):
                missing.append("morphy_private.claim_mongo_job(uuid)")
        if missing:
            return {"ok": False, "reason": "Missing required migrations.", "missing": missing}
        return {"ok": True, "storage_writable": True, "database_ready": True}
    except Exception as error:
        return {"ok": False, "reason": f"Control plane unreachable ({type(error).__name__})."}
    finally:
        if conn is not None:
            with suppress(Exception):
                await conn.close(timeout=3)


async def run_worker(
    *,
    once: bool = False,
    poll_interval_s: float = DEFAULT_POLL_INTERVAL_S,
    heartbeat_interval_s: float = DEFAULT_HEARTBEAT_INTERVAL_S,
    kind: str = "sql",
) -> int:
    settings, root, key, key_version = load_worker_runtime_env(kind=kind)
    if kind == "federation":
        readiness = await check_readiness(kind=kind)
        if not readiness["ok"]:
            raise RuntimeError("Federation staging worker readiness check failed.")
    store = LocalEncryptedStore(root, key, key_version=key_version)
    if kind == "federation":
        from ..federation.worker import FederationJobWorker
        worker = FederationJobWorker(settings,store,poll_interval_s=poll_interval_s,
                                     heartbeat_interval_s=heartbeat_interval_s)
    elif kind == "mongodb":
        from ..adapters.mongodb_job import MongoJobReauthorizer, MongoJobWorker, load_mongo_schema_snapshot
        reauth = MongoJobReauthorizer(
            settings,
            snapshot_loader=lambda source: load_mongo_schema_snapshot(settings, source),
        )
        worker = MongoJobWorker(
            settings.control_dsn,
            store,
            mongo_reauthorizer=reauth,
            poll_interval_s=poll_interval_s,
            heartbeat_interval_s=heartbeat_interval_s,
        )
    else:
        reauthorizer = WorkerReauthorizer(settings)
        worker = JobWorker(
            settings.control_dsn,
            store,
            reauthorizer=reauthorizer,
            poll_interval_s=poll_interval_s,
            heartbeat_interval_s=heartbeat_interval_s,
        )

    if once:
        await worker.reclaim_expired()
        outcome = await worker.process_one()
        log.info(
            "worker.once job_id=%s status=%s error_code=%s",
            str(outcome.job_id) if outcome.job_id else "none",
            outcome.status,
            outcome.error_code or "none",
        )
        return 0

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        with suppress(NotImplementedError):
            loop.add_signal_handler(sig, worker.stop)

    log.info(
        "worker.start worker_id=%s poll_interval_s=%s heartbeat_interval_s=%s key_version=%s",
        worker.worker_id,
        poll_interval_s,
        heartbeat_interval_s,
        key_version,
    )
    try:
        await worker.run_forever()
    finally:
        log.info("worker.stop worker_id=%s", worker.worker_id)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--healthcheck", action="store_true", help="Verify readiness and exit.")
    mode.add_argument("--once", action="store_true", help="Reclaim expired leases, process one job, and exit.")
    parser.add_argument("--kind", choices=("sql", "federation", "mongodb"), default="sql",
                        help="Federation and mongodb require explicit disposable staging opt-in.")
    parser.add_argument("--poll-interval", type=float, default=DEFAULT_POLL_INTERVAL_S)
    parser.add_argument("--heartbeat-interval", type=float, default=DEFAULT_HEARTBEAT_INTERVAL_S)
    parser.add_argument("--log-level", default=os.getenv("MORPHY_LOG_LEVEL", "INFO"))
    args = parser.parse_args(argv)

    configure_worker_logging(args.log_level)

    if args.healthcheck:
        status = asyncio.run(check_readiness(kind=args.kind))
        print(json.dumps(status, separators=(",", ":")))
        return 0 if status["ok"] else 1

    try:
        return asyncio.run(
            run_worker(
                once=args.once,
                poll_interval_s=args.poll_interval,
                heartbeat_interval_s=args.heartbeat_interval,
                kind=args.kind,
            )
        )
    except (RuntimeError, ValueError) as error:
        log.error("worker.config_error %s", error)
        return 2


if __name__ == "__main__":
    sys.exit(main())
