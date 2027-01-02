"""Mocked unit tests for SnowflakeAdapter (externally blocked live sandbox)."""

from __future__ import annotations

import asyncio
import sys
import threading
import types
from uuid import uuid4

import pytest

from app.engine.adapters.base import (
    AdapterAuthError,
    AdapterCancelled,
    AdapterConfigError,
    AdapterLimitExceeded,
    AdapterNotConfigured,
    AdapterPlanError,
    AdapterTimeout,
    AdapterUnavailable,
    CredentialLease,
    DatabaseAdapter,
    ExecutionLimits,
    SimpleCancellationToken,
    create_compiled_plan,
)
from app.engine.adapters.snowflake import SnowflakeAdapter, _parse_snowflake_uri, _validate_snowflake_ast


_ALLOWED = frozenset({"*.snowflakecomputing.com"})
_URI = "snowflake://reader:supersecretpw@acct.us-east-1.snowflakecomputing.com/ANALYTICS/PUBLIC?warehouse=WH_RO&role=RO_ROLE"


class _FakeCursor:
    def __init__(self, conn):
        self.conn = conn
        self.description = [("ID", "FIXED"), ("NAME", "TEXT")]
        self.sfqid = "01b2c3d4-query-id"
        self._batches = []
        self._aborted = []
        self.closed = False

    def execute(self, sql, params=None, timeout=None):
        self.conn.executed.append((sql, params, timeout))
        if self.conn.exec_error is not None:
            raise self.conn.exec_error
        if "INFORMATION_SCHEMA.COLUMNS" in sql:
            self._batches = [list(self.conn.schema_rows)]
        elif "SYSTEM$CANCEL_QUERY" in sql:
            self.conn.cancelled_ids.append(params[0] if params else None)
            self._batches = []
        elif sql.strip() == "SELECT 1":
            self._batches = [[(1,)]]
        else:
            self._batches = list(self.conn.result_batches)

    def fetchone(self):
        return (1,)

    def fetchmany(self, _n):
        if self.conn.on_fetch is not None:
            self.conn.on_fetch()
        if not self._batches:
            return []
        return self._batches.pop(0)

    def abort_query(self, qid):
        if self.conn.abort_error is not None:
            raise self.conn.abort_error
        self.conn.aborted_ids.append(qid)
        return True

    def close(self):
        self.closed = True


class _FakeSnowflakeConn:
    def __init__(self):
        self.executed = []
        self.schema_rows = [("ORDERS", "ID", "NUMBER"), ("ORDERS", "NAME", "VARCHAR")]
        self.result_batches = [[(1, "alpha"), (2, "beta")]]
        self.aborted_ids = []
        self.cancelled_ids = []
        self.exec_error = None
        self.abort_error = None
        self.on_fetch = None
        self.closed = False

    def cursor(self):
        return _FakeCursor(self)

    def close(self):
        self.closed = True


def test_snowflake_capabilities_protocol_and_lazy_import(monkeypatch):
    adapter = SnowflakeAdapter(_ALLOWED)
    assert isinstance(adapter, DatabaseAdapter)
    caps = adapter.get_capabilities()
    assert caps.dialect == "snowflake"
    assert caps.supports_tls_verify_full is True
    assert caps.supports_cancellation is True
    assert caps.unavailable_reason == "externally_blocked_unverified_sandbox"

    # Without snowflake.connector installed, raises AdapterNotConfigured cleanly.
    monkeypatch.setitem(sys.modules, "snowflake", None)
    monkeypatch.setitem(sys.modules, "snowflake.connector", None)
    lease = CredentialLease(uuid4(), "snowflake", _URI, source_schema="PUBLIC")
    with pytest.raises(AdapterNotConfigured):
        asyncio.run(adapter.connect(lease))


