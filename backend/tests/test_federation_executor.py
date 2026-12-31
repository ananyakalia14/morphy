"""Comprehensive adversarial and regression tests for P5-05 bounded federation executor."""

from __future__ import annotations

import asyncio
from dataclasses import replace
import threading
import pytest

from app.engine.federation import (
    HARD_MEMORY_BYTES,
    FederationCancelled,
    FederationInputError,
    FederationLimitExceeded,
    FederationTimeout,
    FederationTypeError,
    SourceStream,
    execute_federation,
    parse_plan,
)

LEFT_ID = "00000000-0000-4000-8000-000000000001"
RIGHT_ID = "00000000-0000-4000-8000-000000000002"


def _make_plan(
    *,
    key_type="int64",
    left_col="customer_id",
    right_col="id",
    output=None,
    limits=None,
):
    return parse_plan(
        {
            "version": 1,
            "left": {"database_id": LEFT_ID, "table": "orders"},
            "right": {"database_id": RIGHT_ID, "table": "customers"},
            "join": {"left_column": left_col, "right_column": right_col, "key_type": key_type},
            "output": output
            or [
                {"side": "left", "column": "amount", "alias": "order_amount"},
                {"side": "right", "column": "name", "alias": "customer_name"},
            ],
            "limits": limits
            or {
                "input_rows_per_source": 999,
                "input_bytes_total": 2_000_000,
                "output_rows": 1000,
                "output_bytes": 2_000_000,
                "timeout_seconds": 10,
            },
        }
    )


class _SimpleCancel:
    def __init__(self, cancelled=False):
        self._flag = threading.Event()
        if cancelled:
            self._flag.set()

    def is_cancelled(self) -> bool:
        return self._flag.is_set()

    def cancel(self) -> None:
        self._flag.set()


def test_int64_join_nulls_duplicates_boundaries_and_aliases():
    plan = _make_plan(
        output=[
            {"side": "right", "column": "name", "alias": "cname"},
            {"side": "left", "column": "amount", "alias": "amt"},
            {"side": "left", "column": "amount", "alias": "amt_copy"},
        ]
    )
    i64_min = -(2**63)
    i64_max = 2**63 - 1
    left = SourceStream(
        LEFT_ID, "orders", ("customer_id", "amount"), ("int64", "int64"),
        [
            (1, 10),
            (1, 20),       # duplicate left key
            (None, 999),   # NULL never matches NULL
            (i64_min, 1),  # signed int64 lower boundary
            (i64_max, 2),  # signed int64 upper boundary
            (3, None),     # NULL payload preserved
        ],
    )
    right = SourceStream(
        RIGHT_ID, "customers", ("id", "name"), ("bigint", "text"),
        [
            (1, "A"),
            (1, "B"),       # duplicate right key -> 2x2=4 rows for key=1
            (None, "NONE"), # NULL never matches
            (i64_min, "MIN"),
            (i64_max, "MAX"),
            (3, "NULL_AMT"),
            (4, "UNMATCHED"),
        ],
    )

    res = asyncio.run(execute_federation(plan, left, right))
    assert res.columns == ("cname", "amt", "amt_copy")
    assert res.column_types == ("text", "int64", "int64")
    assert res.row_count == 7
    assert sorted(res.rows, key=lambda r: (r[0], -1 if r[1] is None else r[1])) == sorted(
        [
            ("A", 10, 10),
            ("A", 20, 20),
            ("B", 10, 10),
            ("B", 20, 20),
            ("MIN", 1, 1),
            ("MAX", 2, 2),
            ("NULL_AMT", None, None),
        ],
        key=lambda r: (r[0], -1 if r[1] is None else r[1]),
    )
    assert left.closed and right.closed


