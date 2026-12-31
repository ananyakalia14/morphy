"""Server-owned policy-filtered PostgreSQL + SQLite bridge for P5-05 federation tests.

No API routes, job queue, migrations, or production registry integration.
Enforces:
- Numeric loopback only for PostgreSQL fixture URIs (127.0.0.1 / ::1).
- Explicit per-source federation opt-in (`federation_enabled=True`), allowed tables,
  and allowed join columns.
- Pre-connection denial of hidden/masked join keys, hidden output columns, VIEW_ONLY
  policies, disabled grants, and unsupported dialects (never connects if denied).
- Existing `compile_query()` enforces positive projections and ALL mandatory row_rules
  AND pushdown per source.
- Sentinel overflow detection (`max_rows = input_rows_per_source + 1 <= 1000`) proves
  complete bounded reads without silent LIMIT truncation.
- Guaranteed cleanup of both source adapters on completion, error, timeout, or cancel.
"""

from __future__ import annotations

import asyncio
import sys
import time
from dataclasses import dataclass, replace
from typing import Any, Callable, Mapping
from urllib.parse import urlsplit

from ..adapters.base import (
    CredentialLease,
    ExecutionLimits,
    QueryResult,
    create_compiled_plan,
)
from ..adapters.postgres import PostgresAdapter
from ..adapters.sqlite_csv import SqliteCsvAdapter
from ..security import compile_query
from .codec import (
    HARD_MEMORY_BYTES,
    FederationCancelled,
    FederationError,
    FederationInputError,
    FederationLimitExceeded,
    FederationTimeout,
    verify_declared_key_type,
    encoded_header_bytes,
    encoded_json_bytes,
    estimate_row_memory_bytes,
    validate_scalar_cell,
)
from .executor import FederationResult, SourceStream, execute_federation
from .plan import FederationPlan, InvalidFederationPlan

_ALLOWED_BRIDGE_DIALECTS = frozenset({"postgres", "sqlite"})
_NUMERIC_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1"})


@dataclass(frozen=True)
class AuthorizedSourceBinding:
    """Server-owned source binding + explicit federation grant for one side."""

    lease: CredentialLease
    policy: Mapping[str, Any]
    federation_enabled: bool
    allowed_tables: frozenset[str]
    allowed_join_columns: frozenset[str]


def _check_cancel(cancel: Any | None) -> None:
    if cancel is not None and cancel.is_cancelled():
        raise FederationCancelled("Federation execution cancelled.")


def _remaining_timeout(deadline: float) -> float:
    rem = deadline - time.monotonic()
    if rem <= 0:
        raise FederationTimeout("Federation execution exceeded timeout_seconds.")
    return rem


def _validate_pre_connection(
    binding: AuthorizedSourceBinding,
    *,
    expected_db_id: str,
    expected_table: str,
    join_column: str,
    projected_columns: tuple[str, ...],
) -> None:
    """Fail closed BEFORE opening any database connection."""
    if not isinstance(binding, AuthorizedSourceBinding):
        raise FederationInputError("Source binding must be an AuthorizedSourceBinding.")
    if str(binding.lease.database_id) != expected_db_id:
        raise FederationInputError("Source binding database_id does not match plan.")
    if binding.lease.dialect not in _ALLOWED_BRIDGE_DIALECTS:
        raise FederationInputError("Unsupported dialect for v1 federation bridge.")
    if not binding.federation_enabled:
        raise FederationInputError("Federation is not enabled for this source.")
    if binding.policy.get("mode") not in {"QUERY_ONLY", "SCHEMA_EDIT"}:
        raise FederationInputError("Source role policy cannot execute federation queries.")
    if expected_table not in binding.allowed_tables:
        raise FederationInputError("Table is not enabled for federation on this source.")
    if join_column not in binding.allowed_join_columns:
        raise FederationInputError("Join column is not enabled for federation on this source.")

    table_cols = binding.policy.get("table_columns", {})
    granted_cols = set(table_cols.get(expected_table, ()))
    required_cols = set(projected_columns) | {join_column}
    if not granted_cols or not required_cols.issubset(granted_cols):
        raise FederationInputError("Required join or output column is hidden by source policy.")

    if binding.lease.dialect == "postgres":
        parts = urlsplit(binding.lease.secret_uri_or_payload)
        host = (parts.hostname or "").lower()
        if host not in _NUMERIC_LOOPBACK_HOSTS:
            raise FederationInputError(
                "Federation v1 fixture bridge allows numeric loopback PostgreSQL hosts only."
            )


