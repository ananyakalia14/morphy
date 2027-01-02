"""Isolated local read-only MongoDB adapter (P5-03).

Implements MongoReadAdapter strictly per docs/contracts/mongodb-readonly-v1.md:
- Local loopback fixture ONLY in v1 (`mongodb://` with explicit `host:port`,
  `directConnection=true`, approved `authSource`, target allowlist).
- Rejects `mongodb+srv://`, multi-seed URIs, Unix sockets, non-loopback hosts,
  arbitrary URI options, TLS bypass flags, proxies, and host encoding ambiguities.
- Calls ONLY `collection.aggregate(...)` with `allowDiskUse=False`, `maxTimeMS`,
  simple binary collation, bounded batch size, row/byte limits, and strict runtime
  output BSON scalar type validation.
- Closes cursor/client on completion, timeout, limit, or error; never returns
  partial results or leaks raw driver exceptions, URIs, documents, or predicates.
- Production capability registry remains UNAVAILABLE pending typed API/worker gate.
"""

from __future__ import annotations

import asyncio
import copy
from dataclasses import dataclass
import math
import time
from typing import Any, Protocol, runtime_checkable
from urllib.parse import parse_qs, unquote, urlsplit

from ..mongo_policy import (
    IDENT_RE,
    INT32_MAX,
    INT32_MIN,
    INT64_MAX,
    INT64_MIN,
    MongoEffectivePolicy,
    MongoPolicyError,
    MongoReadPlan,
    MongoSchemaSnapshot,
    verify_mongo_plan_binding,
)
from .base import (
    AdapterAuthError,
    AdapterCapabilities,
    AdapterConfigError,
    AdapterLimitExceeded,
    AdapterNotConfigured,
    AdapterTimeout,
    AdapterUnavailable,
    CredentialLease,
    ExecutionLimits,
    QueryResult,
    normalize_allowed_hosts,
    utf8_row_bytes,
)

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1"})
_ALLOWED_URI_PARAMS = frozenset({"directConnection", "authSource"})


@runtime_checkable
class MongoReadAdapter(Protocol):
    def get_capabilities(self) -> AdapterCapabilities: ...

    async def connect(self, lease: CredentialLease) -> None: ...

    async def execute_readonly(
        self,
        plan: MongoReadPlan,
        limits: ExecutionLimits,
        *,
        snapshot: MongoSchemaSnapshot,
        policy: MongoEffectivePolicy,
    ) -> QueryResult: ...

    async def close(self) -> None: ...


@dataclass(frozen=True)
class _LocalMongoTarget:
    host: str
    port: int
    database: str
    username: str
    password: str
    auth_source: str

    def __repr__(self) -> str:
        return (
            f"_LocalMongoTarget(host={self.host!r}, port={self.port!r}, "
            f"database={self.database!r}, auth_source={self.auth_source!r})"
        )


def _format_allowlist_candidates(host: str, port: int) -> tuple[str, ...]:
    lower = host.lower()
    if ":" in lower:
        return (f"[{lower}]:{port}", f"{lower}:{port}")
    return (f"{lower}:{port}",)


