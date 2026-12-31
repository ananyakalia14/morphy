"""Unit, streaming-mock, and live ClickHouse 24.8 tests for ClickHouseAdapter (P5-02)."""

from __future__ import annotations

import asyncio
import json
import os
from uuid import uuid4

import httpx
import pytest

from app.engine.adapters import (
    AdapterAuthError,
    AdapterCancelled,
    AdapterConfigError,
    AdapterLimitExceeded,
    AdapterPlanError,
    AdapterUnavailable,
    CredentialLease,
    DatabaseAdapter,
    ExecutionLimits,
    SimpleCancellationToken,
    create_compiled_plan,
    get_adapter,
    list_capabilities,
)
from app.engine.adapters.clickhouse import ClickHouseAdapter


def _mock_transport(handler):
    return httpx.MockTransport(handler)


def _with_mock_client(adapter: ClickHouseAdapter, handler) -> None:
    adapter._client = httpx.AsyncClient(
        transport=_mock_transport(handler),
        follow_redirects=False,
        trust_env=False,
    )


def test_clickhouse_capabilities_and_protocol():
    adapter = ClickHouseAdapter(frozenset({"127.0.0.1:8123"}))
    assert isinstance(adapter, DatabaseAdapter)
    caps = {c.dialect: c for c in list_capabilities()}
    assert caps["clickhouse"].unavailable_reason == "requires_sql_api_policy_integration"
    with pytest.raises(AdapterConfigError):
        get_adapter("clickhouse", allowed_hosts=frozenset({"127.0.0.1:8123"}))
    assert caps["clickhouse"].supports_remote_uri is True
    assert caps["clickhouse"].supports_foreign_keys is False
    assert caps["clickhouse"].supports_cancellation is False
    assert adapter.get_capabilities().supports_cancellation is True
    assert caps["clickhouse"].supports_pooling is False
    assert caps["clickhouse"].supports_tls_verify_full is True


def test_clickhouse_uri_validation_tls_allowlist_and_redaction():
    allowed = frozenset({"127.0.0.1:8123", "[::1]:8123", "ch.example.com:8443"})
    adapter = ClickHouseAdapter(allowed)

    bad_uris = [
        # Missing allowlist / unlisted host
        "clickhouse://reader:secret@evil.example.com:8123/analytics",
        # Remote host cannot disable TLS
        "clickhouse://reader:secret@ch.example.com:8443/analytics?sslmode=disable",
        # clickhouses cannot disable TLS
        "clickhouses://reader:secret@127.0.0.1:8123/analytics?sslmode=disable",
        # Invalid query param
        "clickhouse://reader:secret@127.0.0.1:8123/analytics?sslmode=disable&readonly=0",
        # Duplicate sslmode
        "clickhouse://reader:secret@127.0.0.1:8123/analytics?sslmode=disable&sslmode=verify-full",
        # Fragment
        "clickhouse://reader:secret@127.0.0.1:8123/analytics?sslmode=disable#frag",
        # Invalid database identifier
        "clickhouse://reader:secret@127.0.0.1:8123/bad-db;drop?sslmode=disable",
        # Wrong scheme
        "http://reader:secret@127.0.0.1:8123/analytics",
    ]
    for uri in bad_uris:
        lease = CredentialLease(database_id=uuid4(), dialect="clickhouse", secret_uri_or_payload=uri)
        assert "secret" not in repr(lease)
        with pytest.raises(AdapterConfigError) as exc:
            asyncio.run(adapter.connect(lease))
        assert "secret" not in str(exc.value)


