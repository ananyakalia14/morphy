"""Integration and security tests for the read-only DuckDbAdapter."""

import asyncio
import threading
from uuid import uuid4

import pytest
from sqlglot.errors import OptimizeError

duckdb = pytest.importorskip("duckdb")

from app.engine.adapters import (
    AdapterCancelled,
    AdapterConfigError,
    AdapterLimitExceeded,
    AdapterPlanError,
    CredentialLease,
    DatabaseAdapter,
    DuckDbAdapter,
    ExecutionLimits,
    SimpleCancellationToken,
    create_compiled_plan,
    get_adapter,
    list_capabilities,
    resolve_snapshot_path,
)
from app.engine.security import compile_query


def _create_fixture_db(path):
    conn = duckdb.connect(str(path))
    try:
        conn.execute(
            "CREATE TABLE customers (id INTEGER PRIMARY KEY, name VARCHAR, region VARCHAR, email VARCHAR)"
        )
        conn.execute(
            "CREATE TABLE orders (id INTEGER PRIMARY KEY, customer_id INTEGER REFERENCES customers(id), amount DOUBLE, note VARCHAR)"
        )
        conn.execute(
            "INSERT INTO customers VALUES (1, 'Studio Koto', 'APAC', 'koto@example.test'), "
            "(2, 'Orbit EMEA', 'EMEA', 'orbit@example.test')"
        )
        conn.execute(
            "INSERT INTO orders VALUES (10, 1, 250.5, '日本語テスト'), (11, 2, 999.0, 'secret')"
        )
    finally:
        conn.close()


def test_duckdb_capabilities_and_protocol():
    adapter = get_adapter("duckdb")
    assert isinstance(adapter, DatabaseAdapter)
    caps = {c.dialect: c for c in list_capabilities()}
    assert caps["duckdb"].unavailable_reason is None
    assert caps["duckdb"].supports_cancellation is True
    assert caps["duckdb"].supports_pooling is False
    assert caps["duckdb"].supports_remote_uri is False


def test_duckdb_path_traversal_and_cross_source_isolation(tmp_path):
    source_a, source_b = uuid4(), uuid4()
    dir_a = tmp_path / str(source_a)
    dir_b = tmp_path / str(source_b)
    dir_a.mkdir()
    dir_b.mkdir()
    _create_fixture_db(dir_a / "sales.duckdb")
    _create_fixture_db(dir_b / "other.duckdb")

    # Valid path resolves strictly inside source folder.
    resolved = resolve_snapshot_path("duckdb:///sales.duckdb", source_a, root_dir=str(tmp_path))
    assert resolved == (dir_a / "sales.duckdb").resolve()

    # Traversal, absolute paths, bad extensions, and cross-source names rejected.
    for bad_uri in (
        "duckdb:///../secret.duckdb",
        f"duckdb:///{source_b}/other.duckdb",
        "duckdb:///sales.sqlite",
        "duckdb:///sub/sales.duckdb",
        "file:///etc/passwd",
        "duckdb:///other.duckdb",
    ):
        with pytest.raises(AdapterConfigError):
            resolve_snapshot_path(bad_uri, source_a, root_dir=str(tmp_path))


def test_duckdb_rejects_persistent_macros(tmp_path):
    source = uuid4()
    sdir = tmp_path / str(source)
    sdir.mkdir()
    db_path = sdir / "macro.duckdb"
    conn = duckdb.connect(str(db_path))
    try:
        conn.execute("CREATE TABLE t (id INTEGER)")
        conn.execute("CREATE MACRO bad_macro(x) AS x + 1")
    finally:
        conn.close()

    lease = CredentialLease(database_id=source, dialect="duckdb", secret_uri_or_payload="duckdb:///macro.duckdb")

    async def scenario():
        adapter = DuckDbAdapter(root_dir=str(tmp_path))
        await adapter.connect(lease)
        try:
            with pytest.raises(AdapterConfigError, match="macro"):
                await adapter.reflect_schema()
        finally:
            await adapter.close()

    asyncio.run(scenario())