def test_snowflake_uri_allowlist_tls_and_redaction():
    # Valid wildcard match and explicit match
    target = _parse_snowflake_uri(_URI, _ALLOWED)
    assert "supersecretpw" not in repr(target)
    assert target.account == "acct.us-east-1"
    _parse_snowflake_uri(_URI, frozenset({"acct.us-east-1.snowflakecomputing.com:443"}))

    bad_uris = [
        # Wrong scheme
        "https://reader:supersecretpw@acct.us-east-1.snowflakecomputing.com/DB/PUBLIC",
        # Disabled TLS / insecure overrides
        _URI + "&sslmode=disable",
        _URI + "&insecure_mode=true",
        _URI + "&ocsp_fail_open=true",
        # Host spoofing
        "snowflake://reader:supersecretpw@evil-snowflakecomputing.com/DB/PUBLIC",
        "snowflake://reader:supersecretpw@acct.snowflakecomputing.com.evil.com/DB/PUBLIC",
        "snowflake://reader:supersecretpw@untrusted.example.com/DB/PUBLIC",
        # Duplicate param / fragment / missing creds
        _URI + "&warehouse=WH2",
        _URI + "#frag",
        "snowflake://acct.us-east-1.snowflakecomputing.com/DB/PUBLIC",
        # System schema
        "snowflake://reader:supersecretpw@acct.us-east-1.snowflakecomputing.com/DB/INFORMATION_SCHEMA",
    ]
    for uri in bad_uris:
        with pytest.raises(AdapterConfigError) as exc:
            _parse_snowflake_uri(uri, _ALLOWED)
        assert "supersecretpw" not in str(exc.value)

    # Empty allowlist fails closed.
    with pytest.raises(AdapterConfigError):
        _parse_snowflake_uri(_URI, frozenset())


@pytest.mark.parametrize(
    "bad_sql",
    [
        "",
        "SELECT 1; SELECT 2",
        "INSERT INTO orders VALUES (1, 'x')",
        "UPDATE orders SET name = 'y'",
        "DELETE FROM orders",
        "DROP TABLE orders",
        "CREATE TABLE evil (id INT)",
        "ALTER TABLE orders ADD COLUMN x INT",
        "COPY INTO @my_stage FROM orders",
        "PUT file:///tmp/a.csv @my_stage",
        "GET @my_stage file:///tmp/out",
        "SELECT * FROM @my_stage/file.csv",
        "SELECT SYSTEM$CANCEL_QUERY('abc')",
        "SELECT SYSTEM$PIPE_STATUS('p')",
        "SELECT * FROM TABLE(FLATTEN(input => parse_json('[]')))",
        "SELECT * FROM INFORMATION_SCHEMA.TABLES",
        "SELECT * FROM SNOWFLAKE.ACCOUNT_USAGE.USERS",
        "WITH RECURSIVE r AS (SELECT 1 AS n UNION ALL SELECT n+1 FROM r) SELECT n FROM r",
    ],
)
def test_snowflake_ast_blocks_unsafe_queries(bad_sql):
    with pytest.raises(AdapterPlanError):
        _validate_snowflake_ast(bad_sql)


