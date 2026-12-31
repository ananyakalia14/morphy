"""Integration and security tests for the PG + SQLite federation bridge (P5-05)."""

from __future__ import annotations

import asyncio
import os
from uuid import UUID, uuid4

import asyncpg
import pytest

from app.engine.adapters.base import CredentialLease, QueryResult
from app.engine.federation.bridge import (
    AuthorizedSourceBinding,
    execute_federation_with_adapters,
)
from app.engine.federation.codec import (
    FederationError,
    FederationInputError,
    FederationLimitExceeded,
    FederationTimeout,
)
from app.engine.federation.plan import parse_plan


def _plan(left_id: str, right_id: str, left_table: str, right_table: str, *, key_type="text", left_col="cust_key", right_col="cust_key", output=None, limits=None):
    return parse_plan(
        {
            "version": 1,
            "left": {"database_id": left_id, "table": left_table},
            "right": {"database_id": right_id, "table": right_table},
            "join": {"left_column": left_col, "right_column": right_col, "key_type": key_type},
            "output": output
            or [
                {"side": "left", "column": "amount", "alias": "amount"},
                {"side": "right", "column": "name", "alias": "customer_name"},
            ],
            "limits": limits
            or {
                "input_rows_per_source": 50,
                "input_bytes_total": 100_000,
                "output_rows": 50,
                "output_bytes": 100_000,
                "timeout_seconds": 10,
            },
        }
    )


def _csv_binding(db_id: str, csv_text: str, *, table_columns, row_rules=(), federation_enabled=True, allowed_join_columns=("cust_key",), mode="QUERY_ONLY"):
    return AuthorizedSourceBinding(
        lease=CredentialLease(database_id=UUID(db_id), dialect="sqlite", secret_uri_or_payload=csv_text),
        policy={"mode": mode, "table_columns": table_columns, "row_rules": list(row_rules)},
        federation_enabled=federation_enabled,
        allowed_tables=frozenset({"records"}),
        allowed_join_columns=frozenset(allowed_join_columns),
    )


def test_pre_connection_denials_never_connect():
    l_id, r_id = str(uuid4()), str(uuid4())
    plan = _plan(l_id, r_id, "records", "records")
    connect_calls = {"count": 0}

    class _SpyAdapter:
        async def connect(self, lease):
            connect_calls["count"] += 1
            raise AssertionError("Adapter connect() MUST NOT be called when pre-check denies!")

        async def close(self):
            pass

    ok_right = _csv_binding(r_id, "cust_key,name\nK1,Alice\n", table_columns={"records": ["cust_key", "name"]})
    denied_lefts = [
        # Masked/hidden join key
        _csv_binding(l_id, "cust_key,amount\nK1,10\n", table_columns={"records": ["amount"]}),
        # Hidden output column
        _csv_binding(l_id, "cust_key,amount\nK1,10\n", table_columns={"records": ["cust_key"]}),
        # Federation disabled on source
        _csv_binding(l_id, "cust_key,amount\nK1,10\n", table_columns={"records": ["cust_key", "amount"]}, federation_enabled=False),
        # Join column not allowlisted for federation
        _csv_binding(l_id, "cust_key,amount\nK1,10\n", table_columns={"records": ["cust_key", "amount"]}, allowed_join_columns=("other",)),
        # VIEW_ONLY role cannot execute federation
        _csv_binding(l_id, "cust_key,amount\nK1,10\n", table_columns={"records": ["cust_key", "amount"]}, mode="VIEW_ONLY"),
        # Unsupported dialect (mongodb)
        AuthorizedSourceBinding(
            lease=CredentialLease(database_id=UUID(l_id), dialect="mongodb", secret_uri_or_payload="mongodb://127.0.0.1:27017/db"),
            policy={"mode": "QUERY_ONLY", "table_columns": {"records": ["cust_key", "amount"]}, "row_rules": []},
            federation_enabled=True,
            allowed_tables=frozenset({"records"}),
            allowed_join_columns=frozenset({"cust_key"}),
        ),
        # Non-loopback PostgreSQL URI rejected before connect
        AuthorizedSourceBinding(
            lease=CredentialLease(database_id=UUID(l_id), dialect="postgres", secret_uri_or_payload="postgresql://u:p@db.example.com:5432/prod"),
            policy={"mode": "QUERY_ONLY", "table_columns": {"records": ["cust_key", "amount"]}, "row_rules": []},
            federation_enabled=True,
            allowed_tables=frozenset({"records"}),
            allowed_join_columns=frozenset({"cust_key"}),
        ),
    ]
    for bad_left in denied_lefts:
        with pytest.raises(FederationInputError):
            asyncio.run(
                execute_federation_with_adapters(
                    plan, bad_left, ok_right, adapter_factory=lambda b: _SpyAdapter()
                )
            )
    assert connect_calls["count"] == 0