def test_exact_utf8_text_join_no_folding_or_normalization():
    plan = _make_plan(
        key_type="text",
        left_col="code",
        right_col="code",
        output=[
            {"side": "left", "column": "code", "alias": "lcode"},
            {"side": "right", "column": "label", "alias": "rlabel"},
        ],
    )
    nfc = "\u00e9"       # � composed
    nfd = "e\u0301"      # e + combining acute
    left = SourceStream(
        LEFT_ID, "orders", ("code",), ("text",),
        [("A",), ("a",), ("a ",), (nfc,), ("?????",), (None,)],
    )
    right = SourceStream(
        RIGHT_ID, "customers", ("code", "label"), ("varchar", "text"),
        [("A", "upper"), ("a", "lower"), ("a", "dup_lower"), (nfd, "nfd"), ("?????", "emoji"), (None, "null")],
    )
    res = asyncio.run(execute_federation(plan, left, right))
    assert sorted(res.rows) == sorted([("A", "upper"), ("a", "lower"), ("a", "dup_lower"), ("?????", "emoji")])
    assert left.closed and right.closed


def test_reject_untyped_dict_mutated_plan_and_stream_contract():
    plan = _make_plan()
    left = SourceStream(LEFT_ID, "orders", ("customer_id", "amount"), ("int64", "int64"), [(1, 10)])
    right = SourceStream(RIGHT_ID, "customers", ("id", "name"), ("int64", "text"), [(1, "A")])

    with pytest.raises(FederationInputError):
        asyncio.run(execute_federation(plan.to_wire(), left, right))  # type: ignore[arg-type]

    mutated = replace(plan, version=2)
    with pytest.raises(FederationInputError):
        asyncio.run(execute_federation(mutated, left, right))

    # Wrong database_id / hidden extra column / duplicate column / mismatched key type
    cases = [
        SourceStream(RIGHT_ID, "orders", ("customer_id", "amount"), ("int64", "int64"), []),
        SourceStream(LEFT_ID, "orders", ("customer_id", "amount", "secret"), ("int64", "int64", "text"), []),
        SourceStream(LEFT_ID, "orders", ("customer_id", "customer_id"), ("int64", "int64"), []),
        SourceStream(LEFT_ID, "orders", ("customer_id", "amount"), ("float", "int64"), []),
        SourceStream(LEFT_ID, "orders", ("customer_id", "amount"), ("int4", "int64"), []),
    ]
    for bad_left in cases:
        r = SourceStream(RIGHT_ID, "customers", ("id", "name"), ("int64", "text"), [])
        with pytest.raises((FederationInputError, FederationTypeError)):
            asyncio.run(execute_federation(plan, bad_left, r))
        assert bad_left.closed and r.closed


def test_reject_invalid_types_booleans_overflow_nan_inf_and_surrogates():
    plan = _make_plan()
    bad_left_rows = [
        [(True, 10)],                # bool as int64 join key
        [(False, 10)],               # bool as int64 join key
        [("1", 10)],                 # string as int64 join key
        [(1.0, 10)],                 # float as int64 join key
        [(2**63, 10)],               # int64 overflow
        [(-(2**63) - 1, 10)],        # int64 underflow
        [(1, float("nan"))],         # NaN
        [(1, float("inf"))],         # +Inf
        [(1, float("-inf"))],        # -Inf
        [(1, 1 + 2j)],               # complex
        [(1, {"nested": 1})],        # dict
        [(1, [1, 2])],               # list
        [(1, b"bytes")],             # raw bytes
        [(1, "\ud800")],             # lone UTF-16 surrogate
        [(1,)],                      # wrong row arity
    ]
    for rows in bad_left_rows:
        left = SourceStream(LEFT_ID, "orders", ("customer_id", "amount"), ("int64", "int64"), rows)
        right = SourceStream(RIGHT_ID, "customers", ("id", "name"), ("int64", "text"), [(1, "A")])
        with pytest.raises((FederationTypeError, FederationInputError)) as exc:
            asyncio.run(execute_federation(plan, left, right))
        assert "A" not in str(exc.value)
        assert left.closed and right.closed