def test_clickhouse_ast_guardrails_and_cross_source_binding():
    allowed = frozenset({"127.0.0.1:8123"})
    adapter = ClickHouseAdapter(allowed)
    db1, db2 = uuid4(), uuid4()
    lease1 = CredentialLease(
        database_id=db1,
        dialect="clickhouse",
        secret_uri_or_payload="clickhouse://u:p@127.0.0.1:8123/analytics?sslmode=disable",
    )
    lease2 = CredentialLease(
        database_id=db2,
        dialect="clickhouse",
        secret_uri_or_payload="clickhouse://u:p@127.0.0.1:8123/analytics?sslmode=disable",
    )

    from app.engine.adapters.clickhouse import _parse_clickhouse_uri

    adapter._lease = lease1
    adapter._target = _parse_clickhouse_uri(lease1.secret_uri_or_payload, allowed)
    _with_mock_client(adapter, lambda req: httpx.Response(200, text="1\n"))

    # Cross-source binding rejected.
    plan_other = create_compiled_plan(lease2, "SELECT 1", sql_dialect="clickhouse")
    with pytest.raises(AdapterPlanError):
        asyncio.run(adapter.validate_plan(plan_other))

    bad_sqls = [
        "INSERT INTO orders VALUES (1, 2)",
        "DROP TABLE orders",
        "ALTER TABLE orders DELETE WHERE id = 1",
        "SYSTEM RELOAD DICTIONARY foo",
        "SELECT 1; SELECT 2",
        "SELECT * FROM url('http://169.254.169.254/latest/meta-data', 'CSV')",
        "SELECT * FROM s3('s3://bucket/key.parquet')",
        "SELECT * FROM file('/etc/passwd', 'LineAsString')",
        "SELECT * FROM remote('other-host', db, tbl)",
        "SELECT * FROM mysql('other-host:3306', 'db', 'tbl', 'u', 'p')",
        "SELECT * FROM system.users",
        "SELECT * FROM information_schema.tables",
        "SELECT 1 SETTINGS readonly = 0",
        "SELECT sleep(5)",
    ]
    for sql in bad_sqls:
        plan = create_compiled_plan(lease1, sql, sql_dialect="clickhouse")
        with pytest.raises(AdapterPlanError, match="."):
            asyncio.run(adapter.validate_plan(plan))

    asyncio.run(adapter.close())


def test_clickhouse_streaming_limits_nulls_errors_and_callback_cleanup():
    allowed = frozenset({"127.0.0.1:8123"})
    from app.engine.adapters.clickhouse import _parse_clickhouse_uri

    lease = CredentialLease(
        database_id=uuid4(),
        dialect="clickhouse",
        secret_uri_or_payload="clickhouse://reader:topsecret@127.0.0.1:8123/analytics?sslmode=disable",
    )
    target = _parse_clickhouse_uri(lease.secret_uri_or_payload, allowed)

    async def scenario():
        seen_headers: list[dict[str, str]] = []

        def handler(req: httpx.Request) -> httpx.Response:
            seen_headers.append(dict(req.headers))
            assert "topsecret" not in str(req.url)
            lines = [
                json.dumps(["id", "note"]),
                json.dumps(["UInt32", "Nullable(String)"]),
                json.dumps([1, "日本語"]),
                json.dumps([2, None]),
                json.dumps([3, "extra"]),
            ]
            return httpx.Response(200, text="\n".join(lines) + "\n")

        adapter = ClickHouseAdapter(allowed)
        adapter._lease = lease
        adapter._target = target
        _with_mock_client(adapter, handler)

        token = SimpleCancellationToken()
        plan = create_compiled_plan(lease, "SELECT id, note FROM orders", sql_dialect="clickhouse")

        # Truncation at max_rows=2 + callback cleaned up.
        res = await adapter.execute_readonly(
            plan, ExecutionLimits(max_rows=2, max_bytes=1024, statement_timeout_s=5.0), cancel=token
        )
        assert res.columns == ["id", "note"]
        assert res.column_types == ["UInt32", "Nullable(String)"]
        assert res.rows == [[1, "日本語"], [2, None]]
        assert res.row_count == 2
        assert res.truncated is True
        assert token.callback_count == 0
        assert seen_headers[0]["x-clickhouse-user"] == "reader"
        assert seen_headers[0]["x-clickhouse-key"] == "topsecret"
        assert seen_headers[0]["x-clickhouse-query-id"].startswith("morphy-")

        # Multibyte UTF-8 byte ceiling (日本語 = 9 bytes, "1" = 1 byte -> 10 bytes > 8).
        with pytest.raises(AdapterLimitExceeded):
            await adapter.execute_readonly(
                plan, ExecutionLimits(max_rows=10, max_bytes=8, statement_timeout_s=5.0)
            )

        # Error mappings.
        for code, exc_type in ((401, AdapterAuthError), (403, AdapterAuthError), (400, AdapterPlanError), (503, AdapterUnavailable)):
            _with_mock_client(adapter, lambda req, c=code: httpx.Response(c, text="sensitive body topsecret"))
            with pytest.raises(exc_type) as err:
                await adapter.execute_readonly(plan, ExecutionLimits())
            assert "topsecret" not in str(err.value)

        await adapter.close()

    asyncio.run(scenario())


