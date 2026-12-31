"""P5-05 offline bounded in-memory INNER equijoin executor.

Executes strictly typed FederationPlan objects over preauthorized input streams:
- Never accepts untyped dicts; revalidates plan structural integrity.
- Pure bounded typed hash join (no SQL/MQL, no spill, no temp files, no DuckDB,
  no network, no adapters, no DB, no global/shared caches).
- Exact signed int64 and exact UTF-8 byte text equijoins (no coercion/folding).
- NULL keys never match; duplicate keys preserve exact m x n multiplicity.
- Pre-allocation fanout check aborts before constructing oversized joined rows.
- Strict input row/byte, output row/byte, 32 MiB memory, shared monotonic deadline,
  and cancellation enforcement with complete buffer/stream cleanup and zero partial output.
"""

from __future__ import annotations

import asyncio
from collections import defaultdict
from dataclasses import dataclass, field
import time
import math
from typing import Any, AsyncIterator, Iterable, Iterator, Sequence

from .codec import (
    HARD_MEMORY_BYTES,
    FederationCancelled,
    FederationError,
    FederationInputError,
    FederationLimitExceeded,
    FederationTimeout,
    FederationTypeError,
    encoded_header_bytes,
    encoded_json_bytes,
    estimate_key_memory_bytes,
    estimate_row_memory_bytes,
    extract_join_key,
    validate_scalar_cell,
    verify_declared_key_type,
)
from .plan import FederationPlan, InvalidFederationPlan


@dataclass
class SourceStream:
    """Preauthorized single-source input stream carrying explicit completeness flags."""

    database_id: str
    table: str
    columns: tuple[str, ...]
    column_types: tuple[str, ...]
    rows: AsyncIterator[Sequence[Any]] | Iterator[Sequence[Any]] | Iterable[Sequence[Any]]
    complete: bool = True
    truncated: bool = False
    closed: bool = field(default=False, init=False)

    async def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        aclose = getattr(self.rows, "aclose", None)
        if callable(aclose):
            try:
                await aclose()
            except Exception:
                pass
            return
        close_fn = getattr(self.rows, "close", None)
        if callable(close_fn):
            try:
                close_fn()
            except Exception:
                pass


@dataclass(frozen=True, slots=True)
class FederationResult:
    """Immutable bounded result of a completed two-source INNER equijoin."""

    columns: tuple[str, ...]
    column_types: tuple[str, ...]
    rows: tuple[tuple[Any, ...], ...]
    row_count: int
    left_rows_read: int
    right_rows_read: int
    input_bytes_total: int
    output_bytes: int
    peak_memory_bytes: int
    elapsed_ms: float


def _check_cancel(cancel: Any | None) -> None:
    if cancel is not None and cancel.is_cancelled():
        raise FederationCancelled("Federation execution cancelled.")


def _check_deadline(deadline: float) -> None:
    if time.monotonic() >= deadline:
        raise FederationTimeout("Federation execution exceeded timeout_seconds.")


def _validate_stream_contract(
    stream: SourceStream,
    *,
    expected_db_id: str,
    expected_table: str,
    join_column: str,
    expected_key_type: str,
    projected_columns: tuple[str, ...],
) -> tuple[int, tuple[int, ...], dict[str, str]]:
    if not isinstance(stream, SourceStream):
        raise FederationInputError("Federation input must be a typed SourceStream.")
    if stream.database_id != expected_db_id:
        raise FederationInputError("Source stream database_id does not match plan.")
    if stream.table != expected_table:
        raise FederationInputError("Source stream table does not match plan.")
    if type(stream.columns) is not tuple or type(stream.column_types) is not tuple:
        raise FederationInputError("Source stream columns and column_types must be tuples.")
    if len(stream.columns) != len(stream.column_types) or not stream.columns:
        raise FederationInputError("Source stream columns/column_types shape mismatch.")
    if len(set(stream.columns)) != len(stream.columns):
        raise FederationInputError("Duplicate column name in source stream.")

    required = set(projected_columns) | {join_column}
    actual = set(stream.columns)
    if actual != required:
        raise FederationInputError("Source stream columns do not match positive projection.")

    index = {name: i for i, name in enumerate(stream.columns)}
    type_map = {name: stream.column_types[i] for i, name in enumerate(stream.columns)}
    verify_declared_key_type(type_map[join_column], expected_key_type)
    join_idx = index[join_column]
    proj_idxs = tuple(index[col] for col in projected_columns)
    return join_idx, proj_idxs, type_map


async def _iter_rows(rows_obj: Any) -> AsyncIterator[Sequence[Any]]:
    if hasattr(rows_obj, "__aiter__"):
        async for row in rows_obj:
            yield row
        return
    if hasattr(rows_obj, "__iter__"):
        for row in rows_obj:
            yield row
            await asyncio.sleep(0)
        return
    raise FederationInputError("Source stream rows must be iterable or async-iterable.")