def test_fanout_protection_and_all_limits_enforced():
    # Fanout: 50 x 50 = 2500 > output_rows=1000 aborts BEFORE allocating joined output.
    plan_fanout = _make_plan(
        limits={"input_rows_per_source": 999, "input_bytes_total": 2_000_000,
                "output_rows": 1000, "output_bytes": 2_000_000, "timeout_seconds": 10}
    )
    left = SourceStream(LEFT_ID, "orders", ("customer_id", "amount"), ("int64", "int64"), [(7, i) for i in range(50)])
    right = SourceStream(RIGHT_ID, "customers", ("id", "name"), ("int64", "text"), [(7, f"n{i}") for i in range(50)])
    with pytest.raises(FederationLimitExceeded):
        asyncio.run(execute_federation(plan_fanout, left, right))
    assert left.closed and right.closed

    # Sentinel row: input_rows_per_source=2 rejects 3rd row.
    plan_in_rows = _make_plan(
        limits={"input_rows_per_source": 2, "input_bytes_total": 2_000_000,
                "output_rows": 10, "output_bytes": 2_000_000, "timeout_seconds": 10}
    )
    left_ok = SourceStream(LEFT_ID, "orders", ("customer_id", "amount"), ("int64", "int64"), [(1, 1), (2, 2)])
    right_ok = SourceStream(RIGHT_ID, "customers", ("id", "name"), ("int64", "text"), [(1, "a"), (2, "b")])
    assert asyncio.run(execute_federation(plan_in_rows, left_ok, right_ok)).row_count == 2

    left_over = SourceStream(LEFT_ID, "orders", ("customer_id", "amount"), ("int64", "int64"), [(1, 1), (2, 2), (3, 3)])
    right_2 = SourceStream(RIGHT_ID, "customers", ("id", "name"), ("int64", "text"), [(1, "a")])
    with pytest.raises(FederationLimitExceeded):
        asyncio.run(execute_federation(plan_in_rows, left_over, right_2))

    # input_bytes_total cap.
    plan_in_bytes = _make_plan(
        limits={"input_rows_per_source": 10, "input_bytes_total": 200,
                "output_rows": 10, "output_bytes": 2_000_000, "timeout_seconds": 10}
    )
    l_b = SourceStream(LEFT_ID, "orders", ("customer_id", "amount"), ("int64", "int64"), [(1, 10)])
    r_b = SourceStream(RIGHT_ID, "customers", ("id", "name"), ("int64", "text"), [(1, "x" * 200)])
    with pytest.raises(FederationLimitExceeded):
        asyncio.run(execute_federation(plan_in_bytes, l_b, r_b))

    # output_bytes cap.
    plan_out_bytes = _make_plan(
        limits={"input_rows_per_source": 10, "input_bytes_total": 2_000_000,
                "output_rows": 10, "output_bytes": 120, "timeout_seconds": 10}
    )
    l_o = SourceStream(LEFT_ID, "orders", ("customer_id", "amount"), ("int64", "int64"), [(1, 10)])
    r_o = SourceStream(RIGHT_ID, "customers", ("id", "name"), ("int64", "text"), [(1, "x" * 200)])
    with pytest.raises(FederationLimitExceeded):
        asyncio.run(execute_federation(plan_out_bytes, l_o, r_o))

    # Memory budget ceiling (> 32 MiB rejected; tight budget triggers FederationLimitExceeded).
    l_m = SourceStream(LEFT_ID, "orders", ("customer_id", "amount"), ("int64", "int64"), [(1, 10)])
    r_m = SourceStream(RIGHT_ID, "customers", ("id", "name"), ("int64", "text"), [(1, "a")])
    with pytest.raises(FederationLimitExceeded):
        asyncio.run(execute_federation(plan_fanout, l_m, r_m, memory_budget_bytes=HARD_MEMORY_BYTES + 1))
    l_m2 = SourceStream(LEFT_ID, "orders", ("customer_id", "amount"), ("int64", "int64"), [(1, 10)])
    r_m2 = SourceStream(RIGHT_ID, "customers", ("id", "name"), ("int64", "text"), [(1, "a")])
    with pytest.raises(FederationLimitExceeded):
        asyncio.run(execute_federation(plan_fanout, l_m2, r_m2, memory_budget_bytes=64))


