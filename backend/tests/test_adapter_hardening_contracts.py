"""Tests for adapter hardening fixes and typed ClickHouse/MongoDB integration contracts."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

from pydantic import ValidationError
import pytest

from app.engine.adapters.base import (
    AdapterConfigError,
    CredentialLease,
    ExecutionLimits,
    create_compiled_plan,
)
from app.engine.adapters.clickhouse import ClickHouseAdapter
from app.engine.adapters.contracts import (
    ClickHouseIntegrationContract,
    ClickHousePolicyBinding,
    MongoIntegrationContract,
    MongoTypedJobPayload,
)
from app.engine.adapters.duckdb import DuckDbAdapter
from app.engine.adapters.mysql import MySqlFamilyAdapter
from app.engine.adapters.registry import get_adapter, list_capabilities


def test_registry_keeps_ungated_connectors_unavailable():
    caps = {c.dialect: c for c in list_capabilities()}
    assert caps["clickhouse"].unavailable_reason == "requires_sql_api_policy_integration"
    assert caps["mongodb"].unavailable_reason == "requires_typed_api_and_worker_integration"
    assert caps["snowflake"].unavailable_reason == "externally_blocked_unverified_sandbox"
    assert caps["bigquery"].unavailable_reason == "externally_blocked_unverified_sandbox"
    for blocked in ("clickhouse", "mongodb", "snowflake", "bigquery"):
        with pytest.raises(AdapterConfigError):
            get_adapter(blocked)


def test_mysql_and_mariadb_apply_per_query_server_timeouts():
    for dialect, expected_sql in (
        ("mysql", "SET SESSION max_execution_time = 2500"),
        ("mariadb", "SET SESSION max_statement_time = 2.500"),
    ):
        adapter = MySqlFamilyAdapter(dialect, frozenset({"127.0.0.1:3306"}))
        lease = CredentialLease(uuid4(), dialect, f"{dialect}://u:p@127.0.0.1:3306/app?sslmode=disable")
        plan = create_compiled_plan(lease, "SELECT 1", sql_dialect="mysql")
        executed: list[str] = []

        class _FakeCursor:
            def __init__(self):
                self.description = [("one",)]
                self._done = False

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return None

            async def execute(self, sql):
                executed.append(sql)

            async def fetchmany(self, _n):
                if self._done:
                    return []
                self._done = True
                return [(1,)]

            async def close(self):
                return None

        class _FakeConn:
            def cursor(self, _cls=None):
                return _FakeCursor()

            def close(self):
                return None

        # QuietStreamingCursor is awaited directly (not async with)
        class _FakeConnStream:
            def cursor(self, cls=None):
                cur = _FakeCursor()
                if cls is not None and "Streaming" in cls.__name__:
                    async def _get():
                        return cur
                    return _get()
                return cur

            def close(self):
                return None

        adapter._lease = lease
        adapter._conn = _FakeConnStream()
        result = asyncio.run(
            adapter.execute_readonly(
                plan, ExecutionLimits(statement_timeout_s=2.5, lock_timeout_s=3.0)
            )
        )
        assert result.rows == [[1]]
        assert expected_sql in executed
        assert "SET SESSION lock_wait_timeout = 3" in executed


def test_duckdb_connect_closes_previous_connection_on_reconnect(tmp_path):
    db_id = uuid4()
    src_dir = tmp_path / str(db_id)
    src_dir.mkdir()
    snap = src_dir / "sample.duckdb"
    snap.write_bytes(b"placeholder")

    adapter = DuckDbAdapter(root_dir=str(tmp_path))
    first_conn = MagicMock()
    second_conn = MagicMock()
    conns = iter([first_conn, second_conn])
    adapter._open_connection = lambda _path: next(conns)  # type: ignore[method-assign]

    lease = CredentialLease(db_id, "duckdb", "duckdb:///sample.duckdb")
    asyncio.run(adapter.connect(lease))
    asyncio.run(adapter.connect(lease))
    first_conn.interrupt.assert_called()
    first_conn.close.assert_called_once()
    assert adapter._conn is second_conn


def test_clickhouse_reflect_schema_enforces_4096_column_cap():
    adapter = ClickHouseAdapter(frozenset({"127.0.0.1:8123"}))
    lines = "\n".join(f'["t","c{i}","Int64"]' for i in range(4097))
    fake_resp = MagicMock()
    fake_resp.status_code = 200
    fake_resp.content = lines.encode("utf-8")
    fake_resp.text = lines
    fake_client = MagicMock()
    fake_client.post = AsyncMock(return_value=fake_resp)
    adapter._lease = CredentialLease(uuid4(), "clickhouse", "clickhouse://u:p@127.0.0.1:8123/app?sslmode=disable")
    adapter._target = MagicMock(base_url="http://127.0.0.1:8123/", database="app")
    adapter._target.headers.return_value = {}
    adapter._client = fake_client

    with pytest.raises(AdapterConfigError, match="4,096"):
        asyncio.run(adapter.reflect_schema())
    sent_query = fake_client.post.call_args.kwargs["content"]
    assert "LIMIT 4097" in sent_query


def test_typed_clickhouse_and_mongo_contracts_fail_closed():
    org_id, db_id = uuid4(), uuid4()
    digest = "a" * 64
    ch = ClickHouseIntegrationContract(
        binding=ClickHousePolicyBinding(
            org_id=org_id,
            database_id=db_id,
            database_name="analytics",
            policy_version="p1",
            schema_version="s1",
            credential_hash=digest,
            readonly_role_verified=True,
        ),
        plan_hash=digest,
        compiled_sql="SELECT total FROM metrics LIMIT 10",
        max_rows=100,
        max_bytes=65536,
        statement_timeout_s=5.0,
    )
    assert ch.binding.allow_system_schemas is False
    with pytest.raises(ValidationError):
        ClickHouseIntegrationContract(
            binding=ch.binding,
            plan_hash=digest,
            compiled_sql="SELECT 1; DROP TABLE x",
            max_rows=10,
            max_bytes=1000,
            statement_timeout_s=1.0,
        )

    mongo = MongoIntegrationContract(
        payload=MongoTypedJobPayload(
            org_id=org_id,
            database_id=db_id,
            database_name="app_db",
            collection="orders",
            operation="group_count",
            group_by_field="status",
            filters={"region": "IN"},
            max_rows=100,
            max_bytes=65536,
            statement_timeout_s=5.0,
        ),
        plan_hash=digest,
        policy_version="p1",
        schema_snapshot_hash=digest,
    )
    assert mongo.allow_raw_sql is False
    assert mongo.loopback_only_v1 is True

    # Reject raw MongoDB operators, dotted keys, or raw SQL overrides.
    with pytest.raises(ValidationError):
        MongoTypedJobPayload(
            org_id=org_id,
            database_id=db_id,
            database_name="app_db",
            collection="orders",
            operation="list",
            filters={"$where": "1==1"},
            max_rows=10,
            max_bytes=1000,
            statement_timeout_s=1.0,
        )
    with pytest.raises(ValidationError):
        MongoIntegrationContract(
            payload=mongo.payload,
            plan_hash=digest,
            policy_version="p1",
            schema_snapshot_hash=digest,
            allow_raw_sql=True,  # type: ignore[arg-type]
        )
