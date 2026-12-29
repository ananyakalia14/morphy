"""PostgreSQL read-only adapter wrapper preserving engine/postgres.py invariants."""

from __future__ import annotations

import asyncio
import time
from typing import Any
from urllib.parse import parse_qs, urlsplit

from ..security import FUNCTIONS, check_uri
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
    normalize_allowed_hosts,
    utf8_row_bytes,
    verify_plan_binding,
)

_LOOPBACK_HOSTS = {"127.0.0.1", "::1"}
_FK_SQL = """
    SELECT a.relname, ac.attname, b.relname, bc.attname
    FROM pg_constraint k JOIN pg_class a ON a.oid=k.conrelid
    JOIN pg_class b ON b.oid=k.confrelid
    CROSS JOIN LATERAL unnest(k.conkey,k.confkey) pair(src,dst)
    JOIN pg_attribute ac ON ac.attrelid=k.conrelid AND ac.attnum=pair.src
    JOIN pg_attribute bc ON bc.attrelid=k.conrelid AND bc.attnum=pair.dst
    WHERE k.contype='f' AND a.relnamespace='public'::regnamespace
    AND b.relnamespace='public'::regnamespace
"""


def _validate_postgres_uri(uri: str, allowed_hosts: frozenset[str]) -> None:
    normalized = normalize_allowed_hosts(allowed_hosts)
    try:
        check_uri(uri, normalized)
    except ValueError as error:
        raise AdapterConfigError(str(error)) from None

    # Enforce TLS parity with MySQL/MariaDB: remote hosts cannot disable TLS.
    parts = urlsplit(uri)
    params = parse_qs(parts.query, keep_blank_values=True)
    sslmode = params.get("sslmode", ["verify-full"])[0]
    is_loopback = (parts.hostname or "").lower() in _LOOPBACK_HOSTS
    if sslmode == "disable" and not is_loopback:
        raise AdapterConfigError(
            "Use sslmode=verify-full or require for remote PostgreSQL hosts. "
            "Disabling TLS is limited to loopback."
        )