def _parse_local_mongo_uri(
    uri: str,
    allowed_hosts: frozenset[str],
    approved_auth_sources: frozenset[str] = frozenset(),
) -> _LocalMongoTarget:
    """Strict SSRF-safe parser for v1 loopback-only MongoDB CI fixture URIs."""
    if not isinstance(uri, str) or not uri or any(ord(ch) < 32 or ch.isspace() for ch in uri):
        raise AdapterConfigError("Invalid MongoDB connection URI.")
    if uri.startswith("mongodb+srv://"):
        raise AdapterConfigError("mongodb+srv:// discovery is forbidden in MongoDB v1.")
    if not uri.startswith("mongodb://"):
        raise AdapterConfigError("MongoDB URI must use mongodb:// scheme.")
    if "#" in uri:
        raise AdapterConfigError("MongoDB URI must not contain a fragment.")

    parts = urlsplit(uri)
    # Reject multi-seed comma lists, Unix sockets (%2F), or encoded hosts (%).
    authority_host_port = parts.netloc.rsplit("@", 1)[-1]
    if "," in authority_host_port or "%" in authority_host_port:
        raise AdapterConfigError("Multi-seed, Unix socket, or encoded MongoDB hosts are forbidden.")
    if not parts.hostname:
        raise AdapterConfigError("MongoDB URI must include an explicit host.")
    try:
        port = parts.port
    except ValueError:
        raise AdapterConfigError("MongoDB URI contains an invalid port.") from None
    if port is None or not (1 <= port <= 65535):
        raise AdapterConfigError("MongoDB URI must specify an explicit port (1..65535).")

    host = parts.hostname.lower()
    if host not in _LOOPBACK_HOSTS:
        raise AdapterConfigError(
            "MongoDB v1 allows explicit loopback fixture hosts only (no remote plaintext)."
        )

    normalized = normalize_allowed_hosts(allowed_hosts)
    if not normalized or not any(c in normalized for c in _format_allowlist_candidates(host, port)):
        raise AdapterConfigError("MongoDB host is not in the configured target allowlist.")

    database = unquote(parts.path.lstrip("/"))
    if not IDENT_RE.fullmatch(database):
        raise AdapterConfigError("MongoDB URI must specify a valid single database name.")

    params = parse_qs(parts.query, keep_blank_values=True)
    for key, values in params.items():
        if key not in _ALLOWED_URI_PARAMS:
            raise AdapterConfigError(f"Unsupported MongoDB URI parameter: {key}.")
        if len(values) != 1:
            raise AdapterConfigError(f"Duplicate MongoDB URI parameter: {key}.")

    if params.get("directConnection", [None])[0] != "true":
        raise AdapterConfigError("MongoDB v1 requires directConnection=true.")

    auth_source = params.get("authSource", [database])[0]
    if not IDENT_RE.fullmatch(auth_source):
        raise AdapterConfigError("Invalid MongoDB authSource.")
    allowed_auth = approved_auth_sources or frozenset({database, "admin"})
    if auth_source not in allowed_auth:
        raise AdapterConfigError("MongoDB authSource is not approved.")

    username = unquote(parts.username) if parts.username else ""
    password = unquote(parts.password) if parts.password else ""
    if not username or not password:
        raise AdapterConfigError("MongoDB URI requires explicit read-only credentials.")

    return _LocalMongoTarget(
        host=host,
        port=port,
        database=database,
        username=username,
        password=password,
        auth_source=auth_source,
    )


def _apply_bson_long_literals(
    pipeline: tuple[dict[str, Any], ...],
    field_types: dict[str, str],
    int64_cls: Any,
) -> list[dict[str, Any]]:
    """Deep-copy pipeline and cast long literal operands to bson.Int64."""
    cloned = copy.deepcopy(list(pipeline))
    match_expr = cloned[0]["$match"]["$expr"]["$and"]
    for clause in match_expr:
        op, args = next(iter(clause.items()))
        if not isinstance(args, list) or len(args) != 2:
            continue
        lhs, rhs = args
        if (
            isinstance(lhs, str)
            and lhs.startswith("$")
            and isinstance(rhs, dict)
            and "$literal" in rhs
        ):
            fname = lhs[1:]
            if field_types.get(fname) == "long" and type(rhs["$literal"]) is int:
                rhs["$literal"] = int64_cls(rhs["$literal"])
    return cloned


