"""Durable fenced query-job worker runtime (P4-02).

Uses the SQL transition functions in migrations/010_query_jobs_result_manifests.sql:
- enqueue_query_job, claim_query_job, heartbeat_query_job, cancel_query_job,
  fail_query_job, publish_query_result, reclaim_query_jobs.

Keeps execution strictly fail-closed until ChatGPT's reauthorization service
is wired in. Never executes raw model SQL or credentials from job rows.
"""

from __future__ import annotations

import asyncio
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
import logging
import threading
from typing import Any, Callable, Protocol
from uuid import UUID, uuid4

from ..results import allocate_object_key, build_result_aad

log = logging.getLogger("morphy.worker")

MAX_RESULT_PLAINTEXT_BYTES = 10 * 1024 * 1024
MAX_RESULT_TTL_SECONDS = 24 * 3600
DEFAULT_HEARTBEAT_INTERVAL_S = 10.0
DEFAULT_POLL_INTERVAL_S = 1.0


class WorkerCancellationToken:
    """Thread-safe cancellation token matching adapters.CancellationToken."""

    def __init__(self) -> None:
        self._cancelled = threading.Event()
        self._lock = threading.Lock()
        self._next_id = 0
        self._callbacks: dict[int, Callable[[], None]] = {}

    def is_cancelled(self) -> bool:
        return self._cancelled.is_set()

    def on_cancel(self, callback: Callable[[], None]) -> Callable[[], None]:
        invoke_now = False
        token_id = -1
        with self._lock:
            if self._cancelled.is_set():
                invoke_now = True
            else:
                token_id = self._next_id
                self._next_id += 1
                self._callbacks[token_id] = callback

        def _unsubscribe() -> None:
            if token_id < 0:
                return
            with self._lock:
                self._callbacks.pop(token_id, None)

        if invoke_now:
            callback()
        return _unsubscribe

    def cancel(self) -> None:
        with self._lock:
            if self._cancelled.is_set():
                return
            self._cancelled.set()
            callbacks = list(self._callbacks.values())
            self._callbacks.clear()
        for callback in callbacks:
            try:
                callback()
            except Exception:
                pass


@dataclass(frozen=True)
class JobRecord:
    id: UUID
    org_id: UUID
    database_id: UUID
    actor_id: UUID
    request_ciphertext: bytes
    key_version: str
    plan_hash: str
    policy_version: str
    schema_version: str
    attempt: int
    max_attempts: int
    lease_epoch: int
    max_result_bytes: int

    @classmethod
    def from_row(cls, row: Any) -> "JobRecord":
        return cls(
            id=row["id"],
            org_id=row["org_id"],
            database_id=row["database_id"],
            actor_id=row["actor_id"],
            request_ciphertext=bytes(row["request_ciphertext"]),
            key_version=row["key_version"],
            plan_hash=row["plan_hash"],
            policy_version=row["policy_version"],
            schema_version=row["schema_version"],
            attempt=row["attempt"],
            max_attempts=row["max_attempts"],
            lease_epoch=row["lease_epoch"],
            max_result_bytes=row["max_result_bytes"],
        )


@dataclass(frozen=True)
class AuthorizedExecution:
    """Returned only by the trusted server reauthorization service."""

    adapter: Any          # DatabaseAdapter (PR #35)
    lease: Any            # CredentialLease (PR #35)
    plan: Any             # CompiledPlan (PR #35)
    limits: Any           # ExecutionLimits (PR #35)
    policy_version: str   # Full canonical SHA-256 hex digest
    schema_version: str   # Full canonical SHA-256 hex digest
    plan_hash: str        # Full canonical SHA-256 hex digest


class ReauthorizationError(Exception):
    """Typed denial emitted by the reauthorization service."""

    def __init__(self, code: str = "POLICY_DENIED", message: str = "Execution denied."):
        super().__init__(message)
        if code not in {"POLICY_DENIED", "PLAN_STALE", "ADAPTER_UNAVAILABLE"}:
            code = "POLICY_DENIED"
        self.code = code


class JobReauthorizer(Protocol):
    async def authorize(self, job: JobRecord) -> AuthorizedExecution: ...


class StorageLike(Protocol):
    async def put_encrypted(
        self,
        data: bytes,
        *,
        object_key: str,
        content_type: str,
        ttl_seconds: int,
        max_bytes: int,
        aad: bytes,
    ) -> Any: ...

    async def delete(self, object_key: str) -> None: ...