def test_sqlite_to_sqlite_row_rule_pushdown_hidden_col_and_sentinel():
    l_id, r_id = str(uuid4()), str(uuid4())
    left_csv = "tenant,cust_key,amount,secret_col\nt1,K1,100,hidden1\nt2,K2,999,hidden2\nt1,K3,50,hidden3\n"
    right_csv = "tenant,cust_key,name,ssn\nt1,K1,Alice,000\nt2,K2,Mallory,111\nt1,K1,AliceDup,222\n"

    plan = _plan(l_id, r_id, "records", "records")
    left = _csv_binding(
        l_id, left_csv,
        table_columns={"records": ["cust_key", "amount"]},
        row_rules=[{"table": "records", "column": "tenant", "op": "eq", "value": "t1"}],
    )
    right = _csv_binding(
        r_id, right_csv,
        table_columns={"records": ["cust_key", "name"]},
        row_rules=[{"table": "records", "column": "tenant", "op": "eq", "value": "t1"}],
    )

    res = asyncio.run(execute_federation_with_adapters(plan, left, right))
    assert res.columns == ("amount", "customer_name")
    assert sorted(res.rows) == sorted([("100", "Alice"), ("100", "AliceDup")])

    # Sentinel overflow: input_rows_per_source=1 rejects left source returning 2 rows (t1 has K1, K3).
    plan_tight = _plan(
        l_id, r_id, "records", "records",
        limits={"input_rows_per_source": 1, "input_bytes_total": 100_000,
                "output_rows": 10, "output_bytes": 100_000, "timeout_seconds": 10},
    )
    with pytest.raises((FederationInputError, FederationLimitExceeded)):
        asyncio.run(execute_federation_with_adapters(plan_tight, left, right))