def _validate_output_scalar(value: Any, expected_type: str, *, allow_count_int: bool = False) -> Any:
    """Enforce strict runtime scalar BSON type validation on returned cells."""
    if expected_type == "string":
        if type(value) is not str:
            raise AdapterUnavailable("MongoDB returned unexpected non-string value.")
        return value
    if expected_type == "bool":
        if type(value) is not bool:
            raise AdapterUnavailable("MongoDB returned unexpected non-boolean value.")
        return value
    if expected_type == "int":
        if type(value) is not int or not (INT32_MIN <= value <= INT32_MAX):
            raise AdapterUnavailable("MongoDB returned unexpected non-int32 value.")
        return value
    if expected_type == "long":
        # Accept bson.Int64 (subclass of int) or int32 for $count/$sum:1 outputs.
        if isinstance(value, bool) or not isinstance(value, int):
            raise AdapterUnavailable("MongoDB returned unexpected non-int64 value.")
        if not allow_count_int and type(value).__name__ != "Int64":
            raise AdapterUnavailable("MongoDB returned unexpected non-int64 value.")
        if not (INT64_MIN <= int(value) <= INT64_MAX):
            raise AdapterUnavailable("MongoDB returned out-of-range integer value.")
        return int(value)
    raise AdapterUnavailable("MongoDB returned unsupported column type.")


def _map_pymongo_error(error: BaseException) -> AdapterAuthError | AdapterTimeout | AdapterUnavailable:
    name = type(error).__name__
    code = getattr(error, "code", None)
    if code in {13, 18} or "Authentication" in name:
        return AdapterAuthError("MongoDB rejected authentication or read permission.")
    if code == 50 or "MaxTimeMS" in name or "ExecutionTimeout" in name or "Timeout" in name:
        return AdapterTimeout("MongoDB aggregation exceeded time limit.")
    return AdapterUnavailable("MongoDB query failed or source is unavailable.")


