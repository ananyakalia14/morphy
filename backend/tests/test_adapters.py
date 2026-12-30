"""Unit tests for the hardened DatabaseAdapter contract and core wrappers."""

import asyncio
from dataclasses import replace
import math
import threading
from uuid import uuid4

import pytest
from sqlglot.errors import OptimizeError

from app.engine.adapters import (
    AdapterCancelled,
    AdapterConfigError,
    AdapterLimitExceeded,
    AdapterPlanError,
    CredentialLease,
    DatabaseAdapter,
    ExecutionLimits,
    MySqlFamilyAdapter,
    PostgresAdapter,
    SimpleCancellationToken,
    SqliteCsvAdapter,
    create_compiled_plan,
    get_adapter,
    list_capabilities,
    make_plan_hash,
    normalize_allowed_hosts,
    utf8_row_bytes,
    verify_plan_binding,
)
from app.engine.security import compile_query


def test_credential_lease_repr_redacts_secret():
    secret = "postgresql://reader:super-secret-password@db.example:5432/analytics"
    lease = CredentialLease(database_id=uuid4(), dialect="postgres", secret_uri_or_payload=secret)
    rendered = repr(lease)
    assert "super-secret-password" not in rendered
    assert secret not in rendered
    assert "postgres" in rendered


def test_plan_hash_and_binding_checks():
    db_a, db_b = uuid4(), uuid4()
    lease_a = CredentialLease(database_id=db_a, dialect="sqlite", secret_uri_or_payload="x\n1\n", key_version="csv-v1")
    lease_a2 = CredentialLease(database_id=db_a, dialect="sqlite", secret_uri_or_payload="x\n2\n", key_version="csv-v1")
    lease_b = CredentialLease(database_id=db_b, dialect="sqlite", secret_uri_or_payload="x\n1\n", key_version="csv-v1")
    lease_schema = CredentialLease(
        database_id=db_a, dialect="mysql", secret_uri_or_payload="mysql://u:p@h/app", source_schema="app"
    )

    plan = create_compiled_plan(lease_a, "SELECT x FROM records", sql_dialect="sqlite", policy_version=1, schema_version=3)
    verify_plan_binding(plan, lease_a, expected_sql_dialect="sqlite")

    # Different database_id rejected.
    with pytest.raises(AdapterPlanError):
        verify_plan_binding(plan, lease_b, expected_sql_dialect="sqlite")

    # Rotated/different lease payload rejected.
    with pytest.raises(AdapterPlanError):
        verify_plan_binding(plan, lease_a2, expected_sql_dialect="sqlite")

    # Dialect mismatch rejected.
    with pytest.raises(AdapterPlanError):
        verify_plan_binding(plan, lease_a, expected_sql_dialect="postgres")

    # Source schema mismatch rejected.
    mysql_plan = create_compiled_plan(lease_schema, "SELECT 1", sql_dialect="mysql")
    with pytest.raises(AdapterPlanError):
        verify_plan_binding(
            mysql_plan,
            replace(lease_schema, source_schema="other_db"),
            expected_sql_dialect="mysql",
        )

    # Tampered SQL or policy_version rejected via hash check.
    with pytest.raises(AdapterPlanError):
        verify_plan_binding(replace(plan, sql="SELECT 1"), lease_a, expected_sql_dialect="sqlite")
    with pytest.raises(AdapterPlanError):
        verify_plan_binding(replace(plan, policy_version=2), lease_a, expected_sql_dialect="sqlite")

    h1 = make_plan_hash("SELECT 1", database_id=db_a, dialect="postgres", policy_version=1, schema_version=1)
    h2 = make_plan_hash("SELECT 1", database_id=db_b, dialect="postgres", policy_version=1, schema_version=1)
    assert h1 != h2


@pytest.mark.parametrize(
    "kwargs",
    [
        {"max_rows": 0},
        {"max_rows": -5},
        {"max_rows": 1001},
        {"max_rows": True},
        {"max_bytes": 0},
        {"max_bytes": -1},
        {"max_bytes": 2_000_001},
        {"statement_timeout_s": 0},
        {"statement_timeout_s": -1.0},
        {"statement_timeout_s": math.nan},
        {"statement_timeout_s": math.inf},
        {"statement_timeout_s": 61.0},
        {"lock_timeout_s": 0},
        {"lock_timeout_s": math.nan},
        {"lock_timeout_s": 11.0},
        {"batch_size": 0},
        {"batch_size": 501},
        {"batch_size": False},
    ],
)
def test_execution_limits_rejects_invalid_values(kwargs):
    with pytest.raises(AdapterConfigError):
        ExecutionLimits(**kwargs)


