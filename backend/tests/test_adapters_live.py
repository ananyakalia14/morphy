"""Live integration tests for PostgresAdapter and MySqlFamilyAdapter.

Opt-in via environment variables (skipped automatically when services are absent):
- MORPHY_ADAPTER_PG_URI (e.g. postgresql://postgres@127.0.0.1:55432/postgres?sslmode=disable)
- MORPHY_ADAPTER_MYSQL_URI (e.g. mysql://morphy_reader:fixture-read-only@127.0.0.1:55336/morphy_fixture?sslmode=disable)
- MORPHY_ADAPTER_MARIADB_URI (e.g. mariadb://morphy_reader:fixture-read-only@127.0.0.1:55337/morphy_fixture?sslmode=disable)
"""

from __future__ import annotations

import asyncio
import os
import threading
from urllib.parse import urlsplit
from uuid import uuid4

import pytest

from app.engine.adapters import (
    AdapterCancelled,
    AdapterLimitExceeded,
    AdapterPlanError,
    CredentialLease,
    ExecutionLimits,
    MySqlFamilyAdapter,
    PostgresAdapter,
    SimpleCancellationToken,
    create_compiled_plan,
)
from app.engine.security import compile_query


def _host_allowlist(uri: str, default_port: int) -> frozenset[str]:
    parts = urlsplit(uri)
    host = (parts.hostname or "").lower()
    port = parts.port or default_port
    return frozenset({f"{host}:{port}"})


