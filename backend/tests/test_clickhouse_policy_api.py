"""Tests for ClickHouse policy compiler, staging API router, and registry catalog."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient
import httpx
import pytest

from app.engine import api
from app.engine.adapters import (
    AdapterConfigError,
    CredentialLease,
    get_adapter,
    list_capabilities,
)
from app.engine.adapters import clickhouse_api
from app.engine.adapters.clickhouse import ClickHouseAdapter
from app.engine.adapters.clickhouse_policy import (
    ClickHousePolicyError,
    build_clickhouse_contract,
    compile_clickhouse_query,
    hash_credential,
    policy_digest,
    verify_clickhouse_contract,
)
from app.engine.adapters.registry import connector_readiness_catalog
from app.engine.security import encrypt_uri


_SCHEMA = {
    "orders": {
        "order_id": "String",
        "region": "String",
        "amount": "Float64",
        "secret_note": "String",
    }
}
_POLICY = {
    "mode": "QUERY_ONLY",
    "table_columns": {"orders": ["order_id", "region", "amount"]},
    "row_rules": [{"table": "orders", "column": "region", "op": "eq", "value": "APAC"}],
}


def _make_app() -> FastAPI:
    app = FastAPI()
    app.include_router(clickhouse_api.router)
    return app


def test_compile_clickhouse_query_wraps_columns_and_row_rules():
    sql = compile_clickhouse_query(
        "SELECT order_id, SUM(amount) AS total FROM orders GROUP BY order_id",
        _SCHEMA,
        _POLICY,
        database_name="analytics",
        max_rows=50,
    )
    assert "analytics" in sql
    assert "orders" in sql
    assert "APAC" in sql
    assert "secret_note" not in sql
    assert "LIMIT 50" in sql


@pytest.mark.parametrize(
    "bad_sql",
    [
        "",
        "   ",
        "SELECT order_id FROM orders; DROP TABLE orders",
        "INSERT INTO orders VALUES ('1', 'APAC', 10, 'x')",
        "DELETE FROM orders WHERE order_id = '1'",
        "SELECT order_id FROM orders SETTINGS max_threads = 1",
        "SELECT order_id FROM orders FORMAT JSON",
        "SELECT order_id FROM system.tables",
        "SELECT order_id FROM information_schema.columns",
        "SELECT * FROM url('http://169.254.169.254/latest/meta-data', 'CSV')",
        "SELECT * FROM s3('https://bucket.s3.amazonaws.com/x.parquet')",
        "SELECT * FROM remote('10.0.0.1', 'db', 'tbl')",
        "SELECT sleep(5) FROM orders",
        "SELECT secret_note FROM orders",
        "SELECT order_id FROM other_table",
        "SELECT other_db.orders.order_id FROM other_db.orders",
        "WITH RECURSIVE r AS (SELECT 1 AS n UNION ALL SELECT n+1 FROM r) SELECT n FROM r",
        "SELECT version() FROM orders",
    ],
)
def test_compile_clickhouse_query_blocks_unsafe_sql(bad_sql):
    with pytest.raises(ClickHousePolicyError):
        compile_clickhouse_query(bad_sql, _SCHEMA, _POLICY, database_name="analytics")


def test_compile_clickhouse_query_blocks_view_only_and_bad_db():
    with pytest.raises(ClickHousePolicyError):
        compile_clickhouse_query(
            "SELECT order_id FROM orders",
            _SCHEMA,
            {**_POLICY, "mode": "VIEW_ONLY"},
            database_name="analytics",
        )
    for bad_db in ("system", "information_schema", "bad-db;x", ""):
        with pytest.raises(ClickHousePolicyError):
            compile_clickhouse_query(
                "SELECT order_id FROM orders",
                _SCHEMA,
                _POLICY,
                database_name=bad_db,
            )


def test_clickhouse_contract_roundtrip_and_tamper_checks():
    org_id, db_id = uuid4(), uuid4()
    lease = CredentialLease(
        database_id=db_id,
        dialect="clickhouse",
        secret_uri_or_payload="clickhouse://reader:pw@127.0.0.1:8123/analytics?sslmode=disable",
        source_schema="analytics",
    )
    compiled = compile_clickhouse_query(
        "SELECT order_id FROM orders", _SCHEMA, _POLICY, database_name="analytics"
    )
    with pytest.raises(ClickHousePolicyError):
        build_clickhouse_contract(
            org_id=org_id,
            lease=lease,
            database_name="analytics",
            compiled_sql=compiled,
            schema=_SCHEMA,
            policy=_POLICY,
            readonly_role_verified=False,
        )

    contract, plan = build_clickhouse_contract(
        org_id=org_id,
        lease=lease,
        database_name="analytics",
        compiled_sql=compiled,
        schema=_SCHEMA,
        policy=_POLICY,
        readonly_role_verified=True,
        max_rows=100,
        max_bytes=4096,
        statement_timeout_s=5.0,
    )
    verified = verify_clickhouse_contract(
        contract,
        org_id=org_id,
        lease=lease,
        database_name="analytics",
        schema=_SCHEMA,
        policy=_POLICY,
        readonly_role_verified=True,
    )
    assert verified.plan_hash == plan.plan_hash

    with pytest.raises(ClickHousePolicyError):
        verify_clickhouse_contract(
            contract,
            org_id=uuid4(),
            lease=lease,
            database_name="analytics",
            schema=_SCHEMA,
            policy=_POLICY,
            readonly_role_verified=True,
        )
    with pytest.raises(ClickHousePolicyError):
        verify_clickhouse_contract(
            contract,
            org_id=org_id,
            lease=lease,
            database_name="analytics",
            schema=_SCHEMA,
            policy={**_POLICY, "table_columns": {"orders": ["order_id"]}},
            readonly_role_verified=True,
        )
    with pytest.raises(ClickHousePolicyError):
        verify_clickhouse_contract(
            contract,
            org_id=org_id,
            lease=CredentialLease(
                database_id=db_id,
                dialect="clickhouse",
                secret_uri_or_payload="clickhouse://reader:rotated@127.0.0.1:8123/analytics?sslmode=disable",
                source_schema="analytics",
            ),
            database_name="analytics",
            schema=_SCHEMA,
            policy=_POLICY,
            readonly_role_verified=True,
        )


def test_clickhouse_api_default_off_and_vercel_blocked(monkeypatch):
    app = _make_app()
    monkeypatch.delenv("MORPHY_CLICKHOUSE_STAGING", raising=False)
    monkeypatch.delenv("VERCEL", raising=False)
    with TestClient(app) as client:
        assert client.get("/api/v2/connectors/clickhouse/health").status_code == 503
        assert (
            client.post(
                "/api/v2/connectors/clickhouse/query",
                json={"org_id": str(uuid4()), "database_id": str(uuid4()), "sql": "SELECT 1"},
            ).status_code
            == 503
        )

    monkeypatch.setenv("MORPHY_CLICKHOUSE_STAGING", "1")
    monkeypatch.setenv("VERCEL", "1")
    with TestClient(app) as client:
        assert client.get("/api/v2/connectors/clickhouse/health").status_code == 503

    monkeypatch.delenv("VERCEL", raising=False)
    with TestClient(app) as client:
        resp = client.get("/api/v2/connectors/clickhouse/health")
        assert resp.status_code == 200
        assert resp.json()["production_ready"] is False
        assert resp.headers["cache-control"] == "private, no-store"
        assert resp.headers["x-content-type-options"] == "nosniff"


def _fake_control_factory(rows_by_call: list[tuple[str, dict, bytes | None]]):
    idx = {"n": 0}

    class _FakeTx:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

    class _FakeConn:
        def transaction(self):
            return _FakeTx()

        async def fetchval(self, sql, *args):
            if "effective_permission" in sql:
                current = rows_by_call[min(idx["n"], len(rows_by_call) - 1)]
                idx["n"] += 1
                return json.dumps(current[1])
            return args[0] if args else None

        async def fetchrow(self, sql, *args):
            current = rows_by_call[min(idx["n"], len(rows_by_call) - 1)]
            return {
                "org_id": args[1],
                "dialect": current[0],
                "encrypted_credential": current[2],
                "key_version": "aesgcm-v1",
            }

        async def execute(self, sql, *args):
            return None

        async def close(self):
            return None

    async def _connect(_config):
        return _FakeConn()

    return _connect


def test_clickhouse_api_query_schema_readonly_and_revocation(monkeypatch):
    monkeypatch.setenv("MORPHY_CLICKHOUSE_STAGING", "1")
    monkeypatch.delenv("VERCEL", raising=False)
    org_id, db_id, actor_id = uuid4(), uuid4(), uuid4()
    key = b"k" * 32
    uri = "clickhouse://reader:topsecretpw@127.0.0.1:8123/analytics?sslmode=disable"
    enc = encrypt_uri(uri, key, db_id)
    cfg = SimpleNamespace(
        control_dsn="postgresql://unused",
        encryption_key=key,
        target_hosts=frozenset({"127.0.0.1:8123"}),
    )

    readonly_val = {"v": "1"}

    def _ch_handler(request: httpx.Request) -> httpx.Response:
        body = request.content.decode("utf-8")
        if "SELECT 1" in body:
            return httpx.Response(200, text="1\n")
        if "system.settings" in body:
            return httpx.Response(200, text=f"{readonly_val['v']}\n")
        if "system.columns" in body:
            lines = "\n".join(
                [
                    '["orders","order_id","String"]',
                    '["orders","region","String"]',
                    '["orders","amount","Float64"]',
                    '["orders","secret_note","String"]',
                ]
            )
            return httpx.Response(200, text=lines)
        assert "APAC" in body
        assert "secret_note" not in body
        return httpx.Response(
            200,
            text='["order_id","amount"]\n["String","Float64"]\n["ord-1",42.5]\n',
        )

    def _patched_client(self, target, timeout_s=10.0):
        return httpx.AsyncClient(
            transport=httpx.MockTransport(_ch_handler),
            follow_redirects=False,
            trust_env=False,
        )

    app = _make_app()
    app.dependency_overrides[api.identity] = lambda: actor_id
    app.dependency_overrides[api.settings] = lambda: cfg
    monkeypatch.setattr(ClickHouseAdapter, "_new_client", _patched_client)
    monkeypatch.setattr(
        api, "control", _fake_control_factory([("clickhouse", _POLICY, enc), ("clickhouse", _POLICY, enc)])
    )

    with TestClient(app) as client:
        # Happy-path query
        resp = client.post(
            "/api/v2/connectors/clickhouse/query",
            json={
                "org_id": str(org_id),
                "database_id": str(db_id),
                "sql": "SELECT order_id, amount FROM orders",
                "max_rows": 10,
                "max_bytes": 4096,
                "statement_timeout_s": 5.0,
            },
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["columns"] == ["order_id", "amount"]
        assert data["rows"] == [["ord-1", 42.5]]
        assert data["policy_version"] == policy_digest(_POLICY)
        assert "topsecretpw" not in resp.text

        # Schema filters out unauthorized secret_note column
        monkeypatch.setattr(api, "control", _fake_control_factory([("clickhouse", _POLICY, enc)]))
        sresp = client.get(
            f"/api/v2/connectors/clickhouse/databases/{db_id}/schema",
            params={"org_id": str(org_id)},
        )
        assert sresp.status_code == 200
        assert "secret_note" not in sresp.json()["schema"]["orders"]

        # Non-readonly role rejected fail-closed with 403
        readonly_val["v"] = "0"
        monkeypatch.setattr(api, "control", _fake_control_factory([("clickhouse", _POLICY, enc)]))
        rresp = client.post(
            "/api/v2/connectors/clickhouse/query",
            json={
                "org_id": str(org_id),
                "database_id": str(db_id),
                "sql": "SELECT order_id FROM orders",
            },
        )
        assert rresp.status_code == 403

        # Concurrent policy change during execution triggers 409
        readonly_val["v"] = "1"
        changed_policy = {**_POLICY, "table_columns": {"orders": ["order_id"]}}
        monkeypatch.setattr(
            api,
            "control",
            _fake_control_factory([("clickhouse", _POLICY, enc), ("clickhouse", changed_policy, enc)]),
        )
        cresp = client.post(
            "/api/v2/connectors/clickhouse/query",
            json={
                "org_id": str(org_id),
                "database_id": str(db_id),
                "sql": "SELECT order_id, amount FROM orders",
            },
        )
        assert cresp.status_code == 409

        # Unsafe SQL rejected with 422 without leaking credentials
        monkeypatch.setattr(api, "control", _fake_control_factory([("clickhouse", _POLICY, enc)]))
        uresp = client.post(
            "/api/v2/connectors/clickhouse/query",
            json={
                "org_id": str(org_id),
                "database_id": str(db_id),
                "sql": "SELECT * FROM url('http://169.254.169.254/', 'CSV')",
            },
        )
        assert uresp.status_code == 422
        assert "topsecretpw" not in uresp.text


def test_registry_staging_gate_and_readiness_catalog(monkeypatch):
    monkeypatch.delenv("MORPHY_CLICKHOUSE_STAGING", raising=False)
    monkeypatch.delenv("MORPHY_MONGODB_STAGING", raising=False)
    monkeypatch.delenv("VERCEL", raising=False)

    # Default registry stays fail-closed even if staging_dialects passed without env flag.
    with pytest.raises(AdapterConfigError):
        get_adapter("clickhouse", allowed_hosts=frozenset({"127.0.0.1:8123"}))
    with pytest.raises(AdapterConfigError):
        get_adapter(
            "clickhouse",
            allowed_hosts=frozenset({"127.0.0.1:8123"}),
            staging_dialects=frozenset({"clickhouse"}),
        )

    # Env flag alone without staging_dialects also stays fail-closed.
    monkeypatch.setenv("MORPHY_CLICKHOUSE_STAGING", "1")
    with pytest.raises(AdapterConfigError):
        get_adapter("clickhouse", allowed_hosts=frozenset({"127.0.0.1:8123"}))

    # Both required; Vercel still blocks.
    monkeypatch.setenv("VERCEL", "1")
    with pytest.raises(AdapterConfigError):
        get_adapter(
            "clickhouse",
            allowed_hosts=frozenset({"127.0.0.1:8123"}),
            staging_dialects=frozenset({"clickhouse"}),
        )
    monkeypatch.delenv("VERCEL", raising=False)
    ch = get_adapter(
        "clickhouse",
        allowed_hosts=frozenset({"127.0.0.1:8123"}),
        staging_dialects=frozenset({"clickhouse"}),
    )
    assert isinstance(ch, ClickHouseAdapter)
    caps = {
        c.dialect: c
        for c in list_capabilities(
            allowed_hosts=frozenset({"127.0.0.1:8123"}),
            staging_dialects=frozenset({"clickhouse"}),
        )
    }
    assert caps["clickhouse"].unavailable_reason is None
    # Snowflake & BigQuery stay blocked even if passed in staging_dialects.
    with pytest.raises(AdapterConfigError):
        get_adapter("snowflake", staging_dialects=frozenset({"snowflake"}))
    with pytest.raises(AdapterConfigError):
        get_adapter("bigquery", staging_dialects=frozenset({"bigquery"}))

    # Truthful 11-connector readiness catalog.
    catalog = {entry.dialect: entry for entry in connector_readiness_catalog()}
    assert set(catalog.keys()) == {
        "postgres",
        "mysql",
        "mariadb",
        "sqlite",
        "csv",
        "parquet",
        "duckdb",
        "clickhouse",
        "mongodb",
        "snowflake",
        "bigquery",
    }
    for d in ("clickhouse", "mongodb", "snowflake", "bigquery"):
        assert catalog[d].status != "fully_tested"
        assert catalog[d].registry_available is False
    assert catalog["snowflake"].unavailable_reason == "externally_blocked_unverified_sandbox"
    assert catalog["bigquery"].unavailable_reason == "externally_blocked_unverified_sandbox"
    assert hash_credential("x") != hash_credential("y")
