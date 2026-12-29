"""MySQL and MariaDB read-only adapter wrapper preserving engine/mysql.py invariants."""

from __future__ import annotations

import asyncio
import time
from typing import Any

from ..security import FUNCTIONS
from .base import (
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
    utf8_row_bytes,
)


def _normalize_allowed_hosts(allowed_hosts: frozenset[str]) -> frozenset[str]:
    """Accept both `::1:3306` and bracketed `[::1]:3306` entries."""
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


def _safe_uri_check(uri: str, allowed_hosts: frozenset[str], dialect: str) -> None:
    try:
        from ..mysql import check_uri
    except ImportError:
        raise AdapterNotConfigured("Install aiomysql to enable MySQL/MariaDB connections.") from None
    try:
        check_uri(uri, _normalize_allowed_hosts(allowed_hosts), dialect)
    except ValueError as error:
        raise AdapterConfigError(str(error)) from None


class MySqlFamilyAdapter:
    """Adapter for MySQL and MariaDB preserving TLS verification and binary policy checks."""

    def __init__(self, dialect: str, allowed_hosts: frozenset[str]) -> None:
        if dialect not in {"mysql", "mariadb"}:
            raise AdapterConfigError(f"Unsupported MySQL-family dialect: {dialect}")
        self._dialect = dialect
        self._allowed_hosts = _normalize_allowed_hosts(allowed_hosts)
        self._conn_cm: Any = None
        self._conn: Any = None

    def get_capabilities(self) -> AdapterCapabilities:
        try:
            import aiomysql  # noqa: F401

            unavailable = None
        except ImportError:
            unavailable = "aiomysql_not_installed"
        return AdapterCapabilities(
            dialect=self._dialect,
            sql_dialect="mysql",
            supports_remote_uri=True,
            supports_file_import=False,
            supports_foreign_keys=True,
            supports_explain_plan=True,
            supports_cancellation=True,
            supports_pooling=True,
            supports_tls_verify_full=True,
            supports_binary_equality=True,
            approved_functions=frozenset(FUNCTIONS),
            unavailable_reason=unavailable,
        )

    async def connect(self, lease: CredentialLease) -> None:
        if lease.dialect != self._dialect:
            raise AdapterConfigError(f"Expected {self._dialect} lease.")
        _safe_uri_check(lease.secret_uri_or_payload, self._allowed_hosts, self._dialect)
        try:
            from .. import mysql
        except ImportError:
            raise AdapterNotConfigured("Install aiomysql to enable MySQL/MariaDB connections.") from None
        cm = mysql.connection(lease.secret_uri_or_payload, self._dialect)
        try:
            conn = await cm.__aenter__()
        except mysql.ConfigurationError as error:
            raise AdapterConfigError(str(error)) from None
        except (OSError, TimeoutError):
            raise AdapterUnavailable(
                f"Could not open a verified read-only {self._dialect} session."
            ) from None
        self._conn_cm = cm
        self._conn = conn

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
        except (AdapterConfigError, AdapterNotConfigured, AdapterUnavailable) as error:
            return ConnectionTestResult(
                ok=False,
                latency_ms=round((time.perf_counter() - started) * 1000, 2),
                error_code=error.code,
                safe_hint=str(error),
            )
        finally:
            await self.close()

    def _require_conn(self) -> Any:
        if self._conn is None:
            raise AdapterConfigError(f"Connect the {self._dialect} adapter first.")
        return self._conn

    async def reflect_schema(self) -> dict[str, dict[str, str]]:
        from .. import mysql

        conn = self._require_conn()
        try:
            return await mysql.reflect(conn)
        except mysql.ConfigurationError as error:
            raise AdapterConfigError(str(error)) from None
        except Exception:
            raise AdapterUnavailable(f"{self._dialect} schema reflection failed.") from None

    async def discover_foreign_keys(self) -> list[ForeignKeyEdge]:
        from .. import mysql

        conn = self._require_conn()
        try:
            rows = await mysql.foreign_keys(conn)
            return [ForeignKeyEdge(r[0], r[1], r[2], r[3]) for r in rows]
        except Exception:
            raise AdapterUnavailable(f"{self._dialect} foreign-key discovery failed.") from None

    async def validate_plan(self, plan: CompiledPlan) -> None:
        from .. import mysql

        conn = self._require_conn()
        if plan.dialect != "mysql":
            raise AdapterPlanError("Compiled plan dialect does not match mysql adapter.")
        try:
            await mysql.validate_plan(conn, plan.sql)
        except ValueError as error:
            raise AdapterPlanError(str(error)) from None

    async def execute_readonly(
        self,
        plan: CompiledPlan,
        limits: ExecutionLimits,
        cancel: CancellationToken | None = None,
    ) -> QueryResult:
        from .. import mysql

        conn = self._require_conn()
        if plan.dialect != "mysql":
            raise AdapterPlanError("Compiled plan dialect does not match mysql adapter.")
        if cancel and cancel.is_cancelled():
            raise AdapterCancelled("Query cancelled before execution.")

        started = time.perf_counter()
        try:
            async with asyncio.timeout(limits.statement_timeout_s + 1.0):
                cursor = await conn.cursor(mysql.QuietStreamingCursor)
                await cursor.execute(plan.sql)
                columns = [col[0] for col in (cursor.description or [])]
                rows: list[list[Any]] = []
                size = 0
                truncated = False
                while batch := await cursor.fetchmany(limits.batch_size):
                    if cancel and cancel.is_cancelled():
                        await self.cancel_query()
                        raise AdapterCancelled("Query cancelled.")
                    for row in batch:
                        if len(rows) >= limits.max_rows:
                            truncated = True
                            break
                        size += utf8_row_bytes(row)
                        if size > limits.max_bytes:
                            raise AdapterLimitExceeded(
                                f"The result exceeds {limits.max_bytes} bytes. Select fewer columns or rows."
                            )
                        rows.append(list(row))
                    if truncated:
                        break
                return QueryResult(
                    columns=columns,
                    column_types=["unknown"] * len(columns),
                    rows=rows,
                    row_count=len(rows),
                    truncated=truncated,
                    elapsed_ms=round((time.perf_counter() - started) * 1000, 2),
                    bytes_read=size,
                    sql=plan.sql,
                )
        except TimeoutError:
            await self.cancel_query()
            raise AdapterTimeout(f"{self._dialect} query exceeded statement timeout.") from None
        except (OSError, Exception) as error:
            if isinstance(error, (AdapterCancelled, AdapterLimitExceeded, AdapterTimeout)):
                raise
            raise AdapterUnavailable(f"{self._dialect} query execution failed.") from None

    async def cancel_query(self, query_id: str | None = None) -> None:
        conn = self._conn
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
            self._conn = None

    async def close(self) -> None:
        cm = self._conn_cm
        self._conn_cm = None
        self._conn = None
        if cm is not None:
            try:
                await cm.__aexit__(None, None, None)
            except Exception:
                pass
