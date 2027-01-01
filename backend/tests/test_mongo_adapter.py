"""SSRF/URI, isolated driver, and live MongoDB 8.0 adversarial tests (P5-03)."""

from __future__ import annotations

import asyncio
import os
from urllib.parse import urlsplit
from uuid import uuid4

import pytest

from app.engine.adapters import (
    AdapterAuthError,
    AdapterConfigError,
    AdapterLimitExceeded,
    AdapterTimeout,
    AdapterUnavailable,
    CredentialLease,
    ExecutionLimits,
    get_adapter,
    list_capabilities,
)
from app.engine.adapters.mongodb import MongoDbAdapter, _parse_local_mongo_uri
from app.engine.mongo_policy import (
    MongoCollectionSchema,
    MongoEffectivePolicy,
    MongoSchemaSnapshot,
    compile_mongo_read,
)


def _snapshot() -> MongoSchemaSnapshot:
    return MongoSchemaSnapshot(
        database="morphy_fixture",
        collections={
            "orders": MongoCollectionSchema(
                name="orders",
                fields={
                    "_id": "string",
                    "order_id": "string",
                    "tenant_id": "string",
                    "region": "string",
                    "amount": "int",
                    "paid": "bool",
                    "seq": "long",
                    "secret_note": "string",
                },
            ),
            "payroll": MongoCollectionSchema(
                name="payroll",
                fields={"emp_id": "string", "tenant_id": "string", "salary": "int"},
            ),
        },
    )


def _policy(tenant: str) -> MongoEffectivePolicy:
    return MongoEffectivePolicy(
        mode="QUERY_ONLY",
        table_columns={"orders": ("order_id", "region", "amount", "paid", "seq")},
        row_rules=({"table": "orders", "column": "tenant_id", "op": "eq", "value": tenant},),
    )


def test_registry_keeps_mongodb_unavailable():
    caps = {c.dialect: c for c in list_capabilities()}
    assert caps["mongodb"].unavailable_reason == "requires_typed_api_and_worker_integration"
    with pytest.raises(AdapterConfigError):
        get_adapter("mongodb", allowed_hosts=frozenset({"127.0.0.1:27017"}))


def test_local_mongo_uri_ssrf_and_redaction():
    allowed = frozenset({"127.0.0.1:27017", "[::1]:27017"})
    bad_uris = [
        "mongodb+srv://reader:supersecret@cluster.example.com/morphy_fixture?directConnection=true",
        "mongodb://reader:supersecret@127.0.0.1:27017,127.0.0.1:27018/morphy_fixture?directConnection=true",
        "mongodb://reader:supersecret@10.0.0.5:27017/morphy_fixture?directConnection=true",  # non-loopback
        "mongodb://reader:supersecret@127.0.0.1:27017/morphy_fixture",  # missing directConnection=true
        "mongodb://reader:supersecret@127.0.0.1:27017/morphy_fixture?directConnection=false",
        "mongodb://reader:supersecret@127.0.0.1:27017/morphy_fixture?directConnection=true&tlsInsecure=true",
        "mongodb://reader:supersecret@127.0.0.1:27017/morphy_fixture?directConnection=true&replicaSet=rs0",
        "mongodb://reader:supersecret@127.0.0.1:27017/morphy_fixture?directConnection=true&authSource=otherdb",
        "mongodb://reader:supersecret@%2Ftmp%2Fmongodb.sock/morphy_fixture?directConnection=true",
        "mongodb://reader:supersecret@127.0.0.1:27018/morphy_fixture?directConnection=true",  # unlisted port
        "mongodb://reader:supersecret@127.0.0.1:27017/morphy_fixture?directConnection=true#frag",
        "mongodb://127.0.0.1:27017/morphy_fixture?directConnection=true",  # missing creds
    ]
    for uri in bad_uris:
        with pytest.raises(AdapterConfigError) as exc:
            _parse_local_mongo_uri(uri, allowed)
        assert "supersecret" not in str(exc.value)

    target = _parse_local_mongo_uri(
        "mongodb://reader:supersecret@127.0.0.1:27017/morphy_fixture?directConnection=true&authSource=morphy_fixture",
        allowed,
    )
    assert "supersecret" not in repr(target)