def test_duckdb_lifecycle_policy_isolation_limits_and_external_access_disabled(tmp_path):
    source_a, source_b = uuid4(), uuid4()
    dir_a, dir_b = tmp_path / str(source_a), tmp_path / str(source_b)
    dir_a.mkdir()
    dir_b.mkdir()
    _create_fixture_db(dir_a / "sales.duckdb")
    _create_fixture_db(dir_b / "sales.duckdb")
    secret_csv = tmp_path / "forbidden.csv"
    secret_csv.write_text("x\n1\n", encoding="utf-8")

    lease_a = CredentialLease(database_id=source_a, dialect="duckdb", secret_uri_or_payload="duckdb:///sales.duckdb")
    lease_b = CredentialLease(database_id=source_b, dialect="duckdb", secret_uri_or_payload="duckdb:///sales.duckdb")

    async def scenario():
        adapter = DuckDbAdapter(root_dir=str(tmp_path))
        ok = await adapter.test_connection(lease_a)
        assert ok.ok is True
        assert ok.table_count == 2

        await adapter.connect(lease_a)
        schema = await adapter.reflect_schema()
        assert set(schema) == {"customers", "orders"}
        fks = await adapter.discover_foreign_keys()
        assert [(e.src_table, e.src_column, e.dst_table, e.dst_column) for e in fks] == [
            ("orders", "customer_id", "customers", "id")
        ]

        policy = {
            "mode": "QUERY_ONLY",
            "table_columns": {
                "customers": ["id", "name", "region"],
                "orders": ["id", "customer_id", "amount", "note"],
            },
            "row_rules": [{"table": "customers", "column": "region", "op": "eq", "value": "APAC"}],
        }
        sql = compile_query(
            "SELECT c.name, o.amount FROM orders o JOIN customers c ON o.customer_id = c.id",
            schema,
            policy,
            dialect="duckdb",
        )
        plan = create_compiled_plan(lease_a, sql, sql_dialect="duckdb", policy_version=1, schema_version=1)
        await adapter.validate_plan(plan)

        # Cross-source plan reuse rejected.
        foreign_plan = create_compiled_plan(lease_b, sql, sql_dialect="duckdb")
        with pytest.raises(AdapterPlanError):
            await adapter.validate_plan(foreign_plan)
        with pytest.raises(AdapterPlanError):
            await adapter.execute_readonly(foreign_plan, ExecutionLimits())

        token = SimpleCancellationToken()
        res = await adapter.execute_readonly(plan, ExecutionLimits(), cancel=token)
        assert res.rows == [["Studio Koto", 250.5]]
        assert res.truncated is False
        assert token.callback_count == 0

        # Unauthorized column denied by compiler.
        with pytest.raises((PermissionError, OptimizeError)):
            compile_query("SELECT email FROM customers", schema, policy, dialect="duckdb")

        # External file access, extension install, and writes disabled by DuckDB config.
        for bad_sql in (
            f"SELECT * FROM read_csv('{secret_csv.as_posix()}')",
            "INSTALL httpfs",
            "DELETE FROM orders",
        ):
            bad_plan = create_compiled_plan(lease_a, bad_sql, sql_dialect="duckdb")
            with pytest.raises(AdapterPlanError):
                await adapter.validate_plan(bad_plan)

        # Multibyte UTF-8 byte cap enforced.
        mb_sql = 'SELECT "note" FROM "orders" WHERE "id" = 10'
        mb_plan = create_compiled_plan(lease_a, mb_sql, sql_dialect="duckdb")
        with pytest.raises(AdapterLimitExceeded):
            await adapter.execute_readonly(mb_plan, ExecutionLimits(max_bytes=10))

        # max_rows truncation enforced.
        all_sql = 'SELECT "id" FROM "orders" ORDER BY "id"'
        all_plan = create_compiled_plan(lease_a, all_sql, sql_dialect="duckdb")
        trunc_res = await adapter.execute_readonly(all_plan, ExecutionLimits(max_rows=1))
        assert trunc_res.row_count == 1
        assert trunc_res.truncated is True

        await adapter.close()
        await adapter.close()

    asyncio.run(scenario())


def test_duckdb_mid_query_active_cancellation(tmp_path):
    source = uuid4()
    sdir = tmp_path / str(source)
    sdir.mkdir()
    db_path = sdir / "big.duckdb"
    conn = duckdb.connect(str(db_path))
    try:
        conn.execute("CREATE TABLE nums AS SELECT range AS n FROM range(2000)")
    finally:
        conn.close()

    lease = CredentialLease(database_id=source, dialect="duckdb", secret_uri_or_payload="duckdb:///big.duckdb")
    heavy_sql = "SELECT COUNT(*) FROM nums a CROSS JOIN nums b CROSS JOIN nums c"
    plan = create_compiled_plan(lease, heavy_sql, sql_dialect="duckdb")

    async def scenario():
        adapter = DuckDbAdapter(root_dir=str(tmp_path))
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