def test_postgres_adapter_live_lifecycle_policy_limits_and_cancel():
    uri = os.getenv("MORPHY_ADAPTER_PG_URI")
    if not uri:
        pytest.skip("Set MORPHY_ADAPTER_PG_URI to run live PostgreSQL adapter tests.")

    db_id, other_id = uuid4(), uuid4()
    lease = CredentialLease(database_id=db_id, dialect="postgres", secret_uri_or_payload=uri)
    other_lease = CredentialLease(database_id=other_id, dialect="postgres", secret_uri_or_payload=uri)
    allow = _host_allowlist(uri, 5432)

    async def scenario():
        adapter = PostgresAdapter(allow)
        ok = await adapter.test_connection(lease)
        assert ok.ok is True
        assert (ok.table_count or 0) >= 2

        await adapter.connect(lease)
        try:
            schema = await adapter.reflect_schema()
            assert {"adapter_customers", "adapter_orders"} <= set(schema)

            fks = await adapter.discover_foreign_keys()
            assert any(
                e.src_table == "adapter_orders"
                and e.src_column == "customer_id"
                and e.dst_table == "adapter_customers"
                and e.dst_column == "id"
                for e in fks
            )

            policy = {
                "mode": "QUERY_ONLY",
                "table_columns": {
                    "adapter_customers": ["id", "name", "region"],
                    "adapter_orders": ["id", "customer_id", "amount", "note"],
                },
                "row_rules": [
                    {"table": "adapter_customers", "column": "region", "op": "eq", "value": "APAC"}
                ],
            }
            sql = compile_query(
                "SELECT c.name, o.amount FROM adapter_orders o "
                "JOIN adapter_customers c ON o.customer_id = c.id",
                schema,
                policy,
                dialect="postgres",
            )
            plan = create_compiled_plan(lease, sql, sql_dialect="postgres", policy_version=1, schema_version=1)
            await adapter.validate_plan(plan)

            # Cross-source plan reuse must fail on both validate_plan and execute_readonly.
            foreign_plan = create_compiled_plan(other_lease, sql, sql_dialect="postgres")
            with pytest.raises(AdapterPlanError):
                await adapter.validate_plan(foreign_plan)
            with pytest.raises(AdapterPlanError):
                await adapter.execute_readonly(foreign_plan, ExecutionLimits())

            token = SimpleCancellationToken()
            res = await adapter.execute_readonly(plan, ExecutionLimits(), cancel=token)
            assert res.row_count == 1
            assert res.rows[0][0] == "Studio Koto"
            assert float(res.rows[0][1]) == 250.5
            assert res.truncated is False
            assert token.callback_count == 0

            # max_rows truncation check.
            all_sql = 'SELECT "id" FROM "public"."adapter_orders" ORDER BY "id"'
            all_plan = create_compiled_plan(lease, all_sql, sql_dialect="postgres")
            trunc = await adapter.execute_readonly(all_plan, ExecutionLimits(max_rows=1))
            assert trunc.row_count == 1
            assert trunc.truncated is True

            # Multibyte UTF-8 byte cap ('日本語テスト' is 6 chars / 18 UTF-8 bytes).
            mb_sql = 'SELECT "note" FROM "public"."adapter_orders" WHERE "id" = 10'
            mb_plan = create_compiled_plan(lease, mb_sql, sql_dialect="postgres")
            with pytest.raises(AdapterLimitExceeded):
                await adapter.execute_readonly(mb_plan, ExecutionLimits(max_bytes=10))
        finally:
            await adapter.close()

        # Reconnect to verify active mid-query cancellation cleanly tears down session.
        await adapter.connect(lease)
        cancel_token = SimpleCancellationToken()
        sleep_plan = create_compiled_plan(lease, "SELECT pg_sleep(5)", sql_dialect="postgres")
        timer = threading.Timer(0.1, cancel_token.cancel)
        timer.start()
        try:
            with pytest.raises(AdapterCancelled):
                await adapter.execute_readonly(
                    sleep_plan, ExecutionLimits(statement_timeout_s=10.0), cancel=cancel_token
                )
            assert cancel_token.callback_count == 0
        finally:
            timer.cancel()
            await adapter.close()
            await adapter.close()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "dialect,env_var",
    [
        ("mysql", "MORPHY_ADAPTER_MYSQL_URI"),
        ("mariadb", "MORPHY_ADAPTER_MARIADB_URI"),
    ],
)
def test_mysql_family_adapter_live_lifecycle_policy_and_limits(dialect: str, env_var: str):
    uri = os.getenv(env_var)
    if not uri:
        pytest.skip(f"Set {env_var} to run live {dialect} adapter tests.")

    db_id, other_id = uuid4(), uuid4()
    schema_name = urlsplit(uri).path.lstrip("/")
    lease = CredentialLease(
        database_id=db_id, dialect=dialect, secret_uri_or_payload=uri, source_schema=schema_name
    )
    other_lease = CredentialLease(
        database_id=other_id, dialect=dialect, secret_uri_or_payload=uri, source_schema=schema_name
    )
    allow = _host_allowlist(uri, 3306)

    async def scenario():
        adapter = MySqlFamilyAdapter(dialect, allow)
        ok = await adapter.test_connection(lease)
        assert ok.ok is True
        assert (ok.table_count or 0) >= 1

        await adapter.connect(lease)
        try:
            schema = await adapter.reflect_schema()
            assert "orders" in schema
            fks = await adapter.discover_foreign_keys()
            assert isinstance(fks, list)

            first_table = "orders"
            cols = list(schema[first_table])
            policy = {
                "mode": "QUERY_ONLY",
                "table_columns": {first_table: cols},
                "row_rules": [],
            }
            if "region" in cols:
                # Case-sensitive value check ensures BINARY equality preserves strict casing.
                policy["row_rules"] = [
                    {"table": first_table, "column": "region", "op": "eq", "value": "apac"}
                ]
            sql = compile_query(
                f"SELECT {cols[0]} FROM {first_table}",
                schema,
                policy,
                dialect="mysql",
                source_schema=schema_name,
            )
            plan = create_compiled_plan(lease, sql, sql_dialect="mysql", policy_version=1, schema_version=1)
            await adapter.validate_plan(plan)

            # Cross-source plan reuse rejected.
            foreign_plan = create_compiled_plan(other_lease, sql, sql_dialect="mysql")
            with pytest.raises(AdapterPlanError):
                await adapter.validate_plan(foreign_plan)
            with pytest.raises(AdapterPlanError):
                await adapter.execute_readonly(foreign_plan, ExecutionLimits())

            token = SimpleCancellationToken()
            res = await adapter.execute_readonly(plan, ExecutionLimits(), cancel=token)
            assert res.truncated is False
            assert token.callback_count == 0
            if "region" in cols:
                # BINARY equality must match only the exact lowercase 'apac' row (id=2),
                # never uppercase 'APAC'.
                assert res.rows == [[2]]

            # Pre-cancelled token short-circuits cleanly.
            pre_cancel = SimpleCancellationToken()
            pre_cancel.cancel()
            with pytest.raises(AdapterCancelled):
                await adapter.execute_readonly(plan, ExecutionLimits(), cancel=pre_cancel)
        finally:
            await adapter.close()
            await adapter.close()

    asyncio.run(scenario())