def test_clickhouse_mid_query_active_cancellation():
    allowed = frozenset({"127.0.0.1:8123"})
    from app.engine.adapters.clickhouse import _parse_clickhouse_uri

    lease = CredentialLease(
        database_id=uuid4(),
        dialect="clickhouse",
        secret_uri_or_payload="clickhouse://reader:pw@127.0.0.1:8123/analytics?sslmode=disable",
    )
    target = _parse_clickhouse_uri(lease.secret_uri_or_payload, allowed)

    class _BlockingStream(httpx.AsyncByteStream):
        def __init__(self, started: asyncio.Event):
            self._started = started

        async def __aiter__(self):
            yield (json.dumps(["n"]) + "\n").encode()
            yield (json.dumps(["UInt64"]) + "\n").encode()
            self._started.set()
            await asyncio.sleep(30)

        async def aclose(self):
            pass

    async def scenario():
        started = asyncio.Event()
        adapter = ClickHouseAdapter(allowed)
        adapter._lease = lease
        adapter._target = target
        _with_mock_client(adapter, lambda req: httpx.Response(200, stream=_BlockingStream(started)))

        token = SimpleCancellationToken()
        plan = create_compiled_plan(lease, "SELECT number FROM numbers(1000000)", sql_dialect="clickhouse")
        task = asyncio.create_task(
            adapter.execute_readonly(plan, ExecutionLimits(statement_timeout_s=10.0), cancel=token)
        )
        await asyncio.wait_for(started.wait(), timeout=2.0)
        token.cancel()
        with pytest.raises(AdapterCancelled):
            await asyncio.wait_for(task, timeout=2.0)
        assert token.callback_count == 0
        await adapter.close()

    asyncio.run(scenario())


@pytest.mark.skipif(
    not os.getenv("MORPHY_ADAPTER_CLICKHOUSE_URI"),
    reason="Set MORPHY_ADAPTER_CLICKHOUSE_URI to run live ClickHouse 24.8 adapter tests.",
)
def test_clickhouse_live_integration():
    uri = os.environ["MORPHY_ADAPTER_CLICKHOUSE_URI"]
    from urllib.parse import urlsplit

    parts = urlsplit(uri)
    allowed = frozenset({f"{parts.hostname}:{parts.port or 8123}"})
    adapter = ClickHouseAdapter(allowed)
    lease = CredentialLease(database_id=uuid4(), dialect="clickhouse", secret_uri_or_payload=uri)

    async def scenario():
        probe = await adapter.test_connection(lease)
        assert probe.ok is True and probe.table_count == 2

        await adapter.connect(lease)
        try:
            schema = await adapter.reflect_schema()
            assert "customers" in schema and "orders" in schema
            assert "email" in schema["customers"]
            assert await adapter.discover_foreign_keys() == []

            # Multibyte UTF-8 + NULL preservation.
            plan = create_compiled_plan(
                lease,
                "SELECT id, amount, note FROM orders ORDER BY id",
                sql_dialect="clickhouse",
            )
            res = await adapter.execute_readonly(plan, ExecutionLimits(max_rows=10, max_bytes=4096))
            assert res.columns == ["id", "amount", "note"]
            assert res.rows == [[10, 250.5, "日本語テスト"], [11, 999.0, None]]
            assert res.truncated is False

            # Row truncation.
            trunc = await adapter.execute_readonly(plan, ExecutionLimits(max_rows=1, max_bytes=4096))
            assert trunc.row_count == 1 and trunc.truncated is True

            # Byte limit with multibyte UTF-8.
            with pytest.raises(AdapterLimitExceeded):
                await adapter.execute_readonly(plan, ExecutionLimits(max_rows=10, max_bytes=12))

            # Mid-query cancellation on heavy synthetic query (non-trivial filter avoids O(1) count shortcut).
            heavy = create_compiled_plan(
                lease,
                "SELECT count() FROM numbers(500000000) WHERE cityHash64(number) = 42",
                sql_dialect="clickhouse",
            )
            token = SimpleCancellationToken()
            task = asyncio.create_task(
                adapter.execute_readonly(heavy, ExecutionLimits(statement_timeout_s=15.0), cancel=token)
            )
            await asyncio.sleep(0.15)
            token.cancel()
            with pytest.raises(AdapterCancelled):
                await asyncio.wait_for(task, timeout=4.0)
            assert token.callback_count == 0
        finally:
            await adapter.close()

    asyncio.run(scenario())