def test_truncated_incomplete_timeout_and_cancel_cleanup():
    plan = _make_plan(
        limits={"input_rows_per_source": 100, "input_bytes_total": 2_000_000,
                "output_rows": 100, "output_bytes": 2_000_000, "timeout_seconds": 1}
    )

    # Truncated left / incomplete right rejected.
    l_trunc = SourceStream(LEFT_ID, "orders", ("customer_id", "amount"), ("int64", "int64"), [(1, 1)], truncated=True)
    r_ok = SourceStream(RIGHT_ID, "customers", ("id", "name"), ("int64", "text"), [(1, "a")])
    with pytest.raises(FederationInputError):
        asyncio.run(execute_federation(plan, l_trunc, r_ok))
    assert l_trunc.closed and r_ok.closed

    l_ok = SourceStream(LEFT_ID, "orders", ("customer_id", "amount"), ("int64", "int64"), [(1, 1)])
    r_inc = SourceStream(RIGHT_ID, "customers", ("id", "name"), ("int64", "text"), [(1, "a")], complete=False)
    with pytest.raises(FederationInputError):
        asyncio.run(execute_federation(plan, l_ok, r_inc))
    assert l_ok.closed and r_inc.closed

    # Cancel before start.
    l_c = SourceStream(LEFT_ID, "orders", ("customer_id", "amount"), ("int64", "int64"), [(1, 1)])
    r_c = SourceStream(RIGHT_ID, "customers", ("id", "name"), ("int64", "text"), [(1, "a")])
    with pytest.raises(FederationCancelled):
        asyncio.run(execute_federation(plan, l_c, r_c, cancel=_SimpleCancel(cancelled=True)))
    assert l_c.closed and r_c.closed

    # Cancel mid-stream on async generator.
    async def run_mid_cancel():
        token = _SimpleCancel()
        closed_flag = {"left": False, "right": False}

        async def left_gen():
            try:
                yield (1, 10)
                token.cancel()
                yield (2, 20)
            finally:
                closed_flag["left"] = True

        async def right_gen():
            try:
                yield (1, "a")
            finally:
                closed_flag["right"] = True

        ls = SourceStream(LEFT_ID, "orders", ("customer_id", "amount"), ("int64", "int64"), left_gen())
        rs = SourceStream(RIGHT_ID, "customers", ("id", "name"), ("int64", "text"), right_gen())
        with pytest.raises(FederationCancelled):
            await execute_federation(plan, ls, rs, cancel=token)
        assert closed_flag["left"] is True
        assert ls.closed and rs.closed

    asyncio.run(run_mid_cancel())

    # Shared monotonic deadline timeout (including a completely stalled stream).
    async def run_timeout():
        async def slow_gen():
            yield (1, 10)
            await asyncio.sleep(5.0)
            yield (2, 20)

        ls = SourceStream(LEFT_ID, "orders", ("customer_id", "amount"), ("int64", "int64"), slow_gen())
        rs = SourceStream(RIGHT_ID, "customers", ("id", "name"), ("int64", "text"), [(1, "a")])
        with pytest.raises(FederationTimeout):
            await execute_federation(plan, ls, rs)
        assert ls.closed and rs.closed

    asyncio.run(run_timeout())


def test_executor_respects_already_elapsed_attempt_deadline():
    import time
    plan = _make_plan()
    left = SourceStream(LEFT_ID, "orders", ("customer_id", "amount"), ("int64", "int64"), [(1, 10)])
    right = SourceStream(RIGHT_ID, "customers", ("id", "name"), ("int64", "text"), [(1, "A")])
    with pytest.raises(FederationTimeout):
        asyncio.run(execute_federation(plan, left, right, attempt_deadline=time.monotonic() - 1))
    assert left.closed and right.closed


def test_output_byte_accounting_includes_multidigit_row_count():
    from app.engine.federation.codec import encoded_json_bytes
    plan = _make_plan()
    left = SourceStream(LEFT_ID, "orders", ("customer_id", "amount"), ("int64", "int64"),
                        [(1, i) for i in range(12)])
    right = SourceStream(RIGHT_ID, "customers", ("id", "name"), ("int64", "text"), [(1, "A")])
    result = asyncio.run(execute_federation(plan, left, right))
    assert result.row_count == 12
    assert result.output_bytes == encoded_json_bytes({"columns": list(result.columns),
        "column_types": list(result.column_types), "rows": [list(row) for row in result.rows],
        "row_count": 12, "truncated": False})