def _quote_ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _default_adapter_factory(binding: AuthorizedSourceBinding) -> Any:
    if binding.lease.dialect == "sqlite":
        return SqliteCsvAdapter()
    parts = urlsplit(binding.lease.secret_uri_or_payload)
    host = (parts.hostname or "").lower()
    port = parts.port or 5432
    allow_entry = f"[{host}]:{port}" if ":" in host else f"{host}:{port}"
    return PostgresAdapter(frozenset({allow_entry}))


async def _read_policy_filtered_stream(
    binding: AuthorizedSourceBinding,
    *,
    expected_db_id: str,
    expected_table: str,
    join_column: str,
    expected_key_type: str,
    projected_columns: tuple[str, ...],
    input_rows_limit: int,
    input_bytes_limit: int,
    memory_budget_bytes: int,
    deadline: float,
    cancel: Any | None,
    adapter: Any,
    expected_source=None,
) -> tuple[SourceStream, int, int]:
    _check_cancel(cancel)
    await adapter.connect(binding.lease)
    schema = await adapter.reflect_schema()
    if expected_table not in schema:
        raise FederationInputError("Requested table missing from reflected source schema.")

    ordered_cols = tuple(dict.fromkeys([join_column, *projected_columns]))
    table_schema = schema[expected_table]
    for col in ordered_cols:
        if col not in table_schema:
            raise FederationInputError("Required join or output column missing from source schema.")
    verify_declared_key_type(table_schema[join_column], expected_key_type)

    projection_sql = ", ".join(_quote_ident(col) for col in ordered_cols)
    select_sql = f"SELECT {projection_sql} FROM {_quote_ident(expected_table)}"
    try:
        compiled_sql = compile_query(
            select_sql,
            schema,
            dict(binding.policy),
            dialect=binding.lease.dialect,
            source_schema=binding.lease.source_schema,
        )
    except (PermissionError, ValueError):
        raise FederationInputError("Source policy denied or invalidated federation query.") from None

    if expected_source is not None:
        # Local import avoids bringing control-plane API dependencies into
        # fixture-only bridge imports.
        from .. import job_auth
        policy_version = job_auth.policy_digest(binding.policy)
        schema_version = job_auth.digest(schema)
        if (expected_source.database_id != expected_db_id or
            expected_source.dialect != binding.lease.dialect or
            expected_source.schema != binding.lease.source_schema or
            expected_source.policy_digest != policy_version or
            expected_source.schema_digest != schema_version):
            raise FederationInputError("Approved source snapshot changed.")
        compiled_plan = create_compiled_plan(
            binding.lease, compiled_sql, sql_dialect=binding.lease.dialect,
            policy_version=policy_version, schema_version=schema_version,
        )
        if compiled_plan.plan_hash != expected_source.compiled_plan_hash:
            raise FederationInputError("Approved compiled plan changed.")
    else:
        compiled_plan = create_compiled_plan(
            binding.lease, compiled_sql, sql_dialect=binding.lease.dialect,
        )
    await adapter.validate_plan(compiled_plan)

    rem = _remaining_timeout(deadline)
    # Sentinel overflow detection: request input_rows_limit + 1 (always <= HARD_MAX_ROWS=1000).
    limits = ExecutionLimits(
        max_rows=input_rows_limit + 1,
        max_bytes=input_bytes_limit,
        statement_timeout_s=min(rem, 30.0),
        lock_timeout_s=min(2.0, rem),
        batch_size=min(25, input_rows_limit + 1),
    )
    result: QueryResult = await adapter.execute_readonly(compiled_plan, limits, cancel=cancel)

    # Reject malformed adapter metadata before relabeling any cell. Never
    # substitute reflected types or silently accept a partial or reordered result.
    if (type(result.truncated) is not bool or result.truncated
            or type(result.row_count) is not int or result.row_count != len(result.rows)
            or len(result.rows) > input_rows_limit):
        raise FederationLimitExceeded("Source result is incomplete or exceeds row budget.")
    if (tuple(result.columns) != ordered_cols or len(result.column_types) != len(ordered_cols)
            or any(type(t) is not str for t in result.column_types)):
        raise FederationInputError("Source result projection metadata mismatch.")
    col_types = tuple(result.column_types)
    verify_declared_key_type(col_types[0], expected_key_type)
    if type(result.bytes_read) is not int or not 0 <= result.bytes_read <= input_bytes_limit:
        raise FederationLimitExceeded("Source result byte accounting invalid.")

    # Cap the materialized buffer before the next source read. The adapter
    # already enforces raw caps as it reads; account canonical JSON and decoded
    # row/container overhead here, reserving that memory for the join phase.
    charged_bytes = encoded_header_bytes(ordered_cols, col_types)
    charged_memory = sys.getsizeof(result.rows) + sys.getsizeof(ordered_cols) + sys.getsizeof(col_types)
    rows = []
    for row in result.rows:
        _check_cancel(cancel)
        _remaining_timeout(deadline)
        if not isinstance(row, (list, tuple)) or len(row) != len(ordered_cols):
            raise FederationInputError("Source result row shape mismatch.")
        for cell in row:
            validate_scalar_cell(cell)
        charged_bytes += encoded_json_bytes(list(row)) + 1
        charged_memory += estimate_row_memory_bytes(row) + sys.getsizeof(row)
        if charged_bytes > input_bytes_limit or charged_memory > memory_budget_bytes:
            raise FederationLimitExceeded("Source result exceeded remaining byte or memory budget.")
        rows.append(tuple(row))
    charged_memory += sys.getsizeof(rows) + sys.getsizeof(tuple(rows))
    if charged_bytes > input_bytes_limit or charged_memory > memory_budget_bytes:
        raise FederationLimitExceeded("Source result exceeded remaining byte or memory budget.")
    return SourceStream(
        database_id=expected_db_id,
        table=expected_table,
        columns=ordered_cols,
        column_types=col_types,
        rows=tuple(rows),
        complete=True,
        truncated=False,
    ), max(charged_bytes, result.bytes_read), charged_memory


