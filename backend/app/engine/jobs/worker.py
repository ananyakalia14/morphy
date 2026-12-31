"""Durable fenced query-job worker runtime (P4-02 + migration 013 reservations).

Uses the SQL transition functions in migrations/010 and migrations/013:
- claim_query_job, heartbeat_query_job, fail_query_job, reclaim_query_jobs
- reserve_result_artifact, publish_reserved_result, release_reserved_artifact,
  reclaim_stale_reservations.

Delegates retention and cleanup strictly to app.engine.retention (PR #50).
No process-local active-key tracking or age-only orphan deletion.
Keeps execution strictly fail-closed until a trusted reauthorizer is wired.
"""

from __future__ import annotations

import asyncio
from contextlib import suppress
from dataclasses import dataclass
import json
import logging
import threading
import time
from typing import Any, Callable, Protocol
from uuid import UUID, uuid4

from ..results import allocate_object_key, build_result_aad
from .. import retention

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
    job_kind: str = "sql_v1"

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
            job_kind=row.get("job_kind", "sql_v1"),
        )


@dataclass(frozen=True)
class AuthorizedExecution:
    """Returned only by the trusted server reauthorization service."""

    adapter: Any
    lease: Any
    plan: Any
    limits: Any
    policy_version: str
    schema_version: str
    plan_hash: str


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


@dataclass(frozen=True)
class ProcessOutcome:
    job_id: UUID | None
    status: str  # "idle" | "succeeded" | "failed" | "cancelled" | "requeued" | "fenced_out"
    error_code: str | None = None
    object_key: str | None = None