def test_fake_driver_cursor_cleanup_redaction_and_type_guards():
    allowed = frozenset({"127.0.0.1:27017"})
    uri = "mongodb://reader:supersecret@127.0.0.1:27017/morphy_fixture?directConnection=true"
    lease = CredentialLease(
        database_id=uuid4(), dialect="mongodb", secret_uri_or_payload=uri, source_schema="morphy_fixture"
    )
    snap = _snapshot()
    pol = _policy("tenant-a")
    plan = compile_mongo_read(
        {"collection": "orders", "operation": "list", "fields": ["order_id", "amount"]},
        lease=lease, snapshot=snap, policy=pol,
    )

    state = {"closed": 0, "docs": [], "error": None}

    class _FakeCursor:
        def __init__(self, docs, error=None):
            self._docs = docs
            self._error = error

        def __iter__(self):
            for d in self._docs:
                yield d
            if self._error is not None:
                raise self._error

        def close(self):
            state["closed"] += 1

    class _FakeCollection:
        def aggregate(self, pipeline, **kwargs):
            assert kwargs["allowDiskUse"] is False
            assert kwargs["collation"] == {"locale": "simple"}
            return _FakeCursor(state["docs"], state["error"])

    class _FakeAdmin:
        def command(self, name):
            assert name == "ping"
            return {"ok": 1}

    class _FakeClient:
        admin = _FakeAdmin()

        def __getitem__(self, db_name):
            return {"orders": _FakeCollection()}

        def close(self):
            pass

    async def scenario():
        adapter = MongoDbAdapter(allowed, client_factory=lambda target, ms: _FakeClient())
        await adapter.connect(lease)
        try:
            # Unexpected nested object rejected; no partial results; cursor closed.
            state["docs"] = [
                {"order_id": "A-1", "amount": 10},
                {"order_id": {"nested": "bad"}, "amount": 20},
            ]
            with pytest.raises(AdapterUnavailable):
                await adapter.execute_readonly(plan, ExecutionLimits(), snapshot=snap, policy=pol)
            assert state["closed"] == 1

            # Unexpected extra column rejected.
            state["docs"] = [{"order_id": "A-1", "amount": 10, "secret_note": "leak"}]
            with pytest.raises(AdapterUnavailable):
                await adapter.execute_readonly(plan, ExecutionLimits(), snapshot=snap, policy=pol)
            assert state["closed"] == 2

            # Redacted driver exceptions.
            class _FakeAuthErr(Exception):
                code = 13

            class _FakeTimeoutErr(Exception):
                code = 50

            state["docs"] = [{"order_id": "A-1", "amount": 10}]
            state["error"] = _FakeAuthErr("raw supersecret tenant-a secret_note")
            with pytest.raises(AdapterAuthError) as auth_exc:
                await adapter.execute_readonly(plan, ExecutionLimits(), snapshot=snap, policy=pol)
            assert "supersecret" not in str(auth_exc.value)
            assert "tenant-a" not in str(auth_exc.value)

            state["error"] = _FakeTimeoutErr("MaxTimeMS expired supersecret")
            with pytest.raises(AdapterTimeout) as to_exc:
                await adapter.execute_readonly(plan, ExecutionLimits(), snapshot=snap, policy=pol)
            assert "supersecret" not in str(to_exc.value)
        finally:
            await adapter.close()

    asyncio.run(scenario())