async def execute_federation_with_adapters(
    plan: FederationPlan,
    left_binding: AuthorizedSourceBinding,
    right_binding: AuthorizedSourceBinding,
    *,
    cancel: Any | None = None,
    memory_budget_bytes: int = HARD_MEMORY_BYTES,
    adapter_factory: Callable[[AuthorizedSourceBinding], Any] = _default_adapter_factory,
    expected_snapshot=None,
    attempt_deadline: float | None = None,
) -> FederationResult:
    """Authorize both sources pre-connection, read policy-filtered streams, and join."""
    if type(memory_budget_bytes) is not int or not 1 <= memory_budget_bytes <= HARD_MEMORY_BYTES:
        raise FederationLimitExceeded("Invalid memory budget.")
    if not isinstance(plan, FederationPlan):
        raise FederationInputError("Bridge requires a strictly parsed FederationPlan.")
    try:
        plan.structural_digest()
    except InvalidFederationPlan:
        raise FederationInputError("Invalid federation plan object.") from None

    left_proj_cols = tuple(dict.fromkeys(o.column for o in plan.output if o.side == "left"))
    right_proj_cols = tuple(dict.fromkeys(o.column for o in plan.output if o.side == "right"))

    # Pre-connection gate on BOTH sources before opening ANY adapter connection!
    _validate_pre_connection(
        left_binding,
        expected_db_id=plan.left.database_id,
        expected_table=plan.left.table,
        join_column=plan.join.left_column,
        projected_columns=left_proj_cols,
    )
    _validate_pre_connection(
        right_binding,
        expected_db_id=plan.right.database_id,
        expected_table=plan.right.table,
        join_column=plan.join.right_column,
        projected_columns=right_proj_cols,
    )

    started = time.perf_counter()
    deadline = time.monotonic() + plan.limits.timeout_seconds
    if attempt_deadline is not None:
        deadline = min(deadline, attempt_deadline)
    if expected_snapshot is not None:
        from .envelope import FederationSnapshot, parse_snapshot
        if type(expected_snapshot) is not FederationSnapshot:
            raise FederationInputError("Invalid approved snapshot.")
        expected_snapshot = parse_snapshot(expected_snapshot.to_wire())
        if expected_snapshot.plan.structural_digest() != plan.structural_digest():
            raise FederationInputError("Approved logical plan changed.")
    left_adapter = None
    right_adapter = None
    try:
        left_adapter = adapter_factory(left_binding)
        right_adapter = adapter_factory(right_binding)

        async with asyncio.timeout(_remaining_timeout(deadline)):
            left_stream, left_bytes, left_mem = await _read_policy_filtered_stream(
                left_binding,
                expected_db_id=plan.left.database_id,
                expected_table=plan.left.table,
                join_column=plan.join.left_column,
                expected_key_type=plan.join.key_type,
                projected_columns=left_proj_cols,
                input_rows_limit=plan.limits.input_rows_per_source,
                input_bytes_limit=plan.limits.input_bytes_total,
                memory_budget_bytes=memory_budget_bytes,
                deadline=deadline,
                cancel=cancel,
                adapter=left_adapter,
                expected_source=expected_snapshot.sources[0] if expected_snapshot else None,
            )
            remaining_bytes = plan.limits.input_bytes_total - left_bytes
            remaining_memory = memory_budget_bytes - left_mem
            if remaining_bytes <= 0 or remaining_memory <= 0:
                raise FederationLimitExceeded("Combined input budget exhausted before second source.")
            right_stream, right_bytes, right_mem = await _read_policy_filtered_stream(
                right_binding,
                expected_db_id=plan.right.database_id,
                expected_table=plan.right.table,
                join_column=plan.join.right_column,
                expected_key_type=plan.join.key_type,
                projected_columns=right_proj_cols,
                input_rows_limit=plan.limits.input_rows_per_source,
                input_bytes_limit=remaining_bytes,
                memory_budget_bytes=remaining_memory,
                deadline=deadline,
                cancel=cancel,
                adapter=right_adapter,
                expected_source=expected_snapshot.sources[1] if expected_snapshot else None,
            )
            join_memory = remaining_memory - right_mem
            if join_memory <= 0:
                raise FederationLimitExceeded("Combined input buffers exhausted attempt memory.")
            joined = await execute_federation(
                plan,
                left_stream,
                right_stream,
                cancel=cancel,
                memory_budget_bytes=join_memory,
                attempt_deadline=deadline,
            )
            return replace(joined, input_bytes_total=max(joined.input_bytes_total, left_bytes + right_bytes),
                           peak_memory_bytes=left_mem + right_mem + joined.peak_memory_bytes,
                           elapsed_ms=round((time.perf_counter() - started) * 1000, 2))
    except TimeoutError:
        raise FederationTimeout("Federation execution exceeded timeout_seconds.") from None
    except FederationError:
        raise
    except Exception as error:
        if getattr(error, "code", None) == "QUERY_CANCELLED":
            raise FederationCancelled("Federation source read cancelled.") from None
        if getattr(error, "code", None) == "QUERY_TIMEOUT":
            raise FederationTimeout("Federation source read timed out.") from None
        if getattr(error, "code", None) == "LIMIT_EXCEEDED":
            raise FederationLimitExceeded("Federation source read exceeded byte limit.") from None
        raise FederationInputError(
            f"Federation source execution failed ({type(error).__name__})."
        ) from None
    finally:
        for adapter in (left_adapter, right_adapter):
            if adapter is not None:
                try:
                    await adapter.close()
                except Exception:
                    pass