def test_utf8_row_bytes_counts_multibyte_characters():
    assert utf8_row_bytes(["é"]) == 2
    assert utf8_row_bytes(["日本語"]) == 9
    assert utf8_row_bytes(["🚀"]) == 4


def test_registry_capabilities_truthful_and_protocol_conformance():
    caps = {c.dialect: c for c in list_capabilities()}
    assert {
        "postgres",
        "mysql",
        "mariadb",
        "sqlite",
        "duckdb",
        "snowflake",
        "bigquery",
        "clickhouse",
        "mongodb",
    } <= set(caps)

    # No adapter advertises pooling until pooling is actually implemented.
    for cap in caps.values():
        assert cap.supports_pooling is False

    # Unimplemented planned adapters must not advertise cancellation.
    for dialect in ("duckdb", "snowflake", "bigquery", "clickhouse", "mongodb"):
        assert caps[dialect].unavailable_reason is not None
        assert caps[dialect].supports_cancellation is False

    assert caps["mongodb"].unavailable_reason == "requires_typed_api_and_worker_integration"
    assert caps["mysql"].supports_binary_equality is True
    assert caps["mariadb"].supports_binary_equality is True

    for dialect in ("sqlite", "postgres", "mysql", "mariadb"):
        adapter = get_adapter(dialect, allowed_hosts=frozenset({"127.0.0.1:5432"}))
        assert isinstance(adapter, DatabaseAdapter)

    with pytest.raises(AdapterConfigError):
        get_adapter("mongodb")


def test_ipv6_allowlist_normalization():
    normalized = normalize_allowed_hosts(frozenset({"[::1]:3306", "127.0.0.1:3306"}))
    assert "::1:3306" in normalized
    assert "[::1]:3306" in normalized
    assert "127.0.0.1:3306" in normalized


def test_sqlite_csv_adapter_lifecycle_policy_multibyte_and_callbacks():
    db_id = uuid4()
    other_id = uuid4()
    csv_data = (
        "code,name,salary,region,note\n"
        "00123,Alice,120.5,APAC,日本語テスト\n"
        "00456,Bob,,EMEA,ok\n"
        "00789,Cara,bad,APAC,🚀\n"
    )
    lease = CredentialLease(database_id=db_id, dialect="sqlite", secret_uri_or_payload=csv_data, key_version="csv-v1")
    other_lease = CredentialLease(database_id=other_id, dialect="sqlite", secret_uri_or_payload=csv_data, key_version="csv-v1")

    async def scenario():
        adapter = SqliteCsvAdapter()
        ok = await adapter.test_connection(lease)
        assert ok.ok is True
        assert ok.table_count == 1

        await adapter.connect(lease)
        schema = await adapter.reflect_schema()
        assert schema == {
            "records": {
                "code": "TEXT",
                "name": "TEXT",
                "salary": "TEXT",
                "region": "TEXT",
                "note": "TEXT",
            }
        }
        assert await adapter.discover_foreign_keys() == []

        # Real security.compile_query() policy with row rule and column allowlist.
        policy = {
            "mode": "QUERY_ONLY",
            "table_columns": {"records": ["code", "name", "salary", "region"]},
            "row_rules": [{"table": "records", "column": "region", "op": "eq", "value": "APAC"}],
        }
        compiled_sql = compile_query(
            'SELECT code, name, morphy_number(salary) AS sal FROM records ORDER BY code',
            schema,
            policy,
            dialect="sqlite",
        )
        plan = create_compiled_plan(lease, compiled_sql, sql_dialect="sqlite", policy_version=1, schema_version=1)
        await adapter.validate_plan(plan)

        # Cross-source plan reuse rejected on BOTH validate_plan and execute_readonly.
        foreign_plan = create_compiled_plan(other_lease, compiled_sql, sql_dialect="sqlite")
        with pytest.raises(AdapterPlanError):
            await adapter.validate_plan(foreign_plan)
        with pytest.raises(AdapterPlanError):
            await adapter.execute_readonly(foreign_plan, ExecutionLimits())

        # Preserves leading zeroes, numeric coercion, bad->NULL, and row filter.
        token = SimpleCancellationToken()
        res = await adapter.execute_readonly(plan, ExecutionLimits(), cancel=token)
        assert res.columns == ["code", "name", "sal"]
        assert res.rows == [["00123", "Alice", 120.5], ["00789", "Cara", None]]
        # Stale cancellation callback must be removed after execution completes.
        assert token.callback_count == 0

        # Unauthorized column/role blocked by security compiler before adapter execution.
        with pytest.raises((PermissionError, OptimizeError)):
            compile_query("SELECT note FROM records", schema, policy, dialect="sqlite")
        with pytest.raises(PermissionError):
            compile_query("SELECT name FROM records", schema, {**policy, "mode": "VIEW_ONLY"}, dialect="sqlite")

        # Multibyte UTF-8 serialized byte limit: len("日本語テスト") == 6 chars, 18 UTF-8 bytes.
        mb_sql = 'SELECT "note" FROM "records" WHERE "code" = \'00123\''
        mb_plan = create_compiled_plan(lease, mb_sql, sql_dialect="sqlite")
        with pytest.raises(AdapterLimitExceeded):
            await adapter.execute_readonly(mb_plan, ExecutionLimits(max_bytes=10))

        # Authorizer denies writes and disallowed SQLite functions.
        for bad_sql in (
            "DELETE FROM records",
            "SELECT random() FROM records",
            "SELECT load_extension('evil')",
        ):
            bad_plan = create_compiled_plan(lease, bad_sql, sql_dialect="sqlite")
            with pytest.raises(AdapterPlanError):
                await adapter.validate_plan(bad_plan)

        await adapter.close()
        await adapter.close()

    asyncio.run(scenario())


