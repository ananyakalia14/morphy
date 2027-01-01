"""Comprehensive unit and adversarial tests for mongo_policy.py (P5-03)."""

from __future__ import annotations

import copy
import json
from uuid import uuid4

import pytest

from app.engine.adapters.base import CredentialLease
from app.engine.mongo_policy import (
    MongoCollectionSchema,
    MongoEffectivePolicy,
    MongoPolicyError,
    MongoSchemaSnapshot,
    canonical_json,
    compile_mongo_read,
    decode_mongo_request,
    verify_mongo_plan_binding,
    verify_pipeline_grammar,
)


def _fixture_snapshot() -> MongoSchemaSnapshot:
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


def _fixture_policy(tenant: str = "tenant-a", *, mode: str = "QUERY_ONLY") -> MongoEffectivePolicy:
    # Note: tenant_id is intentionally NOT in table_columns (policy-only hidden field).
    return MongoEffectivePolicy(
        mode=mode,
        table_columns={"orders": ("order_id", "region", "amount", "paid", "seq")},
        row_rules=({"table": "orders", "column": "tenant_id", "op": "eq", "value": tenant},),
    )


def _fixture_lease(db_id=None, uri="mongodb://morphy_reader:pw@127.0.0.1:27017/morphy_fixture?directConnection=true") -> CredentialLease:
    return CredentialLease(
        database_id=db_id or uuid4(),
        dialect="mongodb",
        secret_uri_or_payload=uri,
        source_schema="morphy_fixture",
    )


def test_list_count_and_group_count_compile_deterministically():
    snap = _fixture_snapshot()
    pol = _fixture_policy()
    lease = _fixture_lease()

    # list with sort-only field (paid sorted but not projected out)
    plan_list = compile_mongo_read(
        {
            "collection": "orders",
            "operation": "list",
            "fields": ["order_id", "amount"],
            "filters": [{"field": "amount", "op": "gte", "value": 25}],
            "sort": [{"field": "paid", "direction": "desc"}, {"field": "amount", "direction": "desc"}],
            "limit": 50,
        },
        lease=lease,
        snapshot=snap,
        policy=pol,
    )
    assert plan_list.output_columns == ("order_id", "amount")
    assert plan_list.pipeline[0]["$match"]["$expr"]["$and"][0] == {
        "$eq": [{"$type": "$tenant_id"}, {"$literal": "string"}]
    }
    assert plan_list.pipeline[0]["$match"]["$expr"]["$and"][1] == {
        "$eq": ["$tenant_id", {"$literal": "tenant-a"}]
    }
    # Stage 2 excludes hidden policy-only tenant_id and _id.
    assert "tenant_id" not in plan_list.pipeline[1]["$project"]
    assert plan_list.pipeline[1]["$project"]["_id"] == 0
    assert plan_list.pipeline[1]["$project"]["paid"] == 1
    # Final projection removes sort-only field 'paid'.
    assert plan_list.pipeline[-1]["$project"] == {"_id": 0, "order_id": 1, "amount": 1}

    # count uses constant positive projection and fixed $count:"count".
    plan_count = compile_mongo_read(
        {"collection": "orders", "operation": "count"},
        lease=lease,
        snapshot=snap,
        policy=pol,
    )
    assert plan_count.output_columns == ("count",)
    assert plan_count.pipeline[1] == {"$project": {"_id": 0, "_c": {"$literal": 1}}}
    assert plan_count.pipeline[2] == {"$count": "count"}

    # group_count allows sorting only by fixed 'group' / 'count'.
    plan_grp = compile_mongo_read(
        {
            "collection": "orders",
            "operation": "group_count",
            "group_by": "region",
            "sort": [{"field": "count", "direction": "desc"}, {"field": "group", "direction": "asc"}],
            "limit": 20,
        },
        lease=lease,
        snapshot=snap,
        policy=pol,
    )
    assert plan_grp.output_columns == ("group", "count")
    assert plan_grp.pipeline[-1] == {"$project": {"_id": 0, "group": "$_id", "count": 1}}

    # Re-verification succeeds and is deterministic.
    reverified = verify_mongo_plan_binding(plan_list, lease=lease, snapshot=snap, policy=pol)
    assert reverified.plan_hash == plan_list.plan_hash


