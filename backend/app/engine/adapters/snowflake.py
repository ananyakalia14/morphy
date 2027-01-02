"""Read-only Snowflake adapter implementing the unified DatabaseAdapter contract.

Uses a lazy import of snowflake.connector (install backend/requirements-snowflake.txt)
so core MORPHY builds stay lightweight. Enforces:
- Strict TLS verify-full (insecure_mode=False, ocsp_fail_open=False).
- Strict host allowlist (*.snowflakecomputing.com or explicit allowlist entries).
- Credential redaction across target repr, logs, and normalized Adapter*Errors.
- Single read-only SELECT / SetOperation AST validation blocking DML/DDL, COPY,
  PUT, GET, LIST, REMOVE, STAGE references (@stage), multi-statements, SYSTEM$*
  calls, and external/table-valued functions.
- Server-side STATEMENT_TIMEOUT_IN_SECONDS, query_id cancellation (abort_query
  with SYSTEM$CANCEL_QUERY fallback), bounded rows/UTF-8 bytes, and a 4,096
  column schema reflection cap.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import math
import re
import time
from typing import Any, Callable
from urllib.parse import parse_qs, unquote, urlsplit

import sqlglot
from sqlglot import expressions as exp
from sqlglot.errors import SqlglotError

from ..security import FUNCTIONS
from .base import (
    HARD_MAX_BYTES,
    AdapterAuthError,
    AdapterCancelled,
    AdapterCapabilities,
    AdapterConfigError,
    AdapterLimitExceeded,
    AdapterNotConfigured,
    AdapterPlanError,
    AdapterTimeout,
    AdapterUnavailable,
    CancellationToken,
    CompiledPlan,
    ConnectionTestResult,
    CredentialLease,
    ExecutionLimits,
    ForeignKeyEdge,
    QueryResult,
    normalize_allowed_hosts,
    utf8_row_bytes,
    verify_plan_binding,
)

_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")
_HOST_RE = re.compile(
    r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$"
)
_SNOWFLAKE_SUFFIX = ".snowflakecomputing.com"
_ALLOWED_URI_PARAMS = frozenset({"warehouse", "role", "schema", "sslmode"})
_FORBIDDEN_SCHEMAS = frozenset({"information_schema", "snowflake"})
_FORBIDDEN_FUNCTIONS = frozenset(
    {
        "copy",
        "copy_history",
        "external_function",
        "flatten",
        "generator",
        "get",
        "get_ddl",
        "get_object_references",
        "http_request",
        "infer_schema",
        "list",
        "login_history",
        "access_history",
        "parse_url",
        "pipe_usage_history",
        "put",
        "query_history",
        "remove",
        "result_scan",
        "rm",
        "split_to_table",
        "stage",
        "strtok_split_to_table",
        "table",
        "task_history",
        "validate",
        "validate_pipe_load",
    }
)


@dataclass(frozen=True)
class _SnowflakeTarget:
    host: str
    port: int
    account: str
    database: str
    schema: str
    warehouse: str | None
    role: str | None
    username: str = field(repr=False)
    password: str = field(repr=False)

    def __repr__(self) -> str:
        return (
            f"_SnowflakeTarget(host={self.host!r}, port={self.port!r}, "
            f"database={self.database!r}, schema={self.schema!r}, "
            f"warehouse={self.warehouse!r}, role={self.role!r})"
        )


def _host_matches_allowlist(host: str, port: int, allowed_hosts: frozenset[str]) -> bool:
    normalized = normalize_allowed_hosts(allowed_hosts)
    if not normalized:
        return False
    if f"{host}:{port}" in normalized or host in normalized:
        return True
    if "*.snowflakecomputing.com" in normalized or "*.snowflakecomputing.com:443" in normalized:
        if host.endswith(_SNOWFLAKE_SUFFIX) and port == 443:
            prefix = host[: -len(_SNOWFLAKE_SUFFIX)]
            if prefix and all(
                re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label)
                for label in prefix.split(".")
            ):
                return True
    return False


def _parse_snowflake_uri(uri: str, allowed_hosts: frozenset[str]) -> _SnowflakeTarget:
    if not isinstance(uri, str) or not uri or any(ord(ch) < 32 for ch in uri):
        raise AdapterConfigError("Invalid Snowflake connection URI.")
    parts = urlsplit(uri)
    if parts.scheme != "snowflake":
        raise AdapterConfigError("Snowflake URI must use snowflake:// scheme with TLS verify-full.")
    if parts.fragment:
        raise AdapterConfigError("Snowflake URI must not contain a fragment.")
    if not parts.hostname:
        raise AdapterConfigError("Snowflake URI must include a hostname.")
    authority_host_port = parts.netloc.rsplit("@", 1)[-1]
    if "," in authority_host_port or "%" in authority_host_port:
        raise AdapterConfigError("Snowflake URI contains an invalid or ambiguous host.")
    try:
        port = parts.port
    except ValueError:
        raise AdapterConfigError("Snowflake URI contains an invalid port.") from None
    if port is None:
        port = 443
    if not (1 <= port <= 65535):
        raise AdapterConfigError("Snowflake URI port must be between 1 and 65535.")

    host = parts.hostname.lower()
    if ".." in host or not _HOST_RE.fullmatch(host):
        raise AdapterConfigError("Snowflake URI hostname is invalid.")

    params = parse_qs(parts.query, keep_blank_values=True)
    for key, values in params.items():
        if key not in _ALLOWED_URI_PARAMS:
            raise AdapterConfigError(f"Unsupported Snowflake URI parameter: {key}.")
        if len(values) != 1:
            raise AdapterConfigError(f"Duplicate Snowflake URI parameter: {key}.")

    sslmode = params.get("sslmode", ["verify-full"])[0]
    if sslmode != "verify-full":
        raise AdapterConfigError(
            "Snowflake connections require sslmode=verify-full (TLS cannot be disabled)."
        )

    if not _host_matches_allowlist(host, port, allowed_hosts):
        raise AdapterConfigError("Snowflake host is not in the configured target allowlist.")

    path_parts = [unquote(seg) for seg in parts.path.split("/") if seg]
    if not (1 <= len(path_parts) <= 2):
        raise AdapterConfigError("Snowflake URI must specify /<database> or /<database>/<schema>.")
    database = path_parts[0]
    schema = path_parts[1] if len(path_parts) == 2 else params.get("schema", ["PUBLIC"])[0]
    if not _IDENT_RE.fullmatch(database) or not _IDENT_RE.fullmatch(schema):
        raise AdapterConfigError("Invalid Snowflake database or schema identifier.")
    if schema.lower() in _FORBIDDEN_SCHEMAS:
        raise AdapterConfigError("Target Snowflake schema cannot be a system schema.")

    warehouse = params.get("warehouse", [None])[0]
    if warehouse is not None and not _IDENT_RE.fullmatch(warehouse):
        raise AdapterConfigError("Invalid Snowflake warehouse identifier.")
    role = params.get("role", [None])[0]
    if role is not None and not _IDENT_RE.fullmatch(role):
        raise AdapterConfigError("Invalid Snowflake role identifier.")

    username = unquote(parts.username) if parts.username else ""
    password = unquote(parts.password) if parts.password else ""
    if not username or not password:
        raise AdapterConfigError("Snowflake URI requires explicit read-only credentials.")

    account = host[: -len(_SNOWFLAKE_SUFFIX)] if host.endswith(_SNOWFLAKE_SUFFIX) else host
    return _SnowflakeTarget(
        host=host,
        port=port,
        account=account,
        database=database,
        schema=schema,
        warehouse=warehouse,
        role=role,
        username=username,
        password=password,
    )


def _forbidden_ast_types() -> tuple[type[Any], ...]:
    names = (
        "DDL",
        "DML",
        "Copy",
        "Put",
        "Command",
        "Into",
        "Lock",
        "Stage",
        "Parameter",
        "SessionParameter",
        "Placeholder",
        "PropertyEQ",
        "Lateral",
        "TableSample",
        "Hint",
        "Declare",
        "EndStatement",
        "TableFromRows",
        "Explode",
        "ExplodingGenerateSeries",
        "Flatten",
        "Unnest",
        "Generator",
    )
    return tuple(getattr(exp, name) for name in names if hasattr(exp, name))


_FORBIDDEN_AST_NODES = _forbidden_ast_types()


def _validate_snowflake_ast(sql: str) -> None:
    if not isinstance(sql, str) or not sql.strip():
        raise AdapterPlanError("Compiled Snowflake SQL plan is empty.")
    if "\x00" in sql:
        raise AdapterPlanError("Snowflake SQL plan must not contain NUL bytes.")
    stripped = sql.strip()
    if ";" in stripped.rstrip(";"):
        raise AdapterPlanError("Multi-statement Snowflake SQL is forbidden.")
    try:
        statements = [stmt for stmt in sqlglot.parse(stripped, read="snowflake") if stmt is not None]
    except SqlglotError:
        raise AdapterPlanError("Snowflake SQL plan failed syntax validation.") from None
    if len(statements) != 1:
        raise AdapterPlanError("Only a single read-only SELECT statement is allowed on Snowflake.")
    tree = statements[0]
    if not isinstance(tree, (exp.Select, exp.SetOperation)):
        raise AdapterPlanError("Only read-only SELECT queries are allowed on Snowflake.")
    if any(with_.args.get("recursive") for with_ in tree.find_all(exp.With)):
        raise AdapterPlanError("Recursive CTEs are forbidden on Snowflake.")
    if any(tree.find_all(*_FORBIDDEN_AST_NODES)):
        raise AdapterPlanError("Snowflake query contains forbidden statement or stage syntax.")

    cte_names = {
        cte.alias_or_name.lower() for cte in tree.find_all(exp.CTE) if cte.alias_or_name
    }
    for table in tree.find_all(exp.Table):
        raw_table = table.sql(dialect="snowflake")
        if raw_table.lstrip().startswith("@") or "@" in (table.name or "") or "@" in (table.db or ""):
            raise AdapterPlanError("Stage references (@stage) are forbidden on Snowflake.")
        db_name = (table.db or "").lower()
        cat_name = (table.catalog or "").lower()
        t_name = (table.name or "").lower()
        if cat_name in _FORBIDDEN_SCHEMAS or db_name in _FORBIDDEN_SCHEMAS or db_name == "account_usage":
            raise AdapterPlanError(
                f"Access to Snowflake schema '{cat_name or db_name}' is forbidden."
            )
        if t_name in _FORBIDDEN_SCHEMAS and t_name not in cte_names:
            raise AdapterPlanError("Access to Snowflake system tables is forbidden.")
    for node in tree.find_all(exp.Var):
        if (node.name or "").startswith("@"):
            raise AdapterPlanError("Stage references (@stage) are forbidden on Snowflake.")
    for func in tree.find_all(exp.Func):
        if isinstance(func, (exp.And, exp.Or, exp.Exists)):
            continue
        names = {
            (func.sql_name() or "").lower(),
            (getattr(func, "name", "") or "").lower(),
        }
        if any(n.startswith("system$") for n in names if n):
            raise AdapterPlanError("Snowflake SYSTEM$ functions are forbidden.")
        if names & _FORBIDDEN_FUNCTIONS:
            raise AdapterPlanError("Forbidden Snowflake function in query plan.")


def _map_snowflake_error(error: BaseException) -> AdapterAuthError | AdapterPlanError | AdapterTimeout | AdapterCancelled | AdapterUnavailable:
    name = type(error).__name__
    errno = getattr(error, "errno", None)
    if errno in {250001, 250003, 390100, 390111, 390114, 3001, 3003} or "Auth" in name or "Forbidden" in name:
        return AdapterAuthError("Snowflake rejected authentication or read permission.")
    if errno in {604, 630} or "Timeout" in name:
        return AdapterTimeout("Snowflake query exceeded timeout.")
    if errno in {607, 608} or "Cancel" in name:
        return AdapterCancelled("Snowflake query was cancelled.")
    if errno in {1003, 2003} or "ProgrammingError" in name:
        return AdapterPlanError("Snowflake rejected the compiled query plan.")
    return AdapterUnavailable("Snowflake source is temporarily unavailable.")


class SnowflakeAdapter:
    """Read-only Snowflake adapter with lazy connector import and strict guardrails."""

    def __init__(
        self,
        allowed_hosts: frozenset[str] = frozenset(),
        *,
        connector_factory: Callable[[dict[str, Any]], Any] | None = None,
    ) -> None:
        self._allowed_hosts = normalize_allowed_hosts(allowed_hosts)
        self._connector_factory = connector_factory
        self._lease: CredentialLease | None = None
        self._target: _SnowflakeTarget | None = None
        self._conn: Any = None
        self._active_query_id: str | None = None

    def get_capabilities(self) -> AdapterCapabilities:
        return AdapterCapabilities(
            dialect="snowflake",
            sql_dialect="snowflake",
            supports_remote_uri=True,
            supports_file_import=False,
            supports_foreign_keys=False,
            supports_explain_plan=True,
            supports_cancellation=True,
            supports_pooling=False,
            supports_tls_verify_full=True,
            supports_binary_equality=False,
            approved_functions=frozenset(FUNCTIONS),
            unavailable_reason="externally_blocked_unverified_sandbox",
        )

    def _open_connection(self, target: _SnowflakeTarget) -> Any:
        kwargs: dict[str, Any] = {
            "user": target.username,
            "password": target.password,
            "account": target.account,
            "host": target.host,
            "port": target.port,
            "protocol": "https",
            "database": target.database,
            "schema": target.schema,
            "insecure_mode": False,
            "ocsp_fail_open": False,
            "validate_default_parameters": True,
            "login_timeout": 10,
            "network_timeout": 10,
            "autocommit": False,
            "client_session_keep_alive": False,
            "application": "MORPHY_RO",
            "session_parameters": {
                "STATEMENT_TIMEOUT_IN_SECONDS": 10,
                "CLIENT_RESULT_PREFETCH_SLOTS": 1,
            },
        }
        if target.warehouse:
            kwargs["warehouse"] = target.warehouse
        if target.role:
            kwargs["role"] = target.role

        if self._connector_factory is not None:
            return self._connector_factory(kwargs)
        try:
            import snowflake.connector  # type: ignore[import-not-found]
        except ImportError:
            raise AdapterNotConfigured(
                "Install backend/requirements-snowflake.txt to enable Snowflake connections."
            ) from None
        return snowflake.connector.connect(**kwargs)

    def _require_session(self) -> tuple[CredentialLease, _SnowflakeTarget, Any]:
        if self._lease is None or self._target is None or self._conn is None:
            raise AdapterConfigError("Connect the Snowflake adapter first.")
        return self._lease, self._target, self._conn

    async def connect(self, lease: CredentialLease) -> None:
        if lease.dialect != "snowflake":
            raise AdapterConfigError("SnowflakeAdapter only accepts snowflake leases.")
        target = _parse_snowflake_uri(lease.secret_uri_or_payload, self._allowed_hosts)
        if lease.source_schema is not None and lease.source_schema != target.schema:
            raise AdapterConfigError("Credential lease source_schema does not match URI schema.")
        conn = None
        try:
            conn = await asyncio.to_thread(self._open_connection, target)
            await asyncio.to_thread(self._ping_sync, conn)
        except (AdapterNotConfigured, AdapterConfigError, AdapterAuthError, AdapterTimeout, AdapterCancelled, AdapterUnavailable):
            self._close_conn_quietly(conn)
            raise
        except Exception as error:
            self._close_conn_quietly(conn)
            raise _map_snowflake_error(error) from None
        await self.close()
        self._lease = lease
        self._target = target
        self._conn = conn

    @staticmethod
    def _ping_sync(conn: Any) -> None:
        cur = conn.cursor()
        try:
            cur.execute("SELECT 1", timeout=10)
            cur.fetchone()
        finally:
            cur.close()

    @staticmethod
    def _close_conn_quietly(conn: Any) -> None:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass

    async def test_connection(self, lease: CredentialLease) -> ConnectionTestResult:
        started = time.perf_counter()
        try:
            await self.connect(lease)
            schema = await self.reflect_schema()
            return ConnectionTestResult(
                ok=True,
                latency_ms=round((time.perf_counter() - started) * 1000, 2),
                table_count=len(schema),
            )
        except (
            AdapterNotConfigured,
            AdapterConfigError,
            AdapterAuthError,
            AdapterPlanError,
            AdapterTimeout,
            AdapterCancelled,
            AdapterUnavailable,
        ) as error:
            return ConnectionTestResult(
                ok=False,
                latency_ms=round((time.perf_counter() - started) * 1000, 2),
                error_code=error.code,
                safe_hint=str(error),
            )
        finally:
            await self.close()

    def _reflect_schema_sync(self, conn: Any, target: _SnowflakeTarget) -> dict[str, dict[str, str]]:
        cur = conn.cursor()
        try:
            cur.execute(
                "SELECT TABLE_NAME, COLUMN_NAME, DATA_TYPE "
                "FROM INFORMATION_SCHEMA.COLUMNS "
                "WHERE TABLE_SCHEMA = %s "
                "ORDER BY TABLE_NAME, ORDINAL_POSITION "
                "LIMIT 4097",
                (target.schema,),
                timeout=10,
            )
            schema: dict[str, dict[str, str]] = {}
            col_count = 0
            while True:
                batch = cur.fetchmany(256)
                if not batch:
                    break
                for row in batch:
                    if len(row) != 3:
                        continue
                    col_count += 1
                    if col_count > 4096:
                        raise AdapterConfigError(
                            "Use a Snowflake schema with at most 4,096 reflected columns."
                        )
                    schema.setdefault(str(row[0]), {})[str(row[1])] = str(row[2])
            return schema
        finally:
            cur.close()

    async def reflect_schema(self) -> dict[str, dict[str, str]]:
        _, target, conn = self._require_session()
        try:
            return await asyncio.to_thread(self._reflect_schema_sync, conn, target)
        except AdapterConfigError:
            raise
        except Exception as error:
            raise _map_snowflake_error(error) from None

    async def discover_foreign_keys(self) -> list[ForeignKeyEdge]:
        self._require_session()
        return []

    async def validate_plan(self, plan: CompiledPlan) -> None:
        lease, _, _ = self._require_session()
        verify_plan_binding(plan, lease, expected_sql_dialect="snowflake")
        _validate_snowflake_ast(plan.sql)

    def _abort_sync(self, conn: Any, query_id: str | None) -> None:
        if not query_id or conn is None:
            return
        cur = None
        try:
            cur = conn.cursor()
            if hasattr(cur, "abort_query"):
                cur.abort_query(query_id)
                return
            if hasattr(conn, "abort_query"):
                conn.abort_query(query_id)
                return
            cur.execute("SELECT SYSTEM$CANCEL_QUERY(%s)", (query_id,), timeout=5)
        except Exception:
            if cur is not None:
                try:
                    cur.execute("SELECT SYSTEM$CANCEL_QUERY(%s)", (query_id,), timeout=5)
                except Exception:
                    pass
        finally:
            if cur is not None:
                try:
                    cur.close()
                except Exception:
                    pass

    def _execute_sync(
        self,
        conn: Any,
        plan: CompiledPlan,
        limits: ExecutionLimits,
        cancel: CancellationToken | None,
    ) -> QueryResult:
        started = time.perf_counter()
        timeout_s = max(1, math.ceil(limits.statement_timeout_s))
        cur = conn.cursor()
        rows: list[list[Any]] = []
        bytes_read = 0
        truncated = False
        columns: list[str] = []
        column_types: list[str] = []
        deadline = time.monotonic() + limits.statement_timeout_s

        try:
            cur.execute(
                "ALTER SESSION SET STATEMENT_TIMEOUT_IN_SECONDS = %s",
                (timeout_s,),
                timeout=timeout_s,
            )
            cur.execute(plan.sql.rstrip().rstrip(";"), timeout=timeout_s)
            qid = getattr(cur, "sfqid", None)
            if isinstance(qid, str) and qid:
                self._active_query_id = qid

            desc = getattr(cur, "description", None) or ()
            columns = [str(col[0]) for col in desc]
            column_types = [str(col[1]) if len(col) > 1 else "unknown" for col in desc]

            while True:
                if cancel is not None and cancel.is_cancelled():
                    self._abort_sync(conn, self._active_query_id)
                    raise AdapterCancelled("Snowflake query cancelled.")
                if time.monotonic() > deadline:
                    self._abort_sync(conn, self._active_query_id)
                    raise AdapterTimeout("Snowflake query exceeded statement_timeout_s.")
                batch = cur.fetchmany(limits.batch_size)
                if not batch:
                    break
                for raw_row in batch:
                    if cancel is not None and cancel.is_cancelled():
                        self._abort_sync(conn, self._active_query_id)
                        raise AdapterCancelled("Snowflake query cancelled.")
                    if len(rows) >= limits.max_rows:
                        truncated = True
                        break
                    values = list(raw_row)
                    row_size = utf8_row_bytes(values)
                    if bytes_read + row_size > limits.max_bytes:
                        raise AdapterLimitExceeded(
                            "Snowflake result exceeded configured max_bytes limit."
                        )
                    bytes_read += row_size
                    rows.append(values)
                if truncated:
                    break
        finally:
            self._active_query_id = None
            try:
                cur.close()
            except Exception:
                pass

        return QueryResult(
            columns=columns,
            column_types=column_types,
            rows=rows,
            row_count=len(rows),
            truncated=truncated,
            elapsed_ms=round((time.perf_counter() - started) * 1000, 2),
            bytes_read=bytes_read,
            sql=plan.sql,
        )

    async def execute_readonly(
        self,
        plan: CompiledPlan,
        limits: ExecutionLimits,
        cancel: CancellationToken | None = None,
    ) -> QueryResult:
        lease, _, conn = self._require_session()
        limits.validate()
        verify_plan_binding(plan, lease, expected_sql_dialect="snowflake")
        _validate_snowflake_ast(plan.sql)
        if cancel is not None and cancel.is_cancelled():
            raise AdapterCancelled("Query cancelled before execution.")

        unsubscribe = None
        if cancel is not None:
            def _on_cancel() -> None:
                qid = self._active_query_id
                if qid:
                    self._abort_sync(conn, qid)

            unsubscribe = cancel.on_cancel(_on_cancel)

        try:
            async with asyncio.timeout(limits.statement_timeout_s):
                return await asyncio.to_thread(self._execute_sync, conn, plan, limits, cancel)
        except TimeoutError:
            self._abort_sync(conn, self._active_query_id)
            raise AdapterTimeout("Snowflake query exceeded statement_timeout_s.") from None
        except (
            AdapterAuthError,
            AdapterCancelled,
            AdapterLimitExceeded,
            AdapterPlanError,
            AdapterTimeout,
            AdapterUnavailable,
        ):
            raise
        except Exception as error:
            if cancel is not None and cancel.is_cancelled():
                raise AdapterCancelled("Snowflake query cancelled.") from None
            raise _map_snowflake_error(error) from None
        finally:
            if unsubscribe is not None:
                unsubscribe()

    async def cancel_query(self, query_id: str | None = None) -> None:
        qid = query_id or self._active_query_id
        conn = self._conn
        if not qid or conn is None:
            return
        await asyncio.to_thread(self._abort_sync, conn, qid)

    async def close(self) -> None:
        conn = self._conn
        self._conn = None
        self._lease = None
        self._target = None
        self._active_query_id = None
        if conn is not None:
            await asyncio.to_thread(self._close_conn_quietly, conn)
