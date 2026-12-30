"""SQLite CSV / Parquet-normalized read-only adapter wrapper."""

from __future__ import annotations

import asyncio
import sqlite3
import time
from typing import Any

from ..imported import numeric_text, read_csv
from ..security import FUNCTIONS
from .base import (
    AdapterCancelled,
    AdapterCapabilities,
    AdapterConfigError,
    AdapterLimitExceeded,
    AdapterPlanError,
    AdapterTimeout,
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

SQLITE_APPROVED_FUNCTIONS = frozenset(FUNCTIONS | {"morphy_number"})
_AUTHORIZER_FUNCTIONS = frozenset(SQLITE_APPROVED_FUNCTIONS | {"like", "glob", "isnull", "notnull"})


class SqliteCsvAdapter:
    """In-memory SQLite adapter preserving MORPHY csv-v1 TEXT/NULL semantics."""

    def __init__(self) -> None:
        self._lease: CredentialLease | None = None
        self._schema: dict[str, dict[str, str]] | None = None
        self._rows: list[tuple[Any, ...]] | None = None
        self._closed = True
        self._active_conn: sqlite3.Connection | None = None

    def get_capabilities(self) -> AdapterCapabilities:
        return AdapterCapabilities(
            dialect="sqlite",
            sql_dialect="sqlite",
            supports_remote_uri=False,
            supports_file_import=True,
            supports_foreign_keys=False,
            supports_explain_plan=True,
            supports_cancellation=True,
            supports_pooling=False,
            supports_tls_verify_full=False,
            supports_binary_equality=False,
            approved_functions=SQLITE_APPROVED_FUNCTIONS,
        )

    async def connect(self, lease: CredentialLease) -> None:
        if lease.dialect != "sqlite":
            raise AdapterConfigError("SqliteCsvAdapter only accepts sqlite/csv-v1 leases.")
        try:
            schema, rows = await asyncio.to_thread(read_csv, lease.secret_uri_or_payload)
        except ValueError as error:
            raise AdapterConfigError(str(error)) from None
        self._lease = lease
        self._schema = schema
        self._rows = rows
        self._closed = False

    async def test_connection(self, lease: CredentialLease) -> ConnectionTestResult:
        started = time.perf_counter()
        try:
            await self.connect(lease)
            count = len(self._schema or {})
            return ConnectionTestResult(
                ok=True,
                latency_ms=round((time.perf_counter() - started) * 1000, 2),
                table_count=count,
            )
        except AdapterConfigError as error:
            return ConnectionTestResult(
                ok=False,
                latency_ms=round((time.perf_counter() - started) * 1000, 2),
                error_code=error.code,
                safe_hint=str(error),
            )
        finally:
            await self.close()

    def _require_loaded(
        self,
    ) -> tuple[CredentialLease, dict[str, dict[str, str]], list[tuple[Any, ...]]]:
        if self._closed or self._lease is None or self._schema is None or self._rows is None:
            raise AdapterConfigError("Connect the CSV adapter before accessing schema or data.")
        return self._lease, self._schema, self._rows

    async def reflect_schema(self) -> dict[str, dict[str, str]]:
        _, schema, _ = self._require_loaded()
        return {t: dict(cols) for t, cols in schema.items()}

    async def discover_foreign_keys(self) -> list[ForeignKeyEdge]:
        self._require_loaded()
        return []

    def _open_memory_db(
        self,
        schema: dict[str, dict[str, str]],
        rows: list[tuple[Any, ...]],
        *,
        populate_rows: bool,
    ) -> sqlite3.Connection:
        conn = sqlite3.connect(":memory:", check_same_thread=False)
        conn.create_function("morphy_number", 1, numeric_text, deterministic=True)
        columns = schema["records"]
        definitions = ", ".join(f'"{c}" TEXT' for c in columns)
        conn.execute(f"CREATE TABLE records({definitions})")
        if populate_rows and rows:
            placeholders = ", ".join("?" for _ in columns)
            conn.executemany(f"INSERT INTO records VALUES({placeholders})", rows)
        conn.execute("PRAGMA query_only = ON")
        conn.execute("PRAGMA trusted_schema = OFF")

        allowed_cols = set(columns)

        def authorize(action: int, arg1: Any, arg2: Any, db_name: Any, source: Any) -> int:
            if action == sqlite3.SQLITE_READ:
                if arg1 == "records" and (not arg2 or arg2 in allowed_cols):
                    return sqlite3.SQLITE_OK
                return sqlite3.SQLITE_DENY
            if action in (sqlite3.SQLITE_SELECT, sqlite3.SQLITE_RECURSIVE):
                return sqlite3.SQLITE_OK
            if action == sqlite3.SQLITE_FUNCTION:
                return (
                    sqlite3.SQLITE_OK
                    if (arg2 or "").lower() in _AUTHORIZER_FUNCTIONS
                    else sqlite3.SQLITE_DENY
                )
            return sqlite3.SQLITE_DENY

        conn.set_authorizer(authorize)
        return conn

    async def validate_plan(self, plan: CompiledPlan) -> None:
        lease, schema, rows = self._require_loaded()
        verify_plan_binding(plan, lease, expected_sql_dialect="sqlite")

        def _explain() -> None:
            conn = self._open_memory_db(schema, rows, populate_rows=False)
            try:
                conn.execute("EXPLAIN " + plan.sql)
            except sqlite3.Error:
                raise AdapterPlanError("SQLite plan validation rejected the query.") from None
            finally:
                conn.close()

        await asyncio.to_thread(_explain)

    async def execute_readonly(
        self,
        plan: CompiledPlan,
        limits: ExecutionLimits,
        cancel: CancellationToken | None = None,
    ) -> QueryResult:
        limits.validate()
        lease, schema, rows = self._require_loaded()
        verify_plan_binding(plan, lease, expected_sql_dialect="sqlite")
        if cancel and cancel.is_cancelled():
            raise AdapterCancelled("Query cancelled before execution.")

        started = time.perf_counter()

        def _run() -> QueryResult:
            conn = self._open_memory_db(schema, rows, populate_rows=True)
            self._active_conn = conn
            deadline = time.monotonic() + limits.statement_timeout_s
            reason: dict[str, str | None] = {"kind": None}
            unsubscribe = None

            def _progress() -> int:
                if cancel and cancel.is_cancelled():
                    reason["kind"] = "cancel"
                    return 1
                if time.monotonic() > deadline:
                    reason["kind"] = "timeout"
                    return 1
                return 0

            conn.set_progress_handler(_progress, 1000)
            if cancel is not None:
                def _on_cancel() -> None:
                    reason["kind"] = "cancel"
                    try:
                        conn.interrupt()
                    except sqlite3.ProgrammingError:
                        pass

                unsubscribe = cancel.on_cancel(_on_cancel)

            cursor = None
            try:
                cursor = conn.execute(plan.sql)
                columns = [c[0] for c in (cursor.description or [])]
                out_rows: list[list[Any]] = []
                size = 0
                truncated = False
                for row in cursor:
                    if cancel and cancel.is_cancelled():
                        raise AdapterCancelled("Query cancelled.")
                    if len(out_rows) >= limits.max_rows:
                        truncated = True
                        break
                    size += utf8_row_bytes(row)
                    if size > limits.max_bytes:
                        raise AdapterLimitExceeded(
                            f"The result exceeds {limits.max_bytes} bytes. Select fewer columns or rows."
                        )
                    out_rows.append(list(row))
                return QueryResult(
                    columns=columns,
                    column_types=["TEXT"] * len(columns),
                    rows=out_rows,
                    row_count=len(out_rows),
                    truncated=truncated,
                    elapsed_ms=round((time.perf_counter() - started) * 1000, 2),
                    bytes_read=size,
                    sql=plan.sql,
                )
            except sqlite3.OperationalError as error:
                if reason["kind"] == "cancel" or (cancel and cancel.is_cancelled()):
                    raise AdapterCancelled("Query cancelled.") from None
                if reason["kind"] == "timeout" or "interrupted" in str(error).lower():
                    raise AdapterTimeout("SQLite query exceeded statement timeout.") from None
                raise AdapterPlanError("SQLite rejected the read-only query.") from None
            except sqlite3.DatabaseError:
                raise AdapterPlanError("SQLite rejected the read-only query.") from None
            finally:
                if unsubscribe is not None:
                    unsubscribe()
                if cursor is not None:
                    try:
                        cursor.close()
                    except sqlite3.Error:
                        pass
                self._active_conn = None
                conn.close()

        return await asyncio.to_thread(_run)

    async def cancel_query(self, query_id: str | None = None) -> None:
        conn = self._active_conn
        if conn is not None:
            try:
                conn.interrupt()
            except sqlite3.ProgrammingError:
                pass

    async def close(self) -> None:
        await self.cancel_query()
        self._lease = None
        self._schema = None
        self._rows = None
        self._closed = True