@pytest.mark.skipif(
    not os.getenv("MORPHY_INTEGRATION_DSN"),
    reason="Set MORPHY_INTEGRATION_DSN pointing to a disposable loopback PG17 DB.",
)
def test_live_postgres_and_sqlite_federation_bridge():
    raw_dsn = os.environ["MORPHY_INTEGRATION_DSN"]
    dsn = raw_dsn if "sslmode=" in raw_dsn else f"{raw_dsn}?sslmode=disable"
    tbl_orders = f"fed_orders_{uuid4().hex[:8]}"
    tbl_customers = f"fed_cust_{uuid4().hex[:8]}"

    async def scenario():
        admin = await asyncpg.connect(dsn)
        try:
            await admin.execute(
                f"CREATE TABLE public.{tbl_orders} (tenant text, cust_key text, cid bigint, amount bigint, secret text)"
            )
            await admin.execute(
                f"INSERT INTO public.{tbl_orders} VALUES "
                "('t1','K1',10,120,'s1'), ('t1','K1',10,80,'s2'), ('t2','K2',20,999,'s3'), ('t1',NULL,NULL,50,'s4')"
            )
            await admin.execute(
                f"CREATE TABLE public.{tbl_customers} (tenant text, id bigint, name text, ssn text)"
            )
            await admin.execute(
                f"INSERT INTO public.{tbl_customers} VALUES "
                "('t1',10,'Studio Koto','000'), ('t2',20,'Blocked','111'), ('t1',NULL,'NullRow','222')"
            )

            # 1) PG17 <-> SQLite exact UTF-8 text equijoin with row-rule AND pushdown.
            pg_id, csv_id = str(uuid4()), str(uuid4())
            csv_right = "tenant,cust_key,name,ssn\nt1,K1,Alice,000\nt2,K2,Blocked,111\n"
            plan_txt = _plan(pg_id, csv_id, tbl_orders, "records", key_type="text", left_col="cust_key", right_col="cust_key")
            pg_binding = AuthorizedSourceBinding(
                lease=CredentialLease(database_id=UUID(pg_id), dialect="postgres", secret_uri_or_payload=dsn, source_schema="public"),
                policy={
                    "mode": "QUERY_ONLY",
                    "table_columns": {tbl_orders: ["cust_key", "amount"]},
                    "row_rules": [{"table": tbl_orders, "column": "tenant", "op": "eq", "value": "t1"}],
                },
                federation_enabled=True,
                allowed_tables=frozenset({tbl_orders}),
                allowed_join_columns=frozenset({"cust_key"}),
            )
            csv_binding = _csv_binding(
                csv_id, csv_right,
                table_columns={"records": ["cust_key", "name"]},
                row_rules=[{"table": "records", "column": "tenant", "op": "eq", "value": "t1"}],
            )
            res_txt = await execute_federation_with_adapters(plan_txt, pg_binding, csv_binding)
            assert res_txt.columns == ("amount", "customer_name")
            assert sorted(res_txt.rows) == sorted([(80, "Alice"), (120, "Alice")])

            # 2) PG17 <-> PG17 int64 equijoin across two distinct source bindings (NULL excluded).
            pg_id2 = str(uuid4())
            plan_i64 = _plan(pg_id, pg_id2, tbl_orders, tbl_customers, key_type="int64", left_col="cid", right_col="id")
            pg_left_i64 = AuthorizedSourceBinding(
                lease=CredentialLease(database_id=UUID(pg_id), dialect="postgres", secret_uri_or_payload=dsn, source_schema="public"),
                policy={
                    "mode": "QUERY_ONLY",
                    "table_columns": {tbl_orders: ["cid", "amount"]},
                    "row_rules": [{"table": tbl_orders, "column": "tenant", "op": "eq", "value": "t1"}],
                },
                federation_enabled=True,
                allowed_tables=frozenset({tbl_orders}),
                allowed_join_columns=frozenset({"cid"}),
            )
            pg_right_i64 = AuthorizedSourceBinding(
                lease=CredentialLease(database_id=UUID(pg_id2), dialect="postgres", secret_uri_or_payload=dsn, source_schema="public"),
                policy={
                    "mode": "QUERY_ONLY",
                    "table_columns": {tbl_customers: ["id", "name"]},
                    "row_rules": [{"table": tbl_customers, "column": "tenant", "op": "eq", "value": "t1"}],
                },
                federation_enabled=True,
                allowed_tables=frozenset({tbl_customers}),
                allowed_join_columns=frozenset({"id"}),
            )
            res_i64 = await execute_federation_with_adapters(plan_i64, pg_left_i64, pg_right_i64)
            assert sorted(res_i64.rows) == sorted([(80, "Studio Koto"), (120, "Studio Koto")])

            # 3) Masked join key rejected even on live PG source.
            masked_left = AuthorizedSourceBinding(
                lease=pg_left_i64.lease,
                policy={"mode": "QUERY_ONLY", "table_columns": {tbl_orders: ["amount"]}, "row_rules": []},
                federation_enabled=True,
                allowed_tables=frozenset({tbl_orders}),
                allowed_join_columns=frozenset({"cid"}),
            )
            with pytest.raises(FederationError):
                await execute_federation_with_adapters(plan_i64, masked_left, pg_right_i64)
        finally:
            await admin.execute(f"DROP TABLE IF EXISTS public.{tbl_orders}")
            await admin.execute(f"DROP TABLE IF EXISTS public.{tbl_customers}")
            await admin.close()

    asyncio.run(scenario())