class CleanupStorageLike(StorageLike, Protocol):
    async def purge_expired_or_orphans(
        self,
        *,
        committed_keys: frozenset[str],
        active_keys: frozenset[str],
        min_orphan_age_seconds: int = 300,
        now: datetime | None = None,
    ) -> Any: ...


@dataclass(frozen=True)
class ProcessOutcome:
    job_id: UUID | None
    status: str  # "idle" | "succeeded" | "failed" | "cancelled" | "requeued" | "fenced_out"
    error_code: str | None = None
    object_key: str | None = None


def _map_execution_error(error: BaseException) -> str:
    """Map adapter/runtime exceptions to migration 010's allowed error_code enum."""
    code = getattr(error, "code", None)
    name = type(error).__name__
    if code == "QUERY_CANCELLED" or name == "AdapterCancelled":
        return "CANCELLED"
    if code == "LIMIT_EXCEEDED" or name == "AdapterLimitExceeded":
        return "LIMIT_EXCEEDED"
    if code == "SOURCE_UNAVAILABLE" or name == "AdapterUnavailable":
        return "ADAPTER_UNAVAILABLE"
    if code in {"STORAGE_ERROR", "STORAGE_LIMIT_EXCEEDED", "STORAGE_INTEGRITY_FAILED", "STORAGE_OBJECT_EXISTS"}:
        return "STORAGE_ERROR"
    if isinstance(error, ReauthorizationError):
        return error.code
    return "ADAPTER_ERROR"


def _serialize_result_json(result: Any) -> bytes:
    payload = {
        "columns": list(result.columns),
        "column_types": list(result.column_types),
        "rows": list(result.rows),
        "row_count": int(result.row_count),
        "truncated": bool(result.truncated),
        "elapsed_ms": float(result.elapsed_ms),
    }
    return json.dumps(payload, separators=(",", ":"), default=str).encode("utf-8")


async def _connect_pg(dsn: str) -> Any:
    import asyncpg

    return await asyncpg.connect(dsn, timeout=8, command_timeout=10)