def test_sqlite_mid_query_active_cancellation():
    db_id = uuid4()
    rows_csv = "n\n" + "\n".join(str(i) for i in range(250)) + "\n"
    lease = CredentialLease(database_id=db_id, dialect="sqlite", secret_uri_or_payload=rows_csv, key_version="csv-v1")
    # Heavy 250^3 cartesian count that stays actively blocked in SQLite.
    heavy_sql = "SELECT COUNT(*) FROM records a CROSS JOIN records b CROSS JOIN records c"
    plan = create_compiled_plan(lease, heavy_sql, sql_dialect="sqlite")

    async def scenario():
        adapter = SqliteCsvAdapter()
        await adapter.connect(lease)
        token = SimpleCancellationToken()
        timer = threading.Timer(0.05, token.cancel)
        timer.start()
        try:
            with pytest.raises(AdapterCancelled):
                await adapter.execute_readonly(
                    plan, ExecutionLimits(statement_timeout_s=15.0), cancel=token
                )
            assert token.callback_count == 0
        finally:
            timer.cancel()
            await adapter.close()

    asyncio.run(scenario())


def test_postgres_and_mysql_tls_allowlist_and_redaction():
    db_id = uuid4()
    pg_secret = "postgresql://user:ultra-secret@untrusted.example:5432/db"
    pg_no_tls = "postgresql://user:ultra-secret@db.example:5432/db?sslmode=disable"
    my_secret = "mysql://user:ultra-secret@untrusted.example:3306/db"

    async def scenario():
        pg = PostgresAdapter(allowed_hosts=frozenset({"127.0.0.1:5432", "db.example:5432"}))
        pg_result = await pg.test_connection(
            CredentialLease(database_id=db_id, dialect="postgres", secret_uri_or_payload=pg_secret)
        )
        assert pg_result.ok is False
        assert pg_result.error_code == "SOURCE_CONFIG_INVALID"
        assert "ultra-secret" not in (pg_result.safe_hint or "")

        # Remote PostgreSQL with sslmode=disable must fail (TLS parity with MySQL).
        pg_tls_result = await pg.test_connection(
            CredentialLease(database_id=db_id, dialect="postgres", secret_uri_or_payload=pg_no_tls)
        )
        assert pg_tls_result.ok is False
        assert pg_tls_result.error_code == "SOURCE_CONFIG_INVALID"
        assert "ultra-secret" not in (pg_tls_result.safe_hint or "")

        my = MySqlFamilyAdapter("mysql", allowed_hosts=frozenset({"127.0.0.1:3306"}))
        my_result = await my.test_connection(
            CredentialLease(database_id=db_id, dialect="mysql", secret_uri_or_payload=my_secret)
        )
        assert my_result.ok is False
        assert my_result.error_code in {"SOURCE_CONFIG_INVALID", "SOURCE_NOT_CONFIGURED"}
        assert "ultra-secret" not in (my_result.safe_hint or "")

    asyncio.run(scenario())
