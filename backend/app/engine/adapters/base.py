"""Unified read-only database adapter contract and error taxonomy.

Owned by Antigravity under ChatGPT/Codex contract review (Phase 3 / P3-02).
Adapters execute ONLY compiled, policy-wrapped read-only plans bound to the
connected CredentialLease. They never resolve permissions or run raw model SQL.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import math
import threading
from typing import Any, Callable, Protocol, runtime_checkable
from uuid import UUID

HARD_MAX_ROWS = 1000
HARD_MAX_BYTES = 2_000_000
HARD_MAX_TIMEOUT_S = 60.0
HARD_MAX_LOCK_TIMEOUT_S = 10.0
HARD_MAX_BATCH_SIZE = 500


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


def _require_int_in_range(name: str, value: Any, low: int, high: int) -> None:
    if isinstance(value, bool) or not isinstance(value, int):
        raise AdapterConfigError(f"{name} must be an integer between {low} and {high}.")
    if not (low <= value <= high):
        raise AdapterConfigError(f"{name} must be between {low} and {high}.")


def _require_finite_float_in_range(name: str, value: Any, high: float) -> None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise AdapterConfigError(f"{name} must be a positive finite number up to {high}.")
    if not math.isfinite(value) or not (0 < value <= high):
        raise AdapterConfigError(f"{name} must be a positive finite number up to {high}.")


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
    max_rows: int = HARD_MAX_ROWS
    max_bytes: int = HARD_MAX_BYTES
    default_timeout_seconds: float = 10.0
    approved_functions: frozenset[str] = frozenset()
    unavailable_reason: str | None = None


@dataclass(frozen=True)
class ExecutionLimits:
    max_rows: int = HARD_MAX_ROWS
    max_bytes: int = HARD_MAX_BYTES
    statement_timeout_s: float = 10.0
    lock_timeout_s: float = 2.0
    batch_size: int = 25

    def __post_init__(self) -> None:
        self.validate()

    def validate(self) -> None:
        _require_int_in_range("max_rows", self.max_rows, 1, HARD_MAX_ROWS)
        _require_int_in_range("max_bytes", self.max_bytes, 1, HARD_MAX_BYTES)
        _require_finite_float_in_range(
            "statement_timeout_s", self.statement_timeout_s, HARD_MAX_TIMEOUT_S
        )
        _require_finite_float_in_range(
            "lock_timeout_s", self.lock_timeout_s, HARD_MAX_LOCK_TIMEOUT_S
        )
        _require_int_in_range("batch_size", self.batch_size, 1, HARD_MAX_BATCH_SIZE)


@dataclass(frozen=True)
class CredentialLease:
    """Short-lived, server-only credential materialized after authorization."""

    database_id: UUID
    dialect: str
    secret_uri_or_payload: str
    source_schema: str | None = None
    key_version: str = "aesgcm-v1"

    def fingerprint(self) -> str:
        """Opaque SHA-256 binding key for this lease without exposing its secret."""
        payload = json.dumps(
            [
                str(self.database_id),
                self.dialect,
                self.source_schema,
                self.key_version,
                hashlib.sha256(self.secret_uri_or_payload.encode("utf-8")).hexdigest(),
            ],
            separators=(",", ":"),
        ).encode("utf-8")
        return hashlib.sha256(payload).hexdigest()

    def __repr__(self) -> str:
        return (
            f"CredentialLease(database_id={self.database_id!r}, "
            f"dialect={self.dialect!r}, source_schema={self.source_schema!r}, "
            f"key_version={self.key_version!r})"
        )


def make_plan_hash(
    sql: str,
    *,
    database_id: UUID | None = None,
    dialect: str | None = None,
    source_schema: str | None = None,
    policy_version: str | int | None = None,
    schema_version: str | int | None = None,
) -> str:
    payload = json.dumps(
        [
            "plan-v2",
            str(database_id) if database_id is not None else None,
            dialect,
            source_schema,
            policy_version,
            schema_version,
            sql,
        ],
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


@dataclass(frozen=True)
class CompiledPlan:
    """Opaque read-only execution plan bound to one source, policy, and lease."""

    database_id: UUID
    dialect: str
    sql: str
    plan_hash: str
    lease_fingerprint: str
    policy_version: str | int | None = None
    schema_version: str | int | None = None
    source_schema: str | None = None


def create_compiled_plan(
    lease: CredentialLease,
    sql: str,
    *,
    sql_dialect: str,
    policy_version: str | int | None = None,
    schema_version: str | int | None = None,
) -> CompiledPlan:
    """Bind a compiler-validated SQL string to its target CredentialLease."""
    return CompiledPlan(
        database_id=lease.database_id,
        dialect=sql_dialect,
        sql=sql,
        plan_hash=make_plan_hash(
            sql,
            database_id=lease.database_id,
            dialect=sql_dialect,
            source_schema=lease.source_schema,
            policy_version=policy_version,
            schema_version=schema_version,
        ),
        lease_fingerprint=lease.fingerprint(),
        policy_version=policy_version,
        schema_version=schema_version,
        source_schema=lease.source_schema,
    )


def verify_plan_binding(
    plan: CompiledPlan,
    lease: CredentialLease,
    *,
    expected_sql_dialect: str,
) -> None:
    """Fail closed if a plan was built for another source, lease, dialect, or altered."""
    if plan.database_id != lease.database_id:
        raise AdapterPlanError("Compiled plan database_id does not match the connected source.")
    if plan.dialect != expected_sql_dialect:
        raise AdapterPlanError("Compiled plan dialect does not match the connected adapter.")
    if plan.source_schema != lease.source_schema:
        raise AdapterPlanError("Compiled plan source_schema does not match the connected source.")
    if plan.lease_fingerprint != lease.fingerprint():
        raise AdapterPlanError("Compiled plan is not bound to the active credential lease.")
    expected_hash = make_plan_hash(
        plan.sql,
        database_id=plan.database_id,
        dialect=plan.dialect,
        source_schema=plan.source_schema,
        policy_version=plan.policy_version,
        schema_version=plan.schema_version,
    )
    if plan.plan_hash != expected_hash:
        raise AdapterPlanError("Compiled plan hash mismatch; plan may be stale or modified.")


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
    def on_cancel(self, callback: Callable[[], None]) -> Callable[[], None]: ...


class SimpleCancellationToken:
    """Thread-safe cancellation token supporting callback unsubscription."""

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
            callback()

    @property
    def callback_count(self) -> int:
        with self._lock:
            return len(self._callbacks)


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


def normalize_allowed_hosts(allowed_hosts: frozenset[str]) -> frozenset[str]:
    """Normalize allowlist entries, accepting both `::1:port` and `[::1]:port`."""
    normalized: set[str] = set()
    for entry in allowed_hosts:
        clean = entry.strip().lower()
        if not clean:
            continue
        normalized.add(clean)
        if clean.startswith("[") and "]:" in clean:
            host, port = clean[1:].split("]:", 1)
            normalized.add(f"{host}:{port}")
    return frozenset(normalized)


def utf8_row_bytes(row: Any) -> int:
    """Compute consistent UTF-8 serialized byte estimate across all dialects."""
    return sum(len(str(value).encode("utf-8")) for value in row)
