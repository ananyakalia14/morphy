"""Unified read-only database adapter contract and error taxonomy.

Owned by Antigravity under ChatGPT/Codex contract review (Phase 3 / P3-02).
Adapters execute ONLY compiled, policy-wrapped read-only plans supplied by the
shared security compiler. They never resolve permissions or run raw model SQL.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import threading
from typing import Any, Callable, Protocol, runtime_checkable
from uuid import UUID


class AdapterError(Exception):
    """Base error for database adapter failures with redacted, safe messages."""

    code: str = "ADAPTER_ERROR"
    http_status: int = 502
    retryable: bool = False

    def __init__(self, message: str, *, code: str | None = None):
        super().__init__(message)
        if code is not None:
            self.code = code


class AdapterNotConfigured(AdapterError):
    code = "SOURCE_NOT_CONFIGURED"
    http_status = 503


class AdapterConfigError(AdapterError):
    code = "SOURCE_CONFIG_INVALID"
    http_status = 422


class AdapterAuthError(AdapterError):
    code = "SOURCE_AUTH_DENIED"
    http_status = 403


class AdapterPlanError(AdapterError):
    code = "PLAN_VALIDATION_FAILED"
    http_status = 422


class AdapterLimitExceeded(AdapterError):
    code = "LIMIT_EXCEEDED"
    http_status = 413


class AdapterTimeout(AdapterError):
    code = "QUERY_TIMEOUT"
    http_status = 504


class AdapterCancelled(AdapterError):
    code = "QUERY_CANCELLED"
    http_status = 200


class AdapterUnavailable(AdapterError):
    code = "SOURCE_UNAVAILABLE"
    http_status = 502
    retryable = True


@dataclass(frozen=True)
class AdapterCapabilities:
    dialect: str
    sql_dialect: str
    supports_remote_uri: bool
    supports_file_import: bool
    supports_foreign_keys: bool
    supports_explain_plan: bool
    supports_cancellation: bool
    supports_pooling: bool
    supports_tls_verify_full: bool
    supports_binary_equality: bool
    max_tables_per_query: int = 12
    max_scopes_per_query: int = 32
    max_rows: int = 1000
    max_bytes: int = 2_000_000
    default_timeout_seconds: float = 10.0
    approved_functions: frozenset[str] = frozenset()
    unavailable_reason: str | None = None


@dataclass(frozen=True)
class ExecutionLimits:
    max_rows: int = 1000
    max_bytes: int = 2_000_000
    statement_timeout_s: float = 10.0
    lock_timeout_s: float = 2.0
    batch_size: int = 25


@dataclass(frozen=True)
class CredentialLease:
    """Short-lived, server-only credential materialized after authorization."""

    database_id: UUID
    dialect: str
    secret_uri_or_payload: str
    source_schema: str | None = None
    key_version: str = "aesgcm-v1"

    def __repr__(self) -> str:
        return (
            f"CredentialLease(database_id={self.database_id!r}, "
            f"dialect={self.dialect!r}, key_version={self.key_version!r})"
        )


@dataclass(frozen=True)
class CompiledPlan:
    """Opaque read-only execution plan produced exclusively by the security compiler."""

    database_id: UUID
    dialect: str
    sql: str
    plan_hash: str
    policy_version: int | None = None
    schema_version: int | None = None
    source_schema: str | None = None


@dataclass(frozen=True)
class ForeignKeyEdge:
    src_table: str
    src_column: str
    dst_table: str
    dst_column: str


@dataclass(frozen=True)
class QueryResult:
    columns: list[str]
    column_types: list[str]
    rows: list[list[Any]]
    row_count: int
    truncated: bool
    elapsed_ms: float
    bytes_read: int
    sql: str


@dataclass(frozen=True)
class ConnectionTestResult:
    ok: bool
    latency_ms: float
    table_count: int | None = None
    error_code: str | None = None
    safe_hint: str | None = None


@runtime_checkable
class CancellationToken(Protocol):
    def is_cancelled(self) -> bool: ...
    def on_cancel(self, callback: Callable[[], None]) -> None: ...


class SimpleCancellationToken:
    """Thread-safe cancellation token for adapters, tests, and workers."""

    def __init__(self) -> None:
        self._cancelled = threading.Event()
        self._lock = threading.Lock()
        self._callbacks: list[Callable[[], None]] = []

    def is_cancelled(self) -> bool:
        return self._cancelled.is_set()

    def on_cancel(self, callback: Callable[[], None]) -> None:
        invoke_now = False
        with self._lock:
            if self._cancelled.is_set():
                invoke_now = True
            else:
                self._callbacks.append(callback)
        if invoke_now:
            callback()

    def cancel(self) -> None:
        with self._lock:
            if self._cancelled.is_set():
                return
            self._cancelled.set()
            callbacks = list(self._callbacks)
            self._callbacks.clear()
        for callback in callbacks:
            callback()


@runtime_checkable
class DatabaseAdapter(Protocol):
    def get_capabilities(self) -> AdapterCapabilities: ...

    async def connect(self, lease: CredentialLease) -> None: ...

    async def test_connection(self, lease: CredentialLease) -> ConnectionTestResult: ...

    async def reflect_schema(self) -> dict[str, dict[str, str]]: ...

    async def discover_foreign_keys(self) -> list[ForeignKeyEdge]: ...

    async def validate_plan(self, plan: CompiledPlan) -> None: ...

    async def execute_readonly(
        self,
        plan: CompiledPlan,
        limits: ExecutionLimits,
        cancel: CancellationToken | None = None,
    ) -> QueryResult: ...

    async def cancel_query(self, query_id: str | None = None) -> None: ...

    async def close(self) -> None: ...


def utf8_row_bytes(row: Any) -> int:
    """Compute consistent UTF-8 serialized byte estimate across all dialects."""
    return sum(len(str(value).encode("utf-8")) for value in row)


def make_plan_hash(
    sql: str,
    *,
    policy_version: int | None = None,
    schema_version: int | None = None,
) -> str:
    payload = json.dumps(
        [sql, policy_version, schema_version],
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()