def test_dollar_prefixed_literal_wrapped_safely():
    snap = _fixture_snapshot()
    pol = _fixture_policy()
    lease = _fixture_lease()

    plan = compile_mongo_read(
        {
            "collection": "orders",
            "operation": "list",
            "fields": ["order_id"],
            "filters": [{"field": "order_id", "op": "eq", "value": "$tenant_id"}],
        },
        lease=lease,
        snapshot=snap,
        policy=pol,
    )
    clauses = plan.pipeline[0]["$match"]["$expr"]["$and"]
    assert {"$eq": ["$order_id", {"$literal": "$tenant_id"}]} in clauses
    verify_pipeline_grammar(plan.pipeline)


def test_strict_json_decoder_rejects_malicious_payloads():
    bad_payloads = [
        b"",
        b"[]",
        b'{"collection":"orders","collection":"payroll","operation":"count"}',  # duplicate key
        b'{"collection":"orders","operation":"count","filters":[{"field":"a","field":"b","op":"eq","value":1}]}',
        b'{"collection":"orders","operation":"count","pipeline":[]}',  # unknown field
        b'{"collection":"orders","operation":"count","extra":{"$where":"1"}}',
        b'{"collection":"orders","operation":"list","fields":["a"],"limit":NaN}',
        b'{"collection":"orders","operation":"list","fields":["a"],"limit":1.5}',
        b'{"collection":"orders","operation":"list","fields":["a\x00b"]}',
        b'{"collection":"orders","operation":"count","pad":"' + b"x" * 8200 + b'"}',  # > 8 KiB
        b'{"a":{"b":{"c":{"d":{"e":{"f":{"g":1}}}}}}}',  # depth > 6
    ]
    for raw in bad_payloads:
        with pytest.raises(MongoPolicyError):
            decode_mongo_request(raw)


def test_policy_and_schema_boundaries_fail_closed():
    snap = _fixture_snapshot()
    pol = _fixture_policy()
    lease = _fixture_lease()

    # VIEW_ONLY cannot compile free-form requests.
    with pytest.raises(MongoPolicyError):
        MongoEffectivePolicy(
            mode="VIEW_ONLY",
            table_columns={"orders": ("order_id",)},
            row_rules=({"table": "orders", "column": "tenant_id", "op": "eq", "value": "tenant-a"},),
        )

    # Empty rules rejected unless explicitly marked allow_unrestricted_rows=True.
    empty_pol = MongoEffectivePolicy(
        mode="QUERY_ONLY",
        table_columns={"orders": ("order_id",)},
        row_rules=(),
        allow_unrestricted_rows=False,
    )
    with pytest.raises(MongoPolicyError):
        compile_mongo_read(
            {"collection": "orders", "operation": "count"},
            lease=lease, snapshot=snap, policy=empty_pol,
        )

    # Non-collection types rejected.
    with pytest.raises(MongoPolicyError):
        MongoCollectionSchema(name="v_orders", fields={"a": "string"}, collection_type="view")

    # Unsupported rule operators rejected.
    with pytest.raises(MongoPolicyError):
        MongoEffectivePolicy(
            mode="QUERY_ONLY",
            table_columns={"orders": ("order_id",)},
            row_rules=({"table": "orders", "column": "tenant_id", "op": "ne", "value": "tenant-b"},),
        )

    bad_requests = [
        {"collection": "payroll", "operation": "count"},  # denied collection
        {"collection": "orders", "operation": "list", "fields": ["secret_note"]},  # hidden field
        {"collection": "orders", "operation": "list", "fields": ["_id"]},  # implicit _id denied
        {"collection": "orders", "operation": "list", "fields": ["tenant_id"]},  # policy-only field denied
        {"collection": "orders", "operation": "list", "fields": ["order_id"], "filters": [{"field": "secret_note", "op": "eq", "value": "x"}]},
        {"collection": "orders", "operation": "list", "fields": ["order_id"], "filters": [{"field": "region", "op": "gt", "value": "A"}]},  # gt on string
        {"collection": "orders", "operation": "list", "fields": ["order_id"], "filters": [{"field": "region", "op": "regex", "value": ".*"}]},
        {"collection": "orders", "operation": "list", "fields": ["order_id"], "filters": [{"field": "amount", "op": "eq", "value": True}]},  # bool as int
        {"collection": "orders", "operation": "list", "fields": ["order_id"], "filters": [{"field": "amount", "op": "eq", "value": "100"}]},  # str as int
        {"collection": "orders", "operation": "list", "fields": ["order_id"], "sort": [{"field": "secret_note", "direction": "asc"}]},
        {"collection": "orders", "operation": "list", "fields": ["order_id", "order_id"]},  # duplicate field
        {"collection": "orders", "operation": "list", "fields": []},
        {"collection": "orders", "operation": "list", "fields": ["order_id"], "limit": 1001},
        {"collection": "orders", "operation": "list", "fields": ["order_id"], "limit": 0},
        {"collection": "orders", "operation": "count", "fields": ["order_id"]},
        {"collection": "orders", "operation": "group_count", "group_by": "secret_note"},
        {"collection": "orders", "operation": "group_count", "group_by": "region", "sort": [{"field": "amount", "direction": "asc"}]},
        {"collection": "system.users", "operation": "count"},
        {"collection": "orders", "operation": "list", "fields": ["a.b"]},
        {"collection": "orders", "operation": "list", "fields": ["$where"]},
    ]
    for req in bad_requests:
        with pytest.raises(MongoPolicyError):
            compile_mongo_read(req, lease=lease, snapshot=snap, policy=pol)