class _BudgetAdapter:
    def __init__(self, columns, rows, limits_seen, *, delay=0, bad_projection=False, bad_count=False):
        self.columns = columns
        self.rows = rows
        self.limits_seen = limits_seen
        self.delay = delay
        self.bad_projection = bad_projection
        self.bad_count = bad_count
        self.closed = False

    async def connect(self, lease):
        await asyncio.sleep(self.delay)

    async def reflect_schema(self):
        return {"records": {c: "text" for c in self.columns}}

    async def validate_plan(self, plan):
        pass

    async def execute_readonly(self, plan, limits, cancel=None):
        self.limits_seen.append(limits.max_bytes)
        return QueryResult(
            columns=list(reversed(self.columns)) if self.bad_projection else self.columns,
            column_types=["text"] * len(self.columns),
            rows=self.rows,
            row_count=len(self.rows) + int(self.bad_count),
            truncated=False, elapsed_ms=0, bytes_read=10, sql=plan.sql,
        )

    async def close(self):
        self.closed = True


def _budget_fixture(**limits):
    l_id, r_id = str(uuid4()), str(uuid4())
    defaults = dict(input_rows_per_source=5, input_bytes_total=2000, output_rows=10,
                    output_bytes=2000, timeout_seconds=3)
    defaults.update(limits)
    plan = _plan(l_id, r_id, "records", "records", limits=defaults)
    left = _csv_binding(l_id, "cust_key,amount\nK1,10\n", table_columns={"records": ["cust_key", "amount"]})
    right = _csv_binding(r_id, "cust_key,name\nK1,Alice\n", table_columns={"records": ["cust_key", "name"]})
    return plan, left, right


def test_bridge_debits_first_read_before_second_and_rejects_relabel():
    plan, left, right = _budget_fixture()
    limits_seen = []
    adapters = [_BudgetAdapter(["cust_key", "amount"], [["K1", "10"]], limits_seen),
                _BudgetAdapter(["cust_key", "name"], [["K1", "Alice"]], limits_seen)]
    iterator = iter(adapters)
    res = asyncio.run(execute_federation_with_adapters(plan, left, right, adapter_factory=lambda _: next(iterator)))
    assert res.rows == (("10", "Alice"),)
    assert limits_seen[0] == plan.limits.input_bytes_total
    assert 0 < limits_seen[1] < limits_seen[0]
    assert res.input_bytes_total <= plan.limits.input_bytes_total
    assert res.peak_memory_bytes <= 32 * 1024 * 1024
    assert all(a.closed for a in adapters)

    for wrong in ("projection", "count"):
        seen = []
        adapters = [_BudgetAdapter(["cust_key", "amount"], [["K1", "10"]], seen,
                                   bad_projection=wrong=="projection", bad_count=wrong=="count"),
                    _BudgetAdapter(["cust_key", "name"], [["K1", "Alice"]], seen)]
        iterator = iter(adapters)
        with pytest.raises(FederationError):
            asyncio.run(execute_federation_with_adapters(plan, left, right, adapter_factory=lambda _: next(iterator)))
        assert len(seen) == 1
        assert all(a.closed for a in adapters)


def test_bridge_timeout_covers_connection_and_second_read():
    plan, left, right = _budget_fixture(timeout_seconds=1)
    adapters = [_BudgetAdapter(["cust_key", "amount"], [["K1", "10"]], [], delay=0.6),
                _BudgetAdapter(["cust_key", "name"], [["K1", "Alice"]], [], delay=0.6)]
    iterator = iter(adapters)
    with pytest.raises(FederationTimeout):
        asyncio.run(execute_federation_with_adapters(plan, left, right, adapter_factory=lambda _: next(iterator)))
    assert all(a.closed for a in adapters)


def test_bridge_rejects_combined_byte_and_buffer_memory_overflow():
    plan, left, right = _budget_fixture(input_bytes_total=180)
    seen = []
    adapters = [_BudgetAdapter(["cust_key", "amount"], [["K1", "10"]], seen),
                _BudgetAdapter(["cust_key", "name"], [["K1", "Alice"]], seen)]
    iterator = iter(adapters)
    with pytest.raises(FederationLimitExceeded):
        asyncio.run(execute_federation_with_adapters(plan, left, right, adapter_factory=lambda _: next(iterator)))
    assert all(a.closed for a in adapters)
    plan, left, right = _budget_fixture()
    iterator = iter(adapters)
    with pytest.raises(FederationLimitExceeded):
        asyncio.run(execute_federation_with_adapters(plan, left, right, memory_budget_bytes=32,
                                                      adapter_factory=lambda _: next(iterator)))