class PostgresAdapter:
    """Adapter wrapping asyncpg read-only transactions with UTF-8 byte caps."""

    def __init__(self, allowed_hosts: frozenset[str]) -> None:
        self._allowed_hosts = normalize_allowed_hosts(allowed_hosts)
        self._lease: CredentialLease | None = None
        self._conn: Any = None
        self._tx: Any = None

    def get_capabilities(self) -> AdapterCapabilities:
        try:
            import asyncpg  # noqa: F401

            unavailable = None
        except ImportError:
            unavailable = "asyncpg_not_installed"
        return AdapterCapabilities(
            dialect="postgres",
            sql_dialect="postgres",
            supports_remote_uri=True,
            supports_file_import=False,
            supports_foreign_keys=True,
            supports_explain_plan=True,
            supports_cancellation=True,
            supports_pooling=False,
            supports_tls_verify_full=True,
            supports_binary_equality=False,
            approved_functions=frozenset(FUNCTIONS),
            unavailable_reason=unavailable,
        )

    async def connect(self, lease: CredentialLease) -> None:
        if lease.dialect != "postgres":
            raise AdapterConfigError("PostgresAdapter only accepts postgres leases.")
        _validate_postgres_uri(lease.secret_uri_or_payload, self._allowed_hosts)
        try:
            import asyncpg
        except ImportError:
            raise AdapterNotConfigured("Install asyncpg to enable PostgreSQL connections.") from None

        conn = None
        tx = None
        try:
            conn = await asyncpg.connect(
                lease.secret_uri_or_payload, timeout=8, command_timeout=10
            )
            tx = conn.transaction(readonly=True)
            await tx.start()
            await conn.execute("SET LOCAL statement_timeout = '10s'")
            await conn.execute("SET LOCAL lock_timeout = '2s'")
            await conn.execute("SET LOCAL search_path = pg_catalog")
        except (asyncpg.PostgresError, OSError, TimeoutError):
            if tx is not None:
                try:
                    await tx.rollback()
                except Exception:
                    pass
            if conn is not None:
                try:
                    conn.terminate()
                except Exception:
                    pass
            raise AdapterUnavailable(
                "Could not open a read-only PostgreSQL session. Check host allowlist and credentials."
            ) from None
        self._lease = lease
        self._conn = conn
        self._tx = tx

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

    def _require_session(self) -> tuple[CredentialLease, Any]:
        if self._lease is None or self._conn is None:
            raise AdapterConfigError("Connect the PostgreSQL adapter first.")
        return self._lease, self._conn

    async def reflect_schema(self) -> dict[str, dict[str, str]]:
        from ..postgres import reflect

        _, conn = self._require_session()
        try:
            return await reflect(conn)
        except Exception:
            raise AdapterUnavailable("PostgreSQL schema reflection failed.") from None

    async def discover_foreign_keys(self) -> list[ForeignKeyEdge]:
        _, conn = self._require_session()
        try:
            rows = await conn.fetch(_FK_SQL)
            return [ForeignKeyEdge(r[0], r[1], r[2], r[3]) for r in rows]
        except Exception:
            raise AdapterUnavailable("PostgreSQL foreign-key discovery failed.") from None

    async def validate_plan(self, plan: CompiledPlan) -> None:
        import asyncpg

        lease, conn = self._require_session()
        verify_plan_binding(plan, lease, expected_sql_dialect="postgres")
        try:
            await conn.prepare(plan.sql)
        except asyncpg.PostgresError as error:
            raise AdapterPlanError(f"PostgreSQL validation: {error.sqlstate}") from None

    async def execute_readonly(
        self,
        plan: CompiledPlan,
        limits: ExecutionLimits,
        cancel: CancellationToken | None = None,
    ) -> QueryResult:
        import asyncpg

        limits.validate()
        lease, conn = self._require_session()
        verify_plan_binding(plan, lease, expected_sql_dialect="postgres")
        if cancel and cancel.is_cancelled():
            raise AdapterCancelled("Query cancelled before execution.")

        started = time.perf_counter()
        timeout_ms = max(1, int(limits.statement_timeout_s * 1000))
        lock_ms = max(1, int(limits.lock_timeout_s * 1000))
        unsubscribe = None
        if cancel is not None:
            def _on_cancel() -> None:
                try:
                    conn.terminate()
                except Exception:
                    pass

            unsubscribe = cancel.on_cancel(_on_cancel)

        try:
            await conn.execute(f"SET LOCAL statement_timeout = {timeout_ms}")
            await conn.execute(f"SET LOCAL lock_timeout = {lock_ms}")
            async with asyncio.timeout(limits.statement_timeout_s + 1.0):
                statement = await conn.prepare(plan.sql)
                attributes = list(statement.get_attributes())
                columns = [a.name for a in attributes]
                col_types = [getattr(a.type, "name", "unknown") for a in attributes]
                rows: list[list[Any]] = []
                size = 0
                truncated = False
                async for record in statement.cursor(prefetch=limits.batch_size):
                    if cancel and cancel.is_cancelled():
                        raise AdapterCancelled("Query cancelled.")
                    if len(rows) >= limits.max_rows:
                        truncated = True
                        break
                    values = list(record.values())
                    size += utf8_row_bytes(values)
                    if size > limits.max_bytes:
                        raise AdapterLimitExceeded(
                            f"The result exceeds {limits.max_bytes} bytes. Select fewer columns or rows."
                        )
                    rows.append(values)
                return QueryResult(
                    columns=columns,
                    column_types=col_types,
                    rows=rows,
                    row_count=len(rows),
                    truncated=truncated,
                    elapsed_ms=round((time.perf_counter() - started) * 1000, 2),
                    bytes_read=size,
                    sql=plan.sql,
                )
        except TimeoutError:
            await self.close()
            raise AdapterTimeout("PostgreSQL query exceeded statement timeout.") from None
        except AdapterCancelled:
            await self.close()
            raise
        except AdapterLimitExceeded:
            await self.close()
            raise
        except asyncpg.QueryCanceledError:
            await self.close()
            raise AdapterCancelled("PostgreSQL query was cancelled.") from None
        except (asyncpg.PostgresError, OSError):
            await self.close()
            if cancel and cancel.is_cancelled():
                raise AdapterCancelled("PostgreSQL query was cancelled.") from None
            raise AdapterUnavailable("PostgreSQL query execution failed.") from None
        finally:
            if unsubscribe is not None:
                unsubscribe()

    async def cancel_query(self, query_id: str | None = None) -> None:
        conn = self._conn
        self._conn = None
        self._tx = None
        if conn is not None:
            try:
                conn.terminate()
            except Exception:
                pass

    async def close(self) -> None:
        conn = self._conn
        tx = self._tx
        self._conn = None
        self._tx = None
        self._lease = None
        if tx is not None:
            try:
                await tx.rollback()
            except Exception:
                pass
        if conn is not None:
            try:
                await conn.close(timeout=3)
            except Exception:
                try:
                    conn.terminate()
                except Exception:
                    pass