def _map_execution_error(error: BaseException) -> str:
    code = getattr(error, "code", None)
    name = type(error).__name__
    if code == "QUERY_CANCELLED" or name == "AdapterCancelled":
        return "CANCELLED"
    if code == "LIMIT_EXCEEDED" or name == "AdapterLimitExceeded":
        return "LIMIT_EXCEEDED"
    if code == "SOURCE_UNAVAILABLE" or name == "AdapterUnavailable":
        return "ADAPTER_UNAVAILABLE"
    if code in {
        "STORAGE_ERROR",
        "STORAGE_LIMIT_EXCEEDED",
        "STORAGE_INTEGRITY_FAILED",
        "STORAGE_OBJECT_EXISTS",
    }:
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
    """Durable PostgreSQL-backed worker with reservations, heartbeat & fencing."""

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
        self.reauthorizer = reauthorizer
        self.worker_id = worker_id or uuid4()
        self.heartbeat_interval_s = heartbeat_interval_s
        self.poll_interval_s = poll_interval_s
        self.result_ttl_seconds = result_ttl_seconds
        self._connector = connector
        self._stop = asyncio.Event()

    def stop(self) -> None:
        self._stop.set()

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
            reclaimed_jobs = int(
                await conn.fetchval("SELECT morphy_private.reclaim_query_jobs()") or 0
            )
            await conn.fetchval("SELECT morphy_private.reclaim_stale_reservations(50)")
            return reclaimed_jobs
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

    async def _reserve_artifact(self, job: JobRecord, object_key: str) -> bool:
        conn = await self._connector(self.control_dsn)
        try:
            return bool(
                await conn.fetchval(
                    "SELECT morphy_private.reserve_result_artifact($1, $2, $3, $4)",
                    object_key,
                    job.id,
                    self.worker_id,
                    job.lease_epoch,
                )
            )
        finally:
            await self._close_quietly(conn)

    async def _release_and_delete(self, job: JobRecord, object_key: str) -> None:
        """Persist CLEANUP_PENDING + queue ticket in Postgres, then best-effort unlink."""
        conn = None
        try:
            conn = await self._connector(self.control_dsn)
            await conn.fetchval(
                "SELECT morphy_private.release_reserved_artifact($1, $2, $3, $4)",
                object_key,
                job.id,
                self.worker_id,
                job.lease_epoch,
            )
        except Exception as error:
            log.warning(
                "Failed to release reservation for job %s (%s); retention will reclaim on lease expiry",
                job.id,
                type(error).__name__,
            )
        finally:
            await self._close_quietly(conn)
        try:
            await self.storage.delete(object_key)
        except Exception as error:
            log.warning(
                "Best-effort delete failed for uncommitted artifact (%s); cleanup queue will retry",
                type(error).__name__,
            )

    async def _heartbeat_loop(
        self,
        job: JobRecord,
        cancel_token: WorkerCancellationToken,
        stop_event: asyncio.Event,
        lease_lost: asyncio.Event,
    ) -> None:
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
        """Verify whether an uncertain publish commit actually persisted manifest + PUBLISHED."""
        conn = None
        try:
            conn = await self._connector(self.control_dsn)
            committed = await conn.fetchval(
                """
                SELECT EXISTS(
                    SELECT 1 FROM morphy_private.result_manifests m
                    JOIN morphy_private.result_artifact_reservations r
                      ON r.object_key = m.object_key
                    WHERE m.job_id = $1
                      AND m.lease_epoch = $2
                      AND m.object_key = $3
                      AND r.state = 'PUBLISHED'
                )
                """,
                job_id,
                lease_epoch,
                object_key,
            )
            return bool(committed)
        except Exception:
            return None
        finally:
            await self._close_quietly(conn)

    def _validate_authorized_fingerprints(
        self, job: JobRecord, auth_exec: AuthorizedExecution
    ) -> None:
        if auth_exec.policy_version != job.policy_version:
            raise ReauthorizationError("PLAN_STALE", "Effective policy digest changed.")
        if auth_exec.schema_version != job.schema_version:
            raise ReauthorizationError("PLAN_STALE", "Reflected schema digest changed.")
        if auth_exec.plan_hash != job.plan_hash:
            raise ReauthorizationError("PLAN_STALE", "Compiled plan digest changed.")

    def _supports_typed_job(self, job: JobRecord) -> bool:
        return False

    async def _execute_typed_job(self, job, cancel_token):
        raise ReauthorizationError()

    async def _verify_typed_publication(self, conn, job):
        raise ReauthorizationError()

    @staticmethod
    def _remaining_deadline(deadline):
        if deadline is None:
            return None
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("Typed job deadline exceeded.")
        return remaining

    async def process_one(self) -> ProcessOutcome:
        job = await self._claim_one()
        if job is None:
            return ProcessOutcome(job_id=None, status="idle")

        # Default worker supports SQL only. A dedicated typed subclass must
        # explicitly authorize the kind and provide its own executor.
        typed = job.job_kind != "sql_v1"
        if (typed and not self._supports_typed_job(job)) or (not typed and self.reauthorizer is None):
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
        reserved = False
        publish_confirmed = False
        deadline = None

        try:
            if typed:
                result, deadline = await self._execute_typed_job(job, cancel_token)
            else:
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

            # Reauthorize again immediately before reserving/uploading.
            if typed:
                self._remaining_deadline(deadline)
            else:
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

            # DURABLE RESERVATION BEFORE ANY STORAGE WRITE.
            object_key = allocate_object_key()
            async with asyncio.timeout(self._remaining_deadline(deadline)):
                reserved = await self._reserve_artifact(job, object_key)
            if not reserved:
                return ProcessOutcome(job_id=job.id, status="fenced_out")

            aad = build_result_aad(job.org_id, job.id, object_key, job.lease_epoch)
            async with asyncio.timeout(self._remaining_deadline(deadline)):
                artifact = await self.storage.put_encrypted(
                    plaintext,
                    object_key=object_key,
                    content_type="application/json",
                    ttl_seconds=self.result_ttl_seconds,
                    max_bytes=max_bytes,
                    aad=aad,
                )

            if lease_lost.is_set() or cancel_token.is_cancelled():
                await self._release_and_delete(job, object_key)
                status = await self._fail_fenced(job, "CANCELLED")
                return ProcessOutcome(job_id=job.id, status=status, error_code="CANCELLED")

            pub_conn = None
            verify_tx = self._verify_typed_publication if typed else getattr(self.reauthorizer, "verify_in_transaction", None)
            try:
                async with asyncio.timeout(self._remaining_deadline(deadline)):
                    pub_conn = await self._connector(self.control_dsn)
                    if callable(verify_tx):
                        async with pub_conn.transaction():
                            await verify_tx(pub_conn, job)
                            published = await pub_conn.fetchval(
                                """
                                SELECT morphy_private.publish_reserved_result(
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
                            SELECT morphy_private.publish_reserved_result(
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
                await self._release_and_delete(job, artifact.object_key)
                status = await self._fail_fenced(job, error.code)
                return ProcessOutcome(
                    job_id=job.id, status=status, error_code=error.code
                )
            except Exception as error:
                # Uncertain commit outcome: reconcile manifest + reservation BEFORE deleting!
                reconciled = await self._reconcile_manifest(
                    job.id, job.lease_epoch, artifact.object_key
                )
                if reconciled is True:
                    publish_confirmed = True
                    return ProcessOutcome(
                        job_id=job.id, status="succeeded", object_key=artifact.object_key
                    )
                if reconciled is False:
                    await self._release_and_delete(job, artifact.object_key)
                    code = "LIMIT_EXCEEDED" if typed and isinstance(error, TimeoutError) else "ADAPTER_UNAVAILABLE"
                    status = await self._fail_fenced(job, code)
                    return ProcessOutcome(job_id=job.id, status=status, error_code=code)
                # Still uncertain (DB completely unreachable): NEVER delete the artifact.
                log.warning(
                    "Uncertain publish outcome for job %s; retaining reserved artifact",
                    job.id,
                )
                return ProcessOutcome(
                    job_id=job.id, status="fenced_out", object_key=artifact.object_key
                )
            finally:
                await self._close_quietly(pub_conn)

            if not published:
                # publish_reserved_result already marked CLEANUP_PENDING + queued ticket.
                with suppress(Exception):
                    await self.storage.delete(artifact.object_key)
                return ProcessOutcome(job_id=job.id, status="fenced_out")

            publish_confirmed = True
            return ProcessOutcome(
                job_id=job.id, status="succeeded", object_key=artifact.object_key
            )

        except Exception as error:
            if reserved and object_key and not publish_confirmed:
                await self._release_and_delete(job, object_key)
            code = "CANCELLED" if lease_lost.is_set() else ("LIMIT_EXCEEDED" if typed and isinstance(error, TimeoutError) else _map_execution_error(error))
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

    async def run_retention_once(self) -> retention.Sweep:
        """Delegate retention and cleanup exclusively to PR #50's durable retention service."""
        conn = await self._connector(self.control_dsn)
        try:
            return await retention.sweep(conn, self.storage)
        finally:
            await self._close_quietly(conn)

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
