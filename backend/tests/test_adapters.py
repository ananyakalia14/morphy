"""Unit tests for the unified DatabaseAdapter contract and core wrappers."""

import asyncio
from uuid import uuid4

import pytest

from app.engine.adapters import (
    AdapterCancelled,
    AdapterConfigError,
    AdapterLimitExceeded,
    AdapterPlanError,
    CompiledPlan,
    CredentialLease,
    DatabaseAdapter,
    ExecutionLimits,
    MySqlFamilyAdapter,
    PostgresAdapter,
    SimpleCancellationToken,
    SqliteCsvAdapter,
    get_adapter,
    list_capabilities,
    make_plan_hash,
    utf8_row_bytes,
)
from app.engine.adapters.mysql import _normalize_allowed_hosts


def test_credential_lease_repr_redacts_secret():
    secret = "postgresql://reader:super-secret-password@db.example:5432/analytics"
    lease = CredentialLease(database_id=uuid4(), dialect="postgres", secret_uri_or_payload=secret)
    rendered = repr(lease)
    assert "super-secret-password" not in rendered
    assert secret not in rendered
    assert "postgres" in rendered


def test_plan_hash_is_deterministic_and_version_scoped():
    h1 = make_plan_hash("SELECT 1", policy_version=1, schema_version=2)
    h2 = make_plan_hash("SELECT 1", policy_version=1, schema_version=2)
    h3 = make_plan_hash("SELECT 1", policy_version=2, schema_version=2)
    assert h1 == h2
    assert h1 != h3


def test_utf8_row_bytes_counts_multibyte_characters():
    assert utf8_row_bytes(["é"]) == 2
    assert utf8_row_bytes(["a", 12]) == 3


def test_registry_capabilities_and_protocol_conformance():
    caps = {c.dialect: c for c in list_capabilities()}
    assert {"postgres", "mysql", "mariadb", "sqlite", "duckdb", "snowflake", "bigquery", "clickhouse", "mongodb"} <= set(caps)
    assert caps["sqlite"].unavailable_reason is None
    assert caps["sqlite"].supports_file_import is True
    assert caps["mysql"].supports_binary_equality is True
    assert caps["mariadb"].supports_binary_equality is True
    assert caps["mongodb"].unavailable_reason == "requires_aggregation_policy_compiler"
    assert caps["duckdb"].unavailable_reason == "pending_pr22_backend_port"

    for dialect in ("sqlite", "postgres", "mysql", "mariadb"):
        adapter = get_adapter(dialect, allowed_hosts=frozenset({"127.0.0.1:5432"}))
        assert isinstance(adapter, DatabaseAdapter)

    with pytest.raises(AdapterConfigError):
        get_adapter("mongodb")


def test_mysql_ipv6_allowlist_normalization():
    normalized = _normalize_allowed_hosts(frozenset({"[::1]:3306", "127.0.0.1:3306"}))
    assert "::1:3306" in normalized
    assert "[::1]:3306" in normalized
    assert "127.0.0.1:3306" in normalized


def test_sqlite_csv_adapter_lifecycle_and_hardening():
    db_id = uuid4()
    csv_data = "name,salary,region\nAlice,120,APAC\nBob,,EMEA\nCara,80,APAC\n"
    lease = CredentialLease(database_id=db_id, dialect="sqlite", secret_uri_or_payload=csv_data, key_version="csv-v1")

    async def scenario():
        adapter = SqliteCsvAdapter()
        ok = await adapter.test_connection(lease)
        assert ok.ok is True
        assert ok.table_count == 1

        await adapter.connect(lease)
        assert await adapter.reflect_schema() == {
            "records": {"name": "TEXT", "salary": "TEXT", "region": "TEXT"}
        }
        assert await adapter.discover_foreign_keys() == []

        sql = 'SELECT "name", morphy_number("salary") AS sal FROM "records" WHERE "region" = \'APAC\' ORDER BY sal DESC'
        plan = CompiledPlan(database_id=db_id, dialect="sqlite", sql=sql, plan_hash=make_plan_hash(sql))
        await adapter.validate_plan(plan)

        res = await adapter.execute_readonly(plan, ExecutionLimits(max_rows=10, max_bytes=10_000))
        assert res.columns == ["name", "sal"]
        assert res.rows == [["Alice", 120.0], ["Cara", 80.0]]
        assert res.row_count == 2
        assert res.truncated is False
        assert res.bytes_read > 0

        # Preserves SQL NULL for empty CSV values.
        null_sql = 'SELECT "name", "salary" FROM "records" WHERE "name" = \'Bob\''
        null_res = await adapter.execute_readonly(
            CompiledPlan(database_id=db_id, dialect="sqlite", sql=null_sql, plan_hash=make_plan_hash(null_sql)),
            ExecutionLimits(),
        )
        assert null_res.rows == [["Bob", None]]

        # Truncation when max_rows is reached.
        trunc_sql = 'SELECT "name" FROM "records" ORDER BY "name"'
        trunc_res = await adapter.execute_readonly(
            CompiledPlan(database_id=db_id, dialect="sqlite", sql=trunc_sql, plan_hash=make_plan_hash(trunc_sql)),
            ExecutionLimits(max_rows=2),
        )
        assert trunc_res.row_count == 2
        assert trunc_res.truncated is True

        # Byte limit enforced using UTF-8 bytes.
        with pytest.raises(AdapterLimitExceeded):
            await adapter.execute_readonly(
                CompiledPlan(database_id=db_id, dialect="sqlite", sql=trunc_sql, plan_hash=make_plan_hash(trunc_sql)),
                ExecutionLimits(max_bytes=4),
            )

        # Authorizer denies writes and disallowed SQLite functions.
        for bad_sql in (
            "DELETE FROM records",
            "SELECT random() FROM records",
            "SELECT load_extension('evil')",
        ):
            bad_plan = CompiledPlan(database_id=db_id, dialect="sqlite", sql=bad_sql, plan_hash=make_plan_hash(bad_sql))
            with pytest.raises(AdapterPlanError):
                await adapter.validate_plan(bad_plan)

        # Pre-cancelled token short-circuits execution.
        token = SimpleCancellationToken()
        token.cancel()
        with pytest.raises(AdapterCancelled):
            await adapter.execute_readonly(plan, ExecutionLimits(), cancel=token)

        # Idempotent close.
        await adapter.close()
        await adapter.close()

    asyncio.run(scenario())


def test_postgres_and_mysql_reject_disallowed_hosts_without_leaking_credentials():
    db_id = uuid4()
    pg_secret = "postgresql://user:ultra-secret@untrusted.example:5432/db"
    my_secret = "mysql://user:ultra-secret@untrusted.example:3306/db"

    async def scenario():
        pg = PostgresAdapter(allowed_hosts=frozenset({"127.0.0.1:5432"}))
        pg_result = await pg.test_connection(
            CredentialLease(database_id=db_id, dialect="postgres", secret_uri_or_payload=pg_secret)
        )
        assert pg_result.ok is False
        assert pg_result.error_code == "SOURCE_CONFIG_INVALID"
        assert "ultra-secret" not in (pg_result.safe_hint or "")

        my = MySqlFamilyAdapter("mysql", allowed_hosts=frozenset({"127.0.0.1:3306"}))
        my_result = await my.test_connection(
            CredentialLease(database_id=db_id, dialect="mysql", secret_uri_or_payload=my_secret)
        )
        assert my_result.ok is False
        assert my_result.error_code in {"SOURCE_CONFIG_INVALID", "SOURCE_NOT_CONFIGURED"}
        assert "ultra-secret" not in (my_result.safe_hint or "")

    asyncio.run(scenario())