class MongoDbAdapter:
    """Isolated local read-only MongoDB adapter (registry remains unavailable)."""

    def __init__(
        self,
        allowed_hosts: frozenset[str] = frozenset(),
        *,
        approved_auth_sources: frozenset[str] = frozenset(),
        client_factory: Any = None,
    ) -> None:
        self._allowed_hosts = normalize_allowed_hosts(allowed_hosts)
        self._approved_auth_sources = frozenset(approved_auth_sources)
        self._client_factory = client_factory
        self._lease: CredentialLease | None = None
        self._target: _LocalMongoTarget | None = None
        self._client: Any = None

    def get_capabilities(self) -> AdapterCapabilities:
        return AdapterCapabilities(
            dialect="mongodb",
            sql_dialect="mongodb",
            supports_remote_uri=False,
            supports_file_import=False,
            supports_foreign_keys=False,
            supports_explain_plan=False,
            supports_cancellation=False,
            supports_pooling=False,
            supports_tls_verify_full=True,
            supports_binary_equality=True,
            unavailable_reason="requires_typed_api_and_worker_integration",
        )

    def _build_client(self, target: _LocalMongoTarget, timeout_ms: int = 5000) -> Any:
        if self._client_factory is not None:
            return self._client_factory(target, timeout_ms)
        try:
            from pymongo import MongoClient
        except ImportError:
            raise AdapterNotConfigured(
                "Install backend/requirements-mongodb.txt to enable local MongoDB tests."
            ) from None
        return MongoClient(
            host=target.host,
            port=target.port,
            username=target.username,
            password=target.password,
            authSource=target.auth_source,
            directConnection=True,
            tls=False,
            maxPoolSize=1,
            retryWrites=False,
            retryReads=False,
            serverSelectionTimeoutMS=timeout_ms,
            connectTimeoutMS=timeout_ms,
            socketTimeoutMS=timeout_ms,
            appname="morphy-ro",
        )

    async def connect(self, lease: CredentialLease) -> None:
        if lease.dialect != "mongodb":
            raise AdapterConfigError("MongoDbAdapter only accepts mongodb leases.")
        target = _parse_local_mongo_uri(
            lease.secret_uri_or_payload,
            self._allowed_hosts,
            self._approved_auth_sources,
        )
        if lease.source_schema != target.database:
            raise AdapterConfigError("Credential lease source_schema does not match URI database.")
        client = self._build_client(target, timeout_ms=5000)
        try:
            await asyncio.to_thread(client.admin.command, "ping")
        except (AdapterAuthError, AdapterTimeout, AdapterUnavailable):
            self._close_client_quietly(client)
            raise
        except Exception as error:
            self._close_client_quietly(client)
            raise _map_pymongo_error(error) from None
        await self.close()
        self._lease = lease
        self._target = target
        self._client = client

    def _close_client_quietly(self, client: Any) -> None:
        if client is not None:
            try:
                client.close()
            except Exception:
                pass

    def _run_aggregate_sync(
        self,
        client: Any,
        target: _LocalMongoTarget,
        plan: MongoReadPlan,
        limits: ExecutionLimits,
    ) -> tuple[list[list[Any]], bool, int]:
        try:
            from bson import Int64
        except ImportError:
            Int64 = int  # type: ignore[assignment,misc]

        exec_pipeline = _apply_bson_long_literals(plan.pipeline, dict(plan.field_types), Int64)
        max_time_ms = max(1, int(math.ceil(limits.statement_timeout_s * 1000)))
        batch_size = min(limits.batch_size, 100)
        collection = client[target.database][plan.collection]
        cursor = None
        rows: list[list[Any]] = []
        bytes_read = 0
        truncated = False
        expected_keys = set(plan.output_columns)
        deadline = time.monotonic() + limits.statement_timeout_s

        try:
            cursor = collection.aggregate(
                exec_pipeline,
                allowDiskUse=False,
                maxTimeMS=max_time_ms,
                collation={"locale": "simple"},
                batchSize=batch_size,
            )
            for doc in cursor:
                if time.monotonic() > deadline:
                    raise AdapterTimeout("MongoDB query exceeded wall timeout.")
                if not isinstance(doc, dict) or set(doc.keys()) != expected_keys:
                    raise AdapterUnavailable("MongoDB returned unexpected document schema.")
                if len(rows) >= limits.max_rows:
                    truncated = True
                    break
                row: list[Any] = []
                for col in plan.output_columns:
                    allow_count_int = (
                        (plan.operation == "count" and col == "count")
                        or (plan.operation == "group_count" and col == "count")
                    )
                    row.append(
                        _validate_output_scalar(
                            doc[col], plan.output_types[col], allow_count_int=allow_count_int
                        )
                    )
                row_size = utf8_row_bytes(row)
                if bytes_read + row_size > limits.max_bytes:
                    raise AdapterLimitExceeded("MongoDB result exceeded configured max_bytes limit.")
                bytes_read += row_size
                rows.append(row)
        except (AdapterAuthError, AdapterLimitExceeded, AdapterTimeout, AdapterUnavailable):
            raise
        except Exception as error:
            raise _map_pymongo_error(error) from None
        finally:
            if cursor is not None:
                try:
                    cursor.close()
                except Exception:
                    pass

        if plan.operation == "count" and not rows:
            rows = [[0]]
            bytes_read = utf8_row_bytes(rows[0])
        return rows, truncated, bytes_read

    async def execute_readonly(
        self,
        plan: MongoReadPlan,
        limits: ExecutionLimits,
        *,
        snapshot: MongoSchemaSnapshot,
        policy: MongoEffectivePolicy,
    ) -> QueryResult:
        if self._lease is None or self._target is None or self._client is None:
            raise AdapterConfigError("Connect the MongoDB adapter first.")
        limits.validate()
        verified = verify_mongo_plan_binding(
            plan, lease=self._lease, snapshot=snapshot, policy=policy
        )
        if verified.source_schema != self._target.database:
            raise MongoPolicyError("MongoDB plan database does not match connected target.")

        started = time.perf_counter()
        rows, truncated, bytes_read = await asyncio.to_thread(
            self._run_aggregate_sync, self._client, self._target, verified, limits
        )
        return QueryResult(
            columns=list(verified.output_columns),
            column_types=[verified.output_types[c] for c in verified.output_columns],
            rows=rows,
            row_count=len(rows),
            truncated=truncated,
            elapsed_ms=round((time.perf_counter() - started) * 1000, 2),
            bytes_read=bytes_read,
            sql="",
        )

    async def close(self) -> None:
        client = self._client
        self._client = None
        self._lease = None
        self._target = None
        self._close_client_quietly(client)