def _validate_completeness(stream: SourceStream, side: str) -> None:
    if stream.truncated:
        raise FederationInputError(f"{side} source stream reported truncation.")
    if not stream.complete:
        raise FederationInputError(f"{side} source stream did not confirm completion.")


async def execute_federation(
    plan: FederationPlan,
    left: SourceStream,
    right: SourceStream,
    *,
    cancel: Any | None = None,
    memory_budget_bytes: int = HARD_MEMORY_BYTES,
    attempt_deadline: float | None = None,
) -> FederationResult:
    """Run a pure bounded INNER equijoin over two preauthorized synthetic streams."""
    if not isinstance(plan, FederationPlan):
        await _close_streams(left, right)
        raise FederationInputError("Executor requires a strictly parsed FederationPlan.")
    try:
        plan.structural_digest()
    except InvalidFederationPlan:
        await _close_streams(left, right)
        raise FederationInputError("Invalid federation plan object.") from None
    if type(memory_budget_bytes) is not int or not (1 <= memory_budget_bytes <= HARD_MEMORY_BYTES):
        await _close_streams(left, right)
        raise FederationLimitExceeded("memory_budget_bytes must be 1..33554432.")

    started = time.perf_counter()
    deadline = time.monotonic() + plan.limits.timeout_seconds
    if attempt_deadline is not None:
        if type(attempt_deadline) not in (int, float) or not math.isfinite(attempt_deadline):
            await _close_streams(left, right)
            raise FederationInputError("Invalid attempt deadline.")
        deadline = min(deadline, attempt_deadline)

    left_proj_cols = tuple(dict.fromkeys(o.column for o in plan.output if o.side == "left"))
    right_proj_cols = tuple(dict.fromkeys(o.column for o in plan.output if o.side == "right"))
    left_proj_pos = {col: i for i, col in enumerate(left_proj_cols)}
    right_proj_pos = {col: i for i, col in enumerate(right_proj_cols)}

    left_buckets: dict[int | bytes, list[tuple[Any, ...]]] = defaultdict(list)
    left_counts: dict[int | bytes, int] = defaultdict(int)
    right_matched: dict[int | bytes, list[tuple[Any, ...]]] = defaultdict(list)
    out_rows: list[tuple[Any, ...]] = []

    input_bytes = 0
    memory_bytes = 0
    peak_memory_bytes = 0
    left_rows_read = 0
    right_rows_read = 0

    def _charge_input_bytes(delta: int) -> None:
        nonlocal input_bytes
        input_bytes += delta
        if input_bytes > plan.limits.input_bytes_total:
            raise FederationLimitExceeded("Combined source inputs exceeded input_bytes_total.")

    def _charge_memory(delta: int) -> None:
        nonlocal memory_bytes, peak_memory_bytes
        memory_bytes += delta
        if memory_bytes > memory_budget_bytes:
            raise FederationLimitExceeded("Federation attempt exceeded memory budget.")
        if memory_bytes > peak_memory_bytes:
            peak_memory_bytes = memory_bytes

    try:
        _check_cancel(cancel)
        _check_deadline(deadline)

        left_join_idx, left_proj_idxs, left_types = _validate_stream_contract(
            left,
            expected_db_id=plan.left.database_id,
            expected_table=plan.left.table,
            join_column=plan.join.left_column,
            expected_key_type=plan.join.key_type,
            projected_columns=left_proj_cols,
        )
        right_join_idx, right_proj_idxs, right_types = _validate_stream_contract(
            right,
            expected_db_id=plan.right.database_id,
            expected_table=plan.right.table,
            join_column=plan.join.right_column,
            expected_key_type=plan.join.key_type,
            projected_columns=right_proj_cols,
        )

        # Charge source headers upfront.
        _charge_input_bytes(encoded_header_bytes(left.columns, left.column_types))
        _charge_input_bytes(encoded_header_bytes(right.columns, right.column_types))

        # 1) Read and hash the left source stream.
        expected_left_len = len(left.columns)
        async with asyncio.timeout(max(0.0, deadline - time.monotonic())):
            async for row in _iter_rows(left.rows):
                _check_cancel(cancel)
                _check_deadline(deadline)
                left_rows_read += 1
                if left_rows_read > plan.limits.input_rows_per_source:
                    raise FederationLimitExceeded("Left source exceeded input_rows_per_source.")
                if not isinstance(row, (list, tuple)) or len(row) != expected_left_len:
                    raise FederationInputError("Left source row shape mismatch.")
                for cell in row:
                    validate_scalar_cell(cell)
                _charge_input_bytes(encoded_json_bytes(list(row)) + 1)

                key = extract_join_key(row[left_join_idx], plan.join.key_type)
                if key is None:
                    continue  # NULL never matches.
                proj_tuple = tuple(row[i] for i in left_proj_idxs)
                key_mem = estimate_key_memory_bytes(key) if key not in left_buckets else 0
                _charge_memory(key_mem + estimate_row_memory_bytes(proj_tuple))
                left_buckets[key].append(proj_tuple)
                left_counts[key] += 1

        _validate_completeness(left, "Left")
        await left.close()

        # 2) Stream the right source; check exact join fanout BEFORE allocating joined rows.
        expected_right_len = len(right.columns)
        projected_output_rows = 0
        async with asyncio.timeout(max(0.0, deadline - time.monotonic())):
            async for row in _iter_rows(right.rows):
                _check_cancel(cancel)
                _check_deadline(deadline)
                right_rows_read += 1
                if right_rows_read > plan.limits.input_rows_per_source:
                    raise FederationLimitExceeded("Right source exceeded input_rows_per_source.")
                if not isinstance(row, (list, tuple)) or len(row) != expected_right_len:
                    raise FederationInputError("Right source row shape mismatch.")
                for cell in row:
                    validate_scalar_cell(cell)
                _charge_input_bytes(encoded_json_bytes(list(row)) + 1)

                key = extract_join_key(row[right_join_idx], plan.join.key_type)
                if key is None or key not in left_counts:
                    continue  # NULL never matches; unmatched right rows dropped immediately.

                match_mult = left_counts[key]
                if projected_output_rows + match_mult > plan.limits.output_rows:
                    raise FederationLimitExceeded("Join fanout exceeded output_rows limit.")
                projected_output_rows += match_mult

                proj_tuple = tuple(row[i] for i in right_proj_idxs)
                key_mem = estimate_key_memory_bytes(key) if key not in right_matched else 0
                _charge_memory(key_mem + estimate_row_memory_bytes(proj_tuple))
                right_matched[key].append(proj_tuple)

        _validate_completeness(right, "Right")
        await right.close()

        # 3) Emit exact aliased output rows while strictly checking output_bytes & memory.
        out_cols = tuple(o.alias for o in plan.output)
        out_types = tuple(
            left_types[o.column] if o.side == "left" else right_types[o.column]
            for o in plan.output
        )
        out_mapping = tuple(
            (0, left_proj_pos[o.column]) if o.side == "left" else (1, right_proj_pos[o.column])
            for o in plan.output
        )

        output_bytes = encoded_header_bytes(out_cols, out_types)
        if output_bytes > plan.limits.output_bytes:
            raise FederationLimitExceeded("Output header exceeded output_bytes limit.")

        for key, right_rows in right_matched.items():
            for right_proj in right_rows:
                for left_proj in left_buckets[key]:
                    _check_cancel(cancel)
                    _check_deadline(deadline)
                    if len(out_rows) >= plan.limits.output_rows:
                        raise FederationLimitExceeded("Joined result exceeded output_rows limit.")
                    joined = tuple(
                        (left_proj if side == 0 else right_proj)[pos] for side, pos in out_mapping
                    )
                    row_bytes = (encoded_json_bytes(list(joined)) + (1 if out_rows else 0)
                                 + len(str(len(out_rows) + 1)) - len(str(len(out_rows))))
                    if output_bytes + row_bytes > plan.limits.output_bytes:
                        raise FederationLimitExceeded("Joined result exceeded output_bytes limit.")
                    _charge_memory(estimate_row_memory_bytes(joined))
                    output_bytes += row_bytes
                    out_rows.append(joined)

        return FederationResult(
            columns=out_cols,
            column_types=out_types,
            rows=tuple(out_rows),
            row_count=len(out_rows),
            left_rows_read=left_rows_read,
            right_rows_read=right_rows_read,
            input_bytes_total=input_bytes,
            output_bytes=output_bytes,
            peak_memory_bytes=peak_memory_bytes,
            elapsed_ms=round((time.perf_counter() - started) * 1000, 2),
        )
    except TimeoutError:
        raise FederationTimeout("Federation execution exceeded timeout_seconds.") from None
    finally:
        # Always wipe intermediate buffers and close both streams (zero partial results).
        left_buckets.clear()
        left_counts.clear()
        right_matched.clear()
        out_rows.clear()
        await _close_streams(left, right)


async def _close_streams(left: Any, right: Any) -> None:
    for stream in (left, right):
        close_fn = getattr(stream, "close", None)
        if callable(close_fn):
            try:
                await close_fn()
            except Exception:
                pass