@pytest.mark.skipif(
    not os.getenv("MORPHY_ADAPTER_MONGODB_URI"),
    reason="Set MORPHY_ADAPTER_MONGODB_URI to run live MongoDB 8.0 acceptance tests.",
)
def test_mongodb_live_adversarial_acceptance():
    from pymongo import MongoClient
    from pymongo.errors import OperationFailure

    uri = os.environ["MORPHY_ADAPTER_MONGODB_URI"]
    parts = urlsplit(uri)
    allowed = frozenset({f"{parts.hostname}:{parts.port or 27017}"})
    snap = _snapshot()
    pol_a = _policy("tenant-a")
    pol_b = _policy("tenant-b")
    lease_a = CredentialLease(
        database_id=uuid4(), dialect="mongodb", secret_uri_or_payload=uri, source_schema="morphy_fixture"
    )
    lease_b = CredentialLease(
        database_id=uuid4(), dialect="mongodb", secret_uri_or_payload=uri, source_schema="morphy_fixture"
    )

    async def scenario():
        adapter_a = MongoDbAdapter(allowed)
        adapter_b = MongoDbAdapter(allowed)
        await adapter_a.connect(lease_a)
        await adapter_b.connect(lease_b)
        try:
            # 1) Ground-truth list for tenant-a (must exclude Tenant-A, tenant-b,
            #    arrays, objects, nulls, missing, string "100", float 25.5, int64 300!).
            plan_list = compile_mongo_read(
                {
                    "collection": "orders",
                    "operation": "list",
                    "fields": ["order_id", "amount"],
                    "sort": [{"field": "amount", "direction": "asc"}, {"field": "order_id", "direction": "asc"}],
                    "limit": 100,
                },
                lease=lease_a, snapshot=snap, policy=pol_a,
            )
            res_list = await adapter_a.execute_readonly(
                plan_list, ExecutionLimits(max_rows=100, max_bytes=4096), snapshot=snap, policy=pol_a
            )
            assert res_list.columns == ["order_id", "amount"]
            assert res_list.rows == [
                ["$tenant_id", 10],
                ["A-2", 25],
                ["ARR-REG", 40],
                ["NULL-REG", 40],
                ["OBJ-REG", 40],
                ["A-3", 50],
                ["A-1", 100],
            ]
            assert res_list.truncated is False

            # 2) Dollar-prefixed literal matches ONLY exact literal "$tenant_id".
            plan_lit = compile_mongo_read(
                {
                    "collection": "orders",
                    "operation": "list",
                    "fields": ["order_id", "amount"],
                    "filters": [{"field": "order_id", "op": "eq", "value": "$tenant_id"}],
                },
                lease=lease_a, snapshot=snap, policy=pol_a,
            )
            res_lit = await adapter_a.execute_readonly(
                plan_lit, ExecutionLimits(), snapshot=snap, policy=pol_a
            )
            assert res_lit.rows == [["$tenant_id", 10]]

            # 3) Count after mandatory policy (excludes Tenant-A, arrays, objects, nulls, missing).
            # Valid tenant-a docs with string tenant_id="tenant-a":
            # A-1, A-2, A-3, $tenant_id, STR-AMT, FLT-AMT, OBJ-REG, ARR-REG, NULL-REG, INT64-AMT, MISS-AMT = 11
            plan_count = compile_mongo_read(
                {"collection": "orders", "operation": "count"},
                lease=lease_a, snapshot=snap, policy=pol_a,
            )
            res_count = await adapter_a.execute_readonly(
                plan_count, ExecutionLimits(), snapshot=snap, policy=pol_a
            )
            assert res_count.rows == [[11]]

            # Zero matching count normalizes cleanly to [[0]].
            plan_zero = compile_mongo_read(
                {
                    "collection": "orders",
                    "operation": "count",
                    "filters": [{"field": "amount", "op": "gt", "value": 99999}],
                },
                lease=lease_a, snapshot=snap, policy=pol_a,
            )
            res_zero = await adapter_a.execute_readonly(
                plan_zero, ExecutionLimits(), snapshot=snap, policy=pol_a
            )
            assert res_zero.rows == [[0]]

            # 4) group_count on region excludes OBJ-REG, ARR-REG, NULL-REG!
            # Valid string regions for tenant-a: APAC (A-1, A-2, $tenant_id, STR-AMT, FLT-AMT, INT64-AMT, MISS-AMT = 7), EMEA (A-3 = 1)
            plan_grp = compile_mongo_read(
                {
                    "collection": "orders",
                    "operation": "group_count",
                    "group_by": "region",
                    "sort": [{"field": "count", "direction": "desc"}],
                    "limit": 10,
                },
                lease=lease_a, snapshot=snap, policy=pol_a,
            )
            res_grp = await adapter_a.execute_readonly(
                plan_grp, ExecutionLimits(), snapshot=snap, policy=pol_a
            )
            assert res_grp.columns == ["group", "count"]
            assert res_grp.rows == [["APAC", 7], ["EMEA", 1]]

            # 5) Row truncation and UTF-8 byte ceiling.
            res_trunc = await adapter_a.execute_readonly(
                plan_list, ExecutionLimits(max_rows=2, max_bytes=4096), snapshot=snap, policy=pol_a
            )
            assert res_trunc.row_count == 2 and res_trunc.truncated is True
            with pytest.raises(AdapterLimitExceeded):
                await adapter_a.execute_readonly(
                    plan_list, ExecutionLimits(max_rows=10, max_bytes=8), snapshot=snap, policy=pol_a
                )

            # 6) Concurrent cross-tenant isolation (tenant-a & tenant-b simultaneously).
            plan_b = compile_mongo_read(
                {"collection": "orders", "operation": "list", "fields": ["order_id", "amount"]},
                lease=lease_b, snapshot=snap, policy=pol_b,
            )
            ra, rb = await asyncio.gather(
                adapter_a.execute_readonly(plan_list, ExecutionLimits(), snapshot=snap, policy=pol_a),
                adapter_b.execute_readonly(plan_b, ExecutionLimits(), snapshot=snap, policy=pol_b),
            )
            assert [r[0] for r in ra.rows] == [
                "$tenant_id", "A-2", "ARR-REG", "NULL-REG", "OBJ-REG", "A-3", "A-1"
            ]
            assert rb.rows == [["B-1", 700]]

            # 7) Least-privilege read-only user cannot write or create collections via $out.
            target = _parse_local_mongo_uri(uri, allowed)
            raw_client = MongoClient(
                host=target.host, port=target.port, username=target.username,
                password=target.password, authSource=target.auth_source,
                directConnection=True, serverSelectionTimeoutMS=5000,
            )
            try:
                with pytest.raises(OperationFailure):
                    raw_client["morphy_fixture"]["orders"].insert_one({"evil": 1})
                with pytest.raises(OperationFailure):
                    list(raw_client["morphy_fixture"]["orders"].aggregate([{"$out": "stolen"}]))
            finally:
                raw_client.close()
        finally:
            await adapter_a.close()
            await adapter_b.close()

    asyncio.run(scenario())