def test_snowflake_lifecycle_caps_timeout_cancel_and_error_redaction():
    captured_kwargs = {}
    conn = _FakeSnowflakeConn()

    def _factory(kwargs):
        captured_kwargs.update(kwargs)
        return conn

    adapter = SnowflakeAdapter(_ALLOWED, connector_factory=_factory)
    lease = CredentialLease(uuid4(), "snowflake", _URI, source_schema="PUBLIC")
    plan = create_compiled_plan(lease, "SELECT ID, NAME FROM ORDERS", sql_dialect="snowflake")

    async def scenario():
        await adapter.connect(lease)
        assert captured_kwargs["insecure_mode"] is False
        assert captured_kwargs["ocsp_fail_open"] is False
        assert captured_kwargs["validate_default_parameters"] is True
        assert captured_kwargs["protocol"] == "https"

        schema = await adapter.reflect_schema()
        assert schema == {"ORDERS": {"ID": "NUMBER", "NAME": "VARCHAR"}}
        assert await adapter.discover_foreign_keys() == []

        # Schema > 4096 columns raises AdapterConfigError
        conn.schema_rows = [("T", f"C{i}", "TEXT") for i in range(4097)]
        with pytest.raises(AdapterConfigError, match="4,096"):
            await adapter.reflect_schema()
        conn.schema_rows = [("ORDERS", "ID", "NUMBER")]

        # Cross-source plan rejected
        other_plan = create_compiled_plan(
            CredentialLease(uuid4(), "snowflake", _URI, source_schema="PUBLIC"),
            "SELECT ID FROM ORDERS",
            sql_dialect="snowflake",
        )
        with pytest.raises(AdapterPlanError):
            await adapter.validate_plan(other_plan)

        # Normal execution + server-side STATEMENT_TIMEOUT_IN_SECONDS
        res = await adapter.execute_readonly(
            plan, ExecutionLimits(max_rows=10, max_bytes=1000, statement_timeout_s=5.0)
        )
        assert res.rows == [[1, "alpha"], [2, "beta"]]
        assert res.truncated is False
        assert any("STATEMENT_TIMEOUT_IN_SECONDS" in s for s, _, _ in conn.executed)

        # Row truncation
        conn.result_batches = [[(1, "a"), (2, "b"), (3, "c")]]
        trunc = await adapter.execute_readonly(plan, ExecutionLimits(max_rows=2, max_bytes=1000))
        assert trunc.row_count == 2
        assert trunc.truncated is True

        # Multibyte UTF-8 byte cap
        conn.result_batches = [[(1, "日本語テスト")]]
        with pytest.raises(AdapterLimitExceeded):
            await adapter.execute_readonly(plan, ExecutionLimits(max_rows=10, max_bytes=10))

        # Cancellation via token invokes abort_query and cleans up callback
        token = SimpleCancellationToken()
        conn.result_batches = [[(1, "a")], [(2, "b")]]
        conn.on_fetch = token.cancel
        with pytest.raises(AdapterCancelled):
            await adapter.execute_readonly(plan, ExecutionLimits(), cancel=token)
        assert token.callback_count == 0
        assert "01b2c3d4-query-id" in conn.aborted_ids
        conn.on_fetch = None

        # cancel_query falls back to SYSTEM$CANCEL_QUERY when abort_query raises
        conn.abort_error = RuntimeError("abort unsupported")
        await adapter.cancel_query("fallback-qid")
        assert "fallback-qid" in conn.cancelled_ids
        conn.abort_error = None

        # Normalized redacted errors
        class _AuthErr(Exception):
            errno = 250001

        conn.exec_error = _AuthErr("bad supersecretpw details")
        conn.result_batches = []
        with pytest.raises(AdapterAuthError) as exc:
            await adapter.execute_readonly(plan, ExecutionLimits())
        assert "supersecretpw" not in str(exc.value)

        class _TimeoutErr(Exception):
            errno = 604

        conn.exec_error = _TimeoutErr("timed out supersecretpw")
        with pytest.raises(AdapterTimeout) as exc:
            await adapter.execute_readonly(plan, ExecutionLimits())
        assert "supersecretpw" not in str(exc.value)

        conn.exec_error = RuntimeError("boom supersecretpw")
        with pytest.raises(AdapterUnavailable) as exc:
            await adapter.execute_readonly(plan, ExecutionLimits())
        assert "supersecretpw" not in str(exc.value)

        await adapter.close()
        assert conn.closed is True

    asyncio.run(scenario())


def test_snowflake_test_connection_redacts_secret():
    adapter = SnowflakeAdapter(_ALLOWED)
    bad = CredentialLease(
        uuid4(),
        "snowflake",
        "snowflake://u:supersecretpw@evil.example.com/DB/PUBLIC",
    )
    result = asyncio.run(adapter.test_connection(bad))
    assert result.ok is False
    assert result.error_code == "SOURCE_CONFIG_INVALID"
    assert "supersecretpw" not in (result.safe_hint or "")
