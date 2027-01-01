"""Read-only ClickHouse HTTP adapter implementing the unified DatabaseAdapter contract.

Uses httpx (already a core backend dependency) over ClickHouse's HTTP interface:
- Strict TLS verification (verify=True) and host allowlist parity with PG/MySQL.
- Disables HTTP redirects and env proxies (follow_redirects=False, trust_env=False).
- Sends credentials only in X-ClickHouse-User / X-ClickHouse-Key headers (never URLs).
- Enforces single read-only SELECT/SetOperation AST checks blocking external I/O
  table functions, system/information_schema tables, and SETTINGS overrides.
- Streams FORMAT JSONCompactEachRowWithNamesAndTypes with strict raw and UTF-8 row
  byte limits, row truncation, statement timeouts, and mid-query cancellation.
- No SQL execution without prior verify_plan_binding() against the active lease.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import json
import math
import re
import time
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit
from uuid import uuid4

import httpx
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

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1"})
_DB_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
_FORBIDDEN_SCHEMAS = frozenset({"system", "information_schema"})
_FORBIDDEN_FUNCTIONS = frozenset(
    {
        "azureblobstorage",
        "cluster",
        "clusterallreplicas",
        "dictionary",
        "executable",
        "executablepool",
        "file",
        "gcs",
        "generate_random",
        "hdfs",
        "hdfscluster",
        "input",
        "jdbc",
        "mergetree",
        "mongodb",
        "mysql",
        "odbc",
        "postgresql",
        "redis",
        "remote",
        "remotesecure",
        "s3",
        "s3cluster",
        "sleep",
        "sleepeachrow",
        "sqlite",
        "url",
        "urlcluster",
        "view",
    }
)


@dataclass(frozen=True)
class _ClickHouseTarget:
    scheme: str  # "http" | "https"
    host: str
    port: int
    database: str
    username: str
    password: str
    verify_tls: bool

    @property
    def base_url(self) -> str:
        formatted_host = f"[{self.host}]" if ":" in self.host else self.host
        return f"{self.scheme}://{formatted_host}:{self.port}/"

    def headers(self, *, query_id: str | None = None) -> dict[str, str]:
        hdrs: dict[str, str] = {}
        if self.username:
            hdrs["X-ClickHouse-User"] = self.username
        if self.password:
            hdrs["X-ClickHouse-Key"] = self.password
        if query_id:
            hdrs["X-ClickHouse-Query-Id"] = query_id
        return hdrs

    def __repr__(self) -> str:
        return (
            f"_ClickHouseTarget(scheme={self.scheme!r}, host={self.host!r}, "
            f"port={self.port!r}, database={self.database!r}, verify_tls={self.verify_tls!r})"
        )


def _format_allowlist_candidates(host: str, port: int) -> tuple[str, ...]:
    lower = host.lower()
    if ":" in lower:
        return (f"[{lower}]:{port}", f"{lower}:{port}")
    return (f"{lower}:{port}",)


def _parse_clickhouse_uri(uri: str, allowed_hosts: frozenset[str]) -> _ClickHouseTarget:
    if not isinstance(uri, str) or not uri or any(ord(ch) < 32 for ch in uri):
        raise AdapterConfigError("Invalid ClickHouse connection URI.")
    parts = urlsplit(uri)
    if parts.scheme not in {"clickhouse", "clickhouses"}:
        raise AdapterConfigError("ClickHouse URI must use clickhouse:// or clickhouses:// scheme.")
    if parts.fragment:
        raise AdapterConfigError("ClickHouse URI must not contain a fragment.")
    if not parts.hostname:
        raise AdapterConfigError("ClickHouse URI must include a hostname.")
    try:
        port = parts.port
    except ValueError:
        raise AdapterConfigError("ClickHouse URI contains an invalid port.") from None
    if port is None:
        port = 8443 if parts.scheme == "clickhouses" else 8123
    if not (1 <= port <= 65535):
        raise AdapterConfigError("ClickHouse URI port must be between 1 and 65535.")

    database = unquote(parts.path.lstrip("/"))
    if not _DB_NAME_RE.fullmatch(database):
        raise AdapterConfigError("ClickHouse URI must specify a valid single database name.")

    params = parse_qs(parts.query, keep_blank_values=True)
    for key, values in params.items():
        if key != "sslmode":
            raise AdapterConfigError(f"Unsupported ClickHouse URI parameter: {key}.")
        if len(values) != 1:
            raise AdapterConfigError("Duplicate ClickHouse URI sslmode parameter.")

    sslmode = params.get("sslmode", ["verify-full"])[0]
    if sslmode not in {"verify-full", "disable"}:
        raise AdapterConfigError("ClickHouse sslmode must be verify-full or disable.")

    host = parts.hostname.lower()
    is_loopback = host in _LOOPBACK_HOSTS
    if sslmode == "disable":
        if parts.scheme == "clickhouses":
            raise AdapterConfigError("clickhouses:// cannot use sslmode=disable.")
        if not is_loopback:
            raise AdapterConfigError(
                "Use sslmode=verify-full for remote ClickHouse hosts. "
                "Disabling TLS is limited to loopback."
            )
        http_scheme = "http"
        verify_tls = False
    else:
        http_scheme = "https"
        verify_tls = True

    normalized = normalize_allowed_hosts(allowed_hosts)
    if not normalized:
        raise AdapterConfigError("ClickHouse host is not in the configured target allowlist.")
    candidates = _format_allowlist_candidates(host, port)
    if not any(candidate in normalized for candidate in candidates):
        raise AdapterConfigError("ClickHouse host is not in the configured target allowlist.")

    username = unquote(parts.username) if parts.username else ""
    password = unquote(parts.password) if parts.password else ""
    return _ClickHouseTarget(
        scheme=http_scheme,
        host=host,
        port=port,
        database=database,
        username=username,
        password=password,
        verify_tls=verify_tls,
    )


def _validate_readonly_ast(sql: str) -> None:
    if not isinstance(sql, str) or not sql.strip():
        raise AdapterPlanError("Compiled SQL plan is empty.")
    try:
        statements = [stmt for stmt in sqlglot.parse(sql, read="clickhouse") if stmt is not None]
    except SqlglotError:
        raise AdapterPlanError("ClickHouse SQL plan failed syntax validation.") from None
    if len(statements) != 1:
        raise AdapterPlanError("Only a single read-only SELECT statement is allowed.")
    tree = statements[0]
    if not isinstance(tree, (exp.Select, exp.SetOperation)):
        raise AdapterPlanError("Only read-only SELECT queries are allowed on ClickHouse.")
    if any(node.args.get("settings") for node in tree.walk()):
        raise AdapterPlanError("SETTINGS overrides are forbidden in ClickHouse query plans.")
    for table in tree.find_all(exp.Table):
        schema = (table.db or "").lower()
        if schema in _FORBIDDEN_SCHEMAS:
            raise AdapterPlanError(f"Access to ClickHouse schema '{schema}' is forbidden.")
    for func in tree.find_all(exp.Func):
        names = {func.sql_name().lower(), (getattr(func, "name", "") or "").lower()}
        if names & _FORBIDDEN_FUNCTIONS:
            raise AdapterPlanError("Forbidden ClickHouse function in query plan.")


def _map_http_status(status_code: int) -> AdapterAuthError | AdapterPlanError | AdapterTimeout | AdapterUnavailable:
    if status_code in {401, 403}:
        return AdapterAuthError("ClickHouse rejected authentication or read permission.")
    if status_code in {400, 422}:
        return AdapterPlanError("ClickHouse rejected the compiled query plan.")
    if status_code in {408, 504}:
        return AdapterTimeout("ClickHouse query timed out.")
    return AdapterUnavailable("ClickHouse source is temporarily unavailable.")


def _parse_json_line(raw_line: str) -> list[Any]:
    try:
        parsed = json.loads(raw_line)
    except ValueError:
        raise AdapterUnavailable("ClickHouse returned malformed JSON stream data.") from None
    if not isinstance(parsed, list):
        raise AdapterUnavailable("ClickHouse returned unexpected row structure.")
    return parsed


class ClickHouseAdapter:
    """Read-only ClickHouse HTTP adapter with strict allowlist, TLS, bounds, and cancel."""

    def __init__(self, allowed_hosts: frozenset[str] = frozenset()) -> None:
        self._allowed_hosts = normalize_allowed_hosts(allowed_hosts)
        self._lease: CredentialLease | None = None
        self._target: _ClickHouseTarget | None = None
        self._client: httpx.AsyncClient | None = None
        self._active_query_id: str | None = None

    def get_capabilities(self) -> AdapterCapabilities:
        return AdapterCapabilities(
            dialect="clickhouse",
            sql_dialect="clickhouse",
            supports_remote_uri=True,
            supports_file_import=False,
            supports_foreign_keys=False,
            supports_explain_plan=True,
            supports_cancellation=True,
            supports_pooling=False,
            supports_tls_verify_full=True,
            supports_binary_equality=False,
            approved_functions=frozenset(FUNCTIONS),
            unavailable_reason=None,
        )

    def _new_client(self, target: _ClickHouseTarget, timeout_s: float = 10.0) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            verify=target.verify_tls,
            follow_redirects=False,
            trust_env=False,
            timeout=httpx.Timeout(timeout_s, connect=min(5.0, timeout_s)),
        )

    def _require_session(self) -> tuple[CredentialLease, _ClickHouseTarget, httpx.AsyncClient]:
        if self._lease is None or self._target is None or self._client is None:
            raise AdapterConfigError("Connect the ClickHouse adapter first.")
        return self._lease, self._target, self._client

    async def connect(self, lease: CredentialLease) -> None:
        if lease.dialect != "clickhouse":
            raise AdapterConfigError("ClickHouseAdapter only accepts clickhouse leases.")
        target = _parse_clickhouse_uri(lease.secret_uri_or_payload, self._allowed_hosts)
        client = self._new_client(target, timeout_s=10.0)
        try:
            resp = await client.post(
                target.base_url,
                params={"database": target.database},
                headers=target.headers(),
                content="SELECT 1 FORMAT TabSeparated\n",
            )
            if resp.status_code != 200:
                raise _map_http_status(resp.status_code)
        except (AdapterAuthError, AdapterPlanError, AdapterTimeout, AdapterUnavailable):
            await client.aclose()
            raise
        except httpx.TimeoutException:
            await client.aclose()
            raise AdapterTimeout("ClickHouse connection probe timed out.") from None
        except httpx.HTTPError:
            await client.aclose()
            raise AdapterUnavailable(
                "Could not connect to ClickHouse. Check host allowlist and TLS settings."
            ) from None
        await self.close()
        self._lease = lease
        self._target = target
        self._client = client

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
        except (AdapterConfigError, AdapterAuthError, AdapterPlanError, AdapterTimeout, AdapterUnavailable) as error:
            return ConnectionTestResult(
                ok=False,
                latency_ms=round((time.perf_counter() - started) * 1000, 2),
                error_code=error.code,
                safe_hint=str(error),
            )
        finally:
            await self.close()

    async def reflect_schema(self) -> dict[str, dict[str, str]]:
        _, target, client = self._require_session()
        query = (
            "SELECT table, name, type FROM system.columns "
            "WHERE database = {db:String} AND table NOT LIKE '.%' "
            "ORDER BY table, position "
            "LIMIT 4097 "
            "FORMAT JSONCompactEachRow"
        )
        try:
            resp = await client.post(
                target.base_url,
                params={"database": target.database, "param_db": target.database},
                headers=target.headers(),
                content=query,
            )
            if resp.status_code != 200:
                raise _map_http_status(resp.status_code)
            if len(resp.content) > HARD_MAX_BYTES:
                raise AdapterLimitExceeded("ClickHouse schema metadata exceeded safety limit.")
            schema: dict[str, dict[str, str]] = {}
            col_count = 0
            for line in resp.text.splitlines():
                if not line.strip():
                    continue
                row = _parse_json_line(line)
                if len(row) != 3:
                    continue
                col_count += 1
                if col_count > 4096:
                    raise AdapterConfigError(
                        "Use a ClickHouse database with at most 4,096 reflected columns."
                    )
                table_name, col_name, col_type = str(row[0]), str(row[1]), str(row[2])
                schema.setdefault(table_name, {})[col_name] = col_type
            return schema
        except (AdapterAuthError, AdapterPlanError, AdapterTimeout, AdapterUnavailable, AdapterLimitExceeded):
            raise
        except httpx.TimeoutException:
            raise AdapterTimeout("ClickHouse schema reflection timed out.") from None
        except httpx.HTTPError:
            raise AdapterUnavailable("ClickHouse schema reflection failed.") from None

    async def discover_foreign_keys(self) -> list[ForeignKeyEdge]:
        self._require_session()
        return []

    async def validate_plan(self, plan: CompiledPlan) -> None:
        lease, _, _ = self._require_session()
        verify_plan_binding(plan, lease, expected_sql_dialect="clickhouse")
        _validate_readonly_ast(plan.sql)

    async def execute_readonly(
        self,
        plan: CompiledPlan,
        limits: ExecutionLimits,
        cancel: CancellationToken | None = None,
    ) -> QueryResult:
        lease, target, client = self._require_session()
        limits.validate()
        verify_plan_binding(plan, lease, expected_sql_dialect="clickhouse")
        _validate_readonly_ast(plan.sql)
        if cancel is not None and cancel.is_cancelled():
            raise AdapterCancelled("Query cancelled before execution.")

        query_id = f"morphy-{uuid4()}"
        self._active_query_id = query_id
        loop = asyncio.get_running_loop()
        cancel_event = asyncio.Event()
        kill_tasks: list[asyncio.Task[None]] = []
        unsubscribe = None
        current_task = asyncio.current_task()

        async def _kill_on_server(qid: str) -> None:
            kill_client = self._new_client(target, timeout_s=3.0)
            try:
                await kill_client.post(
                    target.base_url,
                    params={"database": target.database, "param_qid": qid},
                    headers=target.headers(),
                    content="KILL QUERY WHERE query_id = {qid:String} ASYNC",
                )
            except Exception:
                pass
            finally:
                await kill_client.aclose()

        def _trigger_cancel() -> None:
            def _apply() -> None:
                cancel_event.set()
                kill_tasks.append(loop.create_task(_kill_on_server(query_id)))
                if current_task is not None and not current_task.done():
                    current_task.cancel()

            try:
                loop.call_soon_threadsafe(_apply)
            except RuntimeError:
                pass

        if cancel is not None:
            unsubscribe = cancel.on_cancel(_trigger_cancel)

        started = time.perf_counter()
        raw_cap = min(max(limits.max_bytes * 4 + 65536, 131072), HARD_MAX_BYTES * 4 + 65536)
        params = {
            "database": target.database,
            "max_execution_time": str(math.ceil(limits.statement_timeout_s)),
            "max_result_rows": str(limits.max_rows + 1),
            "result_overflow_mode": "break",
            "allow_introspection_functions": "0",
        }
        sql_body = f"{plan.sql.rstrip().rstrip(';')}\nFORMAT JSONCompactEachRowWithNamesAndTypes"
        columns: list[str] = []
        column_types: list[str] = []
        rows: list[list[Any]] = []
        bytes_read = 0
        raw_bytes = 0
        truncated = False

        try:
            async with asyncio.timeout(limits.statement_timeout_s):
                async with client.stream(
                    "POST",
                    target.base_url,
                    params=params,
                    headers=target.headers(query_id=query_id),
                    content=sql_body,
                    timeout=httpx.Timeout(
                        limits.statement_timeout_s,
                        connect=min(5.0, limits.statement_timeout_s),
                    ),
                ) as response:
                    if response.status_code != 200:
                        raise _map_http_status(response.status_code)
                    async for line in response.aiter_lines():
                        if cancel_event.is_set() or (cancel is not None and cancel.is_cancelled()):
                            raise AdapterCancelled("ClickHouse query cancelled.")
                        raw_bytes += len(line.encode("utf-8")) + 1
                        if raw_bytes > raw_cap:
                            raise AdapterLimitExceeded("ClickHouse response exceeded byte ceiling.")
                        if not line.strip():
                            continue
                        parsed = _parse_json_line(line)
                        if not columns:
                            columns = [str(c) for c in parsed]
                            continue
                        if not column_types:
                            column_types = [str(t) for t in parsed]
                            continue
                        if len(rows) >= limits.max_rows:
                            truncated = True
                            break
                        row_size = utf8_row_bytes(parsed)
                        if bytes_read + row_size > limits.max_bytes:
                            raise AdapterLimitExceeded(
                                "ClickHouse result exceeded configured max_bytes limit."
                            )
                        bytes_read += row_size
                        rows.append(parsed)
        except asyncio.CancelledError:
            if cancel_event.is_set() or (cancel is not None and cancel.is_cancelled()):
                raise AdapterCancelled("ClickHouse query cancelled.") from None
            raise
        except (TimeoutError, httpx.TimeoutException):
            asyncio.create_task(_kill_on_server(query_id))
            raise AdapterTimeout("ClickHouse query exceeded statement_timeout_s.") from None
        except (
            AdapterAuthError,
            AdapterCancelled,
            AdapterLimitExceeded,
            AdapterPlanError,
            AdapterTimeout,
            AdapterUnavailable,
        ):
            raise
        except httpx.HTTPError:
            raise AdapterUnavailable("ClickHouse query execution failed.") from None
        finally:
            self._active_query_id = None
            if unsubscribe is not None:
                unsubscribe()
            for task in kill_tasks:
                if not task.done():
                    try:
                        await asyncio.wait_for(asyncio.shield(task), timeout=1.0)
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

    async def cancel_query(self, query_id: str | None = None) -> None:
        qid = query_id or self._active_query_id
        if not qid or self._target is None:
            return
        kill_client = self._new_client(self._target, timeout_s=3.0)
        try:
            await kill_client.post(
                self._target.base_url,
                params={"database": self._target.database, "param_qid": qid},
                headers=self._target.headers(),
                content="KILL QUERY WHERE query_id = {qid:String} ASYNC",
            )
        except Exception:
            pass
        finally:
            await kill_client.aclose()

    async def close(self) -> None:
        client = self._client
        self._client = None
        self._lease = None
        self._target = None
        self._active_query_id = None
        if client is not None:
            try:
                await client.aclose()
            except Exception:
                pass
