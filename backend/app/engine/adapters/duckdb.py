"""Read-only DuckDB snapshot adapter implementing the unified DatabaseAdapter contract.

Ports the security invariants of PR #22 (source-scoped path isolation, no symlinks
or traversal, disabled external access/extensions/secrets, persistent macro check,
bounded memory/threads) onto the hardened Phase 3 adapter protocol.
"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
import re
from threading import Timer
import time
from typing import Any
from uuid import UUID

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
    verify_plan_binding,
)

_URI = re.compile(r"duckdb:///([a-zA-Z0-9][a-zA-Z0-9_-]{0,63}\.duckdb)")
_SCALAR_TYPE = re.compile(
    r"(?:BOOLEAN|U?TINYINT|U?SMALLINT|U?INTEGER|U?BIGINT|FLOAT|DOUBLE|"
    r"DECIMAL\([0-9]+,[0-9]+\)|VARCHAR|DATE|TIMESTAMP|TIMESTAMP WITH TIME ZONE|UUID)"
)


def resolve_snapshot_path(uri: str, database_id: UUID, *, root_dir: str | None = None) -> Path:
    """Resolve `duckdb:///filename.duckdb` strictly inside `<root>/<database_id>/`."""
    match = _URI.fullmatch(uri)
    if not match:
        raise AdapterConfigError("Use duckdb:///filename.duckdb with a simple filename.")
    configured_root = root_dir if root_dir is not None else os.getenv("MORPHY_DUCKDB_ROOT")
    if not configured_root:
        raise AdapterNotConfigured("Configure MORPHY_DUCKDB_ROOT on the engine.")
    root = Path(configured_root)
    if not root.is_absolute() or not root.is_dir():
        raise AdapterNotConfigured("MORPHY_DUCKDB_ROOT must be an existing absolute directory.")
    source_dir = root.resolve() / str(database_id)
    expected = source_dir / match[1]
    resolved = expected.resolve()
    if resolved != expected or resolved.parent != source_dir or not resolved.is_file():
        raise AdapterConfigError(
            "DuckDB snapshot is missing or outside the registered source directory."
        )
    return resolved


class DuckDbAdapter:
    """Read-only local DuckDB snapshot adapter with strict isolation and cancellation."""

    def __init__(self, *, root_dir: str | None = None) -> None:
        self._root_dir = root_dir
        self._lease: CredentialLease | None = None
        self._path: Path | None = None
        self._conn: Any = None

    def get_capabilities(self) -> AdapterCapabilities:
        try:
            import duckdb  # noqa: F401

            unavailable = None
        except ImportError:
            unavailable = "duckdb_not_installed"
        return AdapterCapabilities(
            dialect="duckdb",
            sql_dialect="duckdb",
            supports_remote_uri=False,
            supports_file_import=False,
            supports_foreign_keys=True,
            supports_explain_plan=True,
            supports_cancellation=True,
            supports_pooling=False,
            supports_tls_verify_full=False,
            supports_binary_equality=False,
            approved_functions=frozenset(FUNCTIONS),
            unavailable_reason=unavailable,
        )

    def _open_connection(self, path: Path) -> Any:
        try:
            import duckdb
        except ImportError:
            raise AdapterNotConfigured("Install backend/requirements-duckdb.txt to enable DuckDB.") from None
        try:
            return duckdb.connect(
                str(path),
                read_only=True,
                config={
                    "enable_external_access": "false",
                    "allow_unsigned_extensions": "false",
                    "allow_community_extensions": "false",
                    "allow_persistent_secrets": "false",
                    "autoinstall_known_extensions": "false",
                    "autoload_known_extensions": "false",
                    "memory_limit": "128MB",
                    "max_temp_directory_size": "0B",
                    "threads": "2",
                    "lock_configuration": "true",
                },
            )
        except Exception:
            raise AdapterUnavailable("Could not open the read-only DuckDB snapshot.") from None

    async def connect(self, lease: CredentialLease) -> None:
        if lease.dialect != "duckdb":
            raise AdapterConfigError("DuckDbAdapter only accepts duckdb leases.")
        path = resolve_snapshot_path(
            lease.secret_uri_or_payload, lease.database_id, root_dir=self._root_dir
        )
        conn = await asyncio.to_thread(self._open_connection, path)
        await self.close()
        self._lease = lease
        self._path = path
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

    def _require_session(self) -> tuple[CredentialLease, Any]:
        if self._lease is None or self._conn is None:
            raise AdapterConfigError("Connect the DuckDB adapter first.")
        return self._lease, self._conn

    async def reflect_schema(self) -> dict[str, dict[str, str]]:
        _, conn = self._require_session()

        def _reflect() -> dict[str, dict[str, str]]:
            has_macros = conn.execute(
                """
                SELECT EXISTS(SELECT 1 FROM duckdb_functions()
                    WHERE database_name=current_database()
                      AND function_type IN ('macro','table_macro'))
                """
            ).fetchone()[0]
            if has_macros:
                raise AdapterConfigError("Use a DuckDB snapshot without persistent macros.")
            rows = conn.execute(
                """
                SELECT lower(c.table_name), lower(c.column_name), c.data_type
                FROM information_schema.columns c
                JOIN information_schema.tables t USING(table_catalog,table_schema,table_name)
                WHERE c.table_catalog=current_database() AND c.table_schema='main'
                  AND t.table_type='BASE TABLE'
                ORDER BY c.table_name, c.ordinal_position LIMIT 4097
                """
            ).fetchall()
            if len(rows) > 4096:
                raise AdapterConfigError(
                    "Use a DuckDB snapshot with at most 4,096 reflected columns."
                )
            schema: dict[str, dict[str, str]] = {}
            for table, column, datatype in rows:
                if _SCALAR_TYPE.fullmatch(datatype):
                    schema.setdefault(table, {})[column] = datatype
            return schema

        return await asyncio.to_thread(_reflect)

    async def discover_foreign_keys(self) -> list[ForeignKeyEdge]:
        _, conn = self._require_session()

        def _fks() -> list[ForeignKeyEdge]:
            links = conn.execute(
                """
                SELECT table_name, constraint_column_names, referenced_table, referenced_column_names
                FROM duckdb_constraints()
                WHERE database_name=current_database() AND schema_name='main'
                  AND constraint_type='FOREIGN KEY'
                LIMIT 4096
                """
            ).fetchall()
            return [
                ForeignKeyEdge(src.lower(), a.lower(), dst.lower(), b.lower())
                for src, cols, dst, refs in links
                for a, b in zip(cols, refs, strict=True)
            ]

        return await asyncio.to_thread(_fks)

    async def validate_plan(self, plan: CompiledPlan) -> None:
        from sqlglot import exp, parse
        from sqlglot.errors import SqlglotError

        lease, conn = self._require_session()
        verify_plan_binding(plan, lease, expected_sql_dialect="duckdb")
        try:
            statements = parse(plan.sql, read="duckdb")
        except SqlglotError:
            raise AdapterPlanError("DuckDB plan validation rejected the query.") from None
        if len(statements) != 1 or not isinstance(
            statements[0], (exp.Select, exp.SetOperation)
        ):
            raise AdapterPlanError("DuckDB adapter only validates a single read-only SELECT plan.")
        if any(statements[0].find_all(exp.DDL, exp.DML, exp.Command, exp.Into)):
            raise AdapterPlanError("DuckDB adapter rejects non-read statements.")

        def _explain() -> None:
            try:
                conn.execute("EXPLAIN " + plan.sql).fetchall()
            except Exception:
                raise AdapterPlanError("DuckDB plan validation rejected the query.") from None

        await asyncio.to_thread(_explain)

    async def execute_readonly(
        self,
        plan: CompiledPlan,
        limits: ExecutionLimits,
        cancel: CancellationToken | None = None,
    ) -> QueryResult:
        import duckdb

        limits.validate()
        lease, conn = self._require_session()
        verify_plan_binding(plan, lease, expected_sql_dialect="duckdb")
        if cancel and cancel.is_cancelled():
            raise AdapterCancelled("Query cancelled before execution.")

        started = time.perf_counter()

        def _run() -> QueryResult:
            reason: dict[str, str | None] = {"kind": None}
            unsubscribe = None

            def _timeout() -> None:
                reason["kind"] = "timeout"
                try:
                    conn.interrupt()
                except Exception:
                    pass

            timer = Timer(limits.statement_timeout_s, _timeout)
            timer.daemon = True
            timer.start()

            if cancel is not None:
                def _on_cancel() -> None:
                    reason["kind"] = "cancel"
                    try:
                        conn.interrupt()
                    except Exception:
                        pass

                unsubscribe = cancel.on_cancel(_on_cancel)

            cursor = None
            try:
                cursor = conn.execute(plan.sql)
                columns = [col[0] for col in (cursor.description or [])]
                col_types = ["unknown"] * len(columns)
                rows: list[list[Any]] = []
                size = 0
                truncated = False
                while batch := cursor.fetchmany(limits.batch_size):
                    if cancel and cancel.is_cancelled():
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
                    column_types=col_types,
                    rows=rows,
                    row_count=len(rows),
                    truncated=truncated,
                    elapsed_ms=round((time.perf_counter() - started) * 1000, 2),
                    bytes_read=size,
                    sql=plan.sql,
                )
            except duckdb.InterruptException:
                if reason["kind"] == "cancel" or (cancel and cancel.is_cancelled()):
                    raise AdapterCancelled("DuckDB query was cancelled.") from None
                raise AdapterTimeout("DuckDB query exceeded statement timeout.") from None
            except duckdb.Error:
                if reason["kind"] == "cancel" or (cancel and cancel.is_cancelled()):
                    raise AdapterCancelled("DuckDB query was cancelled.") from None
                if reason["kind"] == "timeout":
                    raise AdapterTimeout("DuckDB query exceeded statement timeout.") from None
                raise AdapterPlanError("DuckDB rejected the read-only query.") from None
            finally:
                timer.cancel()
                timer.join(timeout=1.0)
                if unsubscribe is not None:
                    unsubscribe()
                # Note: DuckDB's conn.execute() returns the connection itself;
                # do NOT call cursor.close() here or subsequent calls fail with
                # ConnectionException. Lifecycle teardown belongs to close().

        return await asyncio.to_thread(_run)

    async def cancel_query(self, query_id: str | None = None) -> None:
        conn = self._conn
        if conn is not None:
            try:
                conn.interrupt()
            except Exception:
                pass

    async def close(self) -> None:
        conn = self._conn
        self._conn = None
        self._lease = None
        self._path = None
        if conn is not None:
            try:
                conn.interrupt()
            except Exception:
                pass
            try:
                conn.close()
            except Exception:
                pass