class JobWorker:
    """Durable PostgreSQL-backed worker with separate heartbeat connection & fencing.

    Each instance mints a fresh worker UUID and never reuses it across restarts.
    """

    def __init__(
        self,
        control_dsn: str,
        storage: StorageLike,
        *,
        reauthorizer: JobReauthorizer | None = None,
        worker_id: UUID | None = None,
        heartbeat_interval_s: float = DEFAULT_HEARTBEAT_INTERVAL_S,
        poll_interval_s: float = DEFAULT_POLL_INTERVAL_S,
        result_ttl_seconds: int = MAX_RESULT_TTL_SECONDS,
        connector: Callable[[str], Any] = _connect_pg,
    ) -> None:
        if not (0.05 <= heartbeat_interval_s <= 15.0):
            raise ValueError("heartbeat_interval_s must be between 0.05 and 15 seconds.")
        if not (1 <= result_ttl_seconds <= MAX_RESULT_TTL_SECONDS):
            raise ValueError("result_ttl_seconds must be between 1 and 86400 seconds.")
        self.control_dsn = control_dsn
        self.storage = storage
        # Fail-closed by default until ChatGPT's reauthorization service is wired in.
        self.reauthorizer = reauthorizer
        self.worker_id = worker_id or uuid4()
        self.heartbeat_interval_s = heartbeat_interval_s
        self.poll_interval_s = poll_interval_s
        self.result_ttl_seconds = result_ttl_seconds
        self._connector = connector
        self._stop = asyncio.Event()
        self._active_object_keys: set[str] = set()
        self._active_lock = threading.Lock()

    def stop(self) -> None:
        self._stop.set()

    def active_object_keys(self) -> frozenset[str]:
        with self._active_lock:
            return frozenset(self._active_object_keys)

    def _register_active_key(self, key: str) -> None:
        with self._active_lock:
            self._active_object_keys.add(key)

    def _unregister_active_key(self, key: str) -> None:
        with self._active_lock:
            self._active_object_keys.discard(key)

    async def _close_quietly(self, conn: Any) -> None:
        if conn is None:
            return
        try:
            await conn.close(timeout=3)
        except Exception:
            try:
                conn.terminate()
            except Exception:
                pass

    async def reclaim_expired(self) -> int:
        conn = await self._connector(self.control_dsn)
        try:
            return int(await conn.fetchval("SELECT morphy_private.reclaim_query_jobs()") or 0)
        finally:
            await self._close_quietly(conn)

    async def _claim_one(self) -> JobRecord | None:
        conn = await self._connector(self.control_dsn)
        try:
            row = await conn.fetchrow(
                "SELECT * FROM morphy_private.claim_query_job($1)", self.worker_id
            )
            return JobRecord.from_row(row) if row is not None else None
        finally:
            await self._close_quietly(conn)

    async def _heartbeat_loop(
        self,
        job: JobRecord,
        cancel_token: WorkerCancellationToken,
        stop_event: asyncio.Event,
        lease_lost: asyncio.Event,
    ) -> None:
        """Maintain lease on a DEDICATED connection independent of adapter I/O."""
        hb_conn = None
        try:
            hb_conn = await self._connector(self.control_dsn)
            while not stop_event.is_set():
                try:
                    await asyncio.wait_for(
                        stop_event.wait(), timeout=self.heartbeat_interval_s
                    )
                    return
                except asyncio.TimeoutError:
                    pass
                try:
                    alive = await hb_conn.fetchval(
                        "SELECT morphy_private.heartbeat_query_job($1, $2, $3)",
                        job.id,
                        self.worker_id,
                        job.lease_epoch,
                    )
                except Exception:
                    log.warning("Heartbeat failed for job %s; interrupting execution", job.id)
                    lease_lost.set()
                    cancel_token.cancel()
                    return
                if not alive:
                    lease_lost.set()
                    cancel_token.cancel()
                    return
        except Exception:
            # Cannot establish heartbeat connection -> fail closed immediately.
            log.warning("Heartbeat connection unavailable for job %s; failing closed", job.id)
            lease_lost.set()
            cancel_token.cancel()
        finally:
            await self._close_quietly(hb_conn)

    async def _fail_fenced(self, job: JobRecord, code: str) -> str:
        conn = await self._connector(self.control_dsn)
        try:
            updated = await conn.fetchval(
                "SELECT morphy_private.fail_query_job($1, $2, $3, $4)",
                job.id,
                self.worker_id,
                job.lease_epoch,
                code,
            )
            if not updated:
                return "fenced_out"
            row = await conn.fetchrow(
                "SELECT state FROM morphy_private.query_jobs WHERE id = $1", job.id
            )
            if row is None:
                return "fenced_out"
            state = row["state"]
            if state == "CANCELLED":
                return "cancelled"
            if state == "QUEUED":
                return "requeued"
            return "failed"
        finally:
            await self._close_quietly(conn)

    async def _reconcile_manifest(
        self, job_id: UUID, lease_epoch: int, object_key: str
    ) -> bool | None:
        """Check whether an uncertain publish commit actually persisted the manifest.

        Returns True (committed), False (confirmed absent), or None (DB unreachable).
        """
        conn = None
        try:
            conn = await self._connector(self.control_dsn)
            found = await conn.fetchval(
                """
                SELECT EXISTS(
                    SELECT 1 FROM morphy_private.result_manifests
                    WHERE job_id = $1 AND lease_epoch = $2 AND object_key = $3
                )
                """,
                job_id,
                lease_epoch,
                object_key,
            )
            return bool(found)
        except Exception:
            return None
        finally:
            await self._close_quietly(conn)

    async def _safe_delete_uncommitted(self, object_key: str) -> None:
        try:
            await self.storage.delete(object_key)
        except Exception as error:
            log.warning("Failed to delete uncommitted artifact %s: %s", object_key, type(error).__name__)

    def _validate_authorized_fingerprints(
        self, job: JobRecord, auth_exec: AuthorizedExecution
    ) -> None:
        if auth_exec.policy_version != job.policy_version:
            raise ReauthorizationError("PLAN_STALE", "Effective policy digest changed.")
        if auth_exec.schema_version != job.schema_version:
            raise ReauthorizationError("PLAN_STALE", "Reflected schema digest changed.")
        if auth_exec.plan_hash != job.plan_hash:
            raise ReauthorizationError("PLAN_STALE", "Compiled plan digest changed.")

    async def process_one(self) -> ProcessOutcome:
        job = await self._claim_one()
        if job is None:
            return ProcessOutcome(job_id=None, status="idle")

        # Fail closed if no trusted reauthorization service is wired.
        if self.reauthorizer is None:
            status = await self._fail_fenced(job, "POLICY_DENIED")
            return ProcessOutcome(job_id=job.id, status=status, error_code="POLICY_DENIED")

        cancel_token = WorkerCancellationToken()
        hb_stop = asyncio.Event()
        lease_lost = asyncio.Event()
        hb_task = asyncio.create_task(
            self._heartbeat_loop(job, cancel_token, hb_stop, lease_lost)
        )
        adapter = None
        object_key: str | None = None
        artifact_written = False
        publish_confirmed = False

        try:
            auth_exec = await self.reauthorizer.authorize(job)
            self._validate_authorized_fingerprints(job, auth_exec)
            if lease_lost.is_set() or cancel_token.is_cancelled():
                status = await self._fail_fenced(job, "CANCELLED")
                return ProcessOutcome(job_id=job.id, status=status, error_code="CANCELLED")

            adapter = auth_exec.adapter
            await adapter.connect(auth_exec.lease)
            await adapter.validate_plan(auth_exec.plan)
            result = await adapter.execute_readonly(
                auth_exec.plan, auth_exec.limits, cancel=cancel_token
            )

            if lease_lost.is_set() or cancel_token.is_cancelled():
                status = await self._fail_fenced(job, "CANCELLED")
                return ProcessOutcome(job_id=job.id, status=status, error_code="CANCELLED")

            plaintext = _serialize_result_json(result)
            max_bytes = min(job.max_result_bytes, MAX_RESULT_PLAINTEXT_BYTES)
            if len(plaintext) > max_bytes:
                status = await self._fail_fenced(job, "LIMIT_EXCEEDED")
                return ProcessOutcome(job_id=job.id, status=status, error_code="LIMIT_EXCEEDED")

            # Reauthorize again immediately before publication.
            pub_check = await self.reauthorizer.authorize(job)
            try:
                self._validate_authorized_fingerprints(job, pub_check)
            finally:
                pub_adapter = getattr(pub_check, "adapter", None)
                if pub_adapter is not None and pub_adapter is not adapter:
                    with suppress(Exception):
                        await pub_adapter.close()
            if lease_lost.is_set() or cancel_token.is_cancelled():
                status = await self._fail_fenced(job, "CANCELLED")
                return ProcessOutcome(job_id=job.id, status=status, error_code="CANCELLED")

            # Preallocate canonical key and bind AAD BEFORE encryption.
            object_key = allocate_object_key()
            self._register_active_key(object_key)
            aad = build_result_aad(job.org_id, job.id, object_key, job.lease_epoch)
            artifact = await self.storage.put_encrypted(
                plaintext,
                object_key=object_key,
                content_type="application/json",
                ttl_seconds=self.result_ttl_seconds,
                max_bytes=max_bytes,
                aad=aad,
            )
            artifact_written = True

            if lease_lost.is_set() or cancel_token.is_cancelled():
                await self._safe_delete_uncommitted(object_key)
                status = await self._fail_fenced(job, "CANCELLED")
                return ProcessOutcome(job_id=job.id, status=status, error_code="CANCELLED")

            # Keep heartbeat running until publication transaction commits.
            # If the reauthorizer supports in-transaction locking, serialize
            # policy/credential checks with publish_query_result under the org lock.
            pub_conn = None
            verify_tx = getattr(self.reauthorizer, "verify_in_transaction", None)
            try:
                pub_conn = await self._connector(self.control_dsn)
                if callable(verify_tx):
                    async with pub_conn.transaction():
                        await verify_tx(pub_conn, job)
                        published = await pub_conn.fetchval(
                            """
                            SELECT morphy_private.publish_query_result(
                                $1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11
                            )
                            """,
                            job.id,
                            self.worker_id,
                            job.lease_epoch,
                            artifact.object_key,
                            artifact.plaintext_sha256,
                            artifact.ciphertext_sha256,
                            artifact.plaintext_bytes,
                            artifact.ciphertext_bytes,
                            artifact.content_type,
                            artifact.key_version,
                            artifact.expires_at,
                        )
                else:
                    published = await pub_conn.fetchval(
                        """
                        SELECT morphy_private.publish_query_result(
                            $1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11
                        )
                        """,
                        job.id,
                        self.worker_id,
                        job.lease_epoch,
                        artifact.object_key,
                        artifact.plaintext_sha256,
                        artifact.ciphertext_sha256,
                        artifact.plaintext_bytes,
                        artifact.ciphertext_bytes,
                        artifact.content_type,
                        artifact.key_version,
                        artifact.expires_at,
                    )
            except ReauthorizationError as error:
                await self._safe_delete_uncommitted(artifact.object_key)
                status = await self._fail_fenced(job, error.code)
                return ProcessOutcome(
                    job_id=job.id, status=status, error_code=error.code
                )
            except Exception:
                # Uncertain commit outcome: reconcile manifest BEFORE deleting artifact!
                reconciled = await self._reconcile_manifest(
                    job.id, job.lease_epoch, artifact.object_key
                )
                if reconciled is True:
                    publish_confirmed = True
                    return ProcessOutcome(
                        job_id=job.id, status="succeeded", object_key=artifact.object_key
                    )
                if reconciled is False:
                    await self._safe_delete_uncommitted(artifact.object_key)
                    status = await self._fail_fenced(job, "ADAPTER_UNAVAILABLE")
                    return ProcessOutcome(
                        job_id=job.id, status=status, error_code="ADAPTER_UNAVAILABLE"
                    )
                # Still uncertain (DB completely unreachable): NEVER delete the artifact.
                log.warning(
                    "Uncertain publish outcome for job %s object %s; retaining for reconciler",
                    job.id,
                    artifact.object_key,
                )
                return ProcessOutcome(job_id=job.id, status="fenced_out", object_key=artifact.object_key)
            finally:
                await self._close_quietly(pub_conn)

            if not published:
                # Confirmed stale/cancelled publication -> safe to delete this attempt's key.
                await self._safe_delete_uncommitted(artifact.object_key)
                return ProcessOutcome(job_id=job.id, status="fenced_out")

            publish_confirmed = True
            return ProcessOutcome(
                job_id=job.id, status="succeeded", object_key=artifact.object_key
            )

        except Exception as error:
            if artifact_written and object_key and not publish_confirmed:
                await self._safe_delete_uncommitted(object_key)
            code = "CANCELLED" if lease_lost.is_set() else _map_execution_error(error)
            if code == "ADAPTER_ERROR" and type(error).__module__.startswith("app.engine.results"):
                code = "STORAGE_ERROR"
            status = await self._fail_fenced(job, code)
            return ProcessOutcome(job_id=job.id, status=status, error_code=code)
        finally:
            hb_stop.set()
            with suppress(Exception):
                await hb_task
            if adapter is not None:
                with suppress(Exception):
                    await adapter.close()
            if object_key is not None:
                self._unregister_active_key(object_key)

    async def run_retention_sweep(self, *, min_orphan_age_seconds: int = 300) -> dict[str, Any]:
        """Delete expired manifests' objects before removing rows, then clean orphans."""
        conn = await self._connector(self.control_dsn)
        deleted_manifests = 0
        delete_errors: dict[str, str] = {}
        try:
            now = datetime.now(timezone.utc)
            expired_rows = await conn.fetch(
                "SELECT job_id, object_key FROM morphy_private.result_manifests WHERE expires_at <= $1",
                now,
            )
            for row in expired_rows:
                key = row["object_key"]
                try:
                    await self.storage.delete(key)
                    await conn.execute(
                        "DELETE FROM morphy_private.result_manifests WHERE job_id = $1 AND object_key = $2",
                        row["job_id"],
                        key,
                    )
                    deleted_manifests += 1
                except Exception as error:
                    delete_errors[key] = type(error).__name__

            committed_rows = await conn.fetch(
                "SELECT object_key FROM morphy_private.result_manifests"
            )
            committed_keys = frozenset(r["object_key"] for r in committed_rows)
        finally:
            await self._close_quietly(conn)

        orphan_report = None
        if hasattr(self.storage, "purge_expired_or_orphans"):
            orphan_report = await self.storage.purge_expired_or_orphans(
                committed_keys=committed_keys,
                active_keys=self.active_object_keys(),
                min_orphan_age_seconds=min_orphan_age_seconds,
            )
        return {
            "deleted_manifests": deleted_manifests,
            "manifest_delete_errors": delete_errors,
            "orphan_report": orphan_report,
        }

    async def run_forever(self) -> None:
        while not self._stop.is_set():
            try:
                await self.reclaim_expired()
                outcome = await self.process_one()
                if outcome.status == "idle":
                    with suppress(asyncio.TimeoutError):
                        await asyncio.wait_for(
                            self._stop.wait(), timeout=self.poll_interval_s
                        )
            except Exception as error:
                log.warning("Worker loop error: %s", type(error).__name__)
                with suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(
                        self._stop.wait(), timeout=self.poll_interval_s
                    )
