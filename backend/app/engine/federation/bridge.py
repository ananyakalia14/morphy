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
from dataclasses import dataclass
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
    import time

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
    deadline: float,
    cancel: Any | None,
    adapter: Any,
) -> SourceStream:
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

    compiled_plan = create_compiled_plan(
        binding.lease,
        compiled_sql,
        sql_dialect=binding.lease.dialect,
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

    # Check sentinel completeness: if adapter truncated OR returned row limit+1, fail closed.
    is_truncated = bool(result.truncated) or (len(result.rows) > input_rows_limit)
    col_types = tuple(result.column_types) if len(result.column_types) == len(ordered_cols) else tuple(
        table_schema[c] for c in ordered_cols
    )
    return SourceStream(
        database_id=expected_db_id,
        table=expected_table,
        columns=ordered_cols,
        column_types=col_types,
        rows=tuple(tuple(row) for row in result.rows),
        complete=not is_truncated,
        truncated=is_truncated,
    )


async def execute_federation_with_adapters(
    plan: FederationPlan,
    left_binding: AuthorizedSourceBinding,
    right_binding: AuthorizedSourceBinding,
    *,
    cancel: Any | None = None,
    memory_budget_bytes: int = HARD_MEMORY_BYTES,
    adapter_factory: Callable[[AuthorizedSourceBinding], Any] = _default_adapter_factory,
) -> FederationResult:
    """Authorize both sources pre-connection, read policy-filtered streams, and join."""
    import time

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

    deadline = time.monotonic() + plan.limits.timeout_seconds
    left_adapter = None
    right_adapter = None
    try:
        left_adapter = adapter_factory(left_binding)
        right_adapter = adapter_factory(right_binding)

        left_stream = await _read_policy_filtered_stream(
            left_binding,
            expected_db_id=plan.left.database_id,
            expected_table=plan.left.table,
            join_column=plan.join.left_column,
            expected_key_type=plan.join.key_type,
            projected_columns=left_proj_cols,
            input_rows_limit=plan.limits.input_rows_per_source,
            input_bytes_limit=plan.limits.input_bytes_total,
            deadline=deadline,
            cancel=cancel,
            adapter=left_adapter,
        )
        right_stream = await _read_policy_filtered_stream(
            right_binding,
            expected_db_id=plan.right.database_id,
            expected_table=plan.right.table,
            join_column=plan.join.right_column,
            expected_key_type=plan.join.key_type,
            projected_columns=right_proj_cols,
            input_rows_limit=plan.limits.input_rows_per_source,
            input_bytes_limit=plan.limits.input_bytes_total,
            deadline=deadline,
            cancel=cancel,
            adapter=right_adapter,
        )
        return await execute_federation(
            plan,
            left_stream,
            right_stream,
            cancel=cancel,
            memory_budget_bytes=memory_budget_bytes,
        )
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