def test_tampered_pipeline_and_stale_bindings_rejected():
    snap = _fixture_snapshot()
    pol = _fixture_policy("tenant-a")
    lease = _fixture_lease()
    plan = compile_mongo_read(
        {"collection": "orders", "operation": "list", "fields": ["order_id"]},
        lease=lease, snapshot=snap, policy=pol,
    )

    # Stale policy / tenant swap.
    with pytest.raises(MongoPolicyError):
        verify_mongo_plan_binding(plan, lease=lease, snapshot=snap, policy=_fixture_policy("tenant-b"))

    # Stale lease (credential change / different db_id).
    with pytest.raises(MongoPolicyError):
        verify_mongo_plan_binding(plan, lease=_fixture_lease(), snapshot=snap, policy=pol)

    # Stale schema snapshot.
    snap2 = MongoSchemaSnapshot(
        database="morphy_fixture",
        collections={
            "orders": MongoCollectionSchema(
                name="orders", fields={"order_id": "string", "tenant_id": "string", "region": "string"}
            )
        },
    )
    with pytest.raises(MongoPolicyError):
        verify_mongo_plan_binding(plan, lease=lease, snapshot=snap2, policy=pol)

    # Tampered pipeline bytes even if grammar stays valid.
    tampered = copy.deepcopy(list(plan.pipeline))
    tampered[-1]["$project"]["secret_note"] = 1
    bad_plan = type(plan)(**{**plan.__dict__, "pipeline": tuple(tampered)})
    with pytest.raises(MongoPolicyError):
        verify_mongo_plan_binding(bad_plan, lease=lease, snapshot=snap, policy=pol)

    # Forbidden stages/operators rejected at any depth.
    forbidden = [
        [{"$lookup": {"from": "payroll", "localField": "a", "foreignField": "b", "as": "p"}}],
        [{"$match": {"$expr": {"$and": [{"$where": "true"}]}}}],
        [{"$match": {"$expr": {"$and": [{"$eq": ["$a", {"$function": {}}]}]}}}],
        [{"$match": {"$expr": {"$and": [{"$eq": ["$a", {"$literal": {"$ne": 1}}]}]}}}],
        [{"$match": {"$expr": {"$and": [{"$eq": ["$a", {"$literal": "x"}]}]}}}, {"$out": "stolen"}],
        [{"$match": {"$expr": {"$and": [{"$eq": ["$a", {"$literal": "x"}]}]}}}, {"$merge": "stolen"}],
        [{"$match": {"$expr": {"$and": [{"$eq": ["$a", {"$literal": "x"}]}]}}}, {"$unionWith": "payroll"}],
        [{"$match": {"$expr": {"$and": [{"$eq": ["$a", {"$literal": "x"}]}]}}}, {"$facet": {}}],
        [{"$match": {"$expr": {"$and": [{"$eq": ["$a", {"$literal": "x"}]}]}}}, {"$replaceRoot": {}}],
        [{"$match": {"$expr": {"$and": [{"$eq": ["$a", {"$literal": "x"}]}]}}}, {"$unwind": "$arr"}],
        [{"$match": {"$expr": {"$and": [{"$eq": ["$a", {"$literal": "x"}]}]}}}, {"$project": {"_id": 0, "x": {"$getField": "secret"}}}],
        [{"$match": {"$expr": {"$and": [{"$eq": ["$a", {"$literal": "x"}]}]}}}, {"$documents": []}],
    ]
    for pipe in forbidden:
        with pytest.raises(MongoPolicyError):
            verify_pipeline_grammar(pipe)

    # Canonical JSON sorts keys and preserves list order.
    assert canonical_json({"b": 1, "a": [2, 1]}) == '{"a":[2,1],"b":1}'
