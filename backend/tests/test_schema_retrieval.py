import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from app.engine import retrieval, vector_search
from app.engine.nl2sql import draft


def wide_schema():
    return {
        "customers": {"customer_id": "int", "name": "text", "secret_email": "text"},
        "orders": {"customer_id": "int", "amount": "numeric"},
        "mapping": {"customer_id": "int", "product_id": "int"},
        "products": {"product_id": "int", "price": "numeric"},
        "staff_private": {"salary": "numeric"},
        **{f"misc_{i}": {"id": "int"} for i in range(20)},
    }


def policy_for(schema):
    return {"mode": "QUERY_ONLY", "table_columns": {
        t: [c for c in cols if c != "secret_email"]
        for t, cols in schema.items() if t != "staff_private"
    }, "row_rules": []}


def test_permission_filter_before_embedding_and_bridges(monkeypatch):
    schema = wide_schema()
    policy = policy_for(schema)
    policy["table_columns"]["mapping"].remove("product_id")
    edges = [
        ("customers", "customer_id", "mapping", "customer_id"),
        ("mapping", "product_id", "products", "product_id"),
        ("customers", "secret_email", "staff_private", "salary"),
    ]
    semantic = AsyncMock(return_value=["staff_private", "products", "unknown"])
    monkeypatch.setattr(retrieval, "semantic_anchors", semantic)
    context, joins = asyncio.run(retrieval.retrieve_context(
        "customer products", schema, policy, edges, org_id="org", database_id="db"
    ))
    passed = semantic.await_args.args[1]
    assert "staff_private" not in passed and "secret_email" not in passed["customers"]
    assert "staff_private" not in context and "unknown" not in context
    assert all(e not in joins for e in edges[1:])
    assert semantic.await_args.kwargs["scope"]


def test_policy_revocation_and_organization_change_scope():
    schema = wide_schema()
    policy = policy_for(schema)
    permitted, joins = retrieval.permitted_schema(schema, policy, [])
    first = retrieval.policy_scope("org1", "db1", permitted, joins, policy)
    assert first != retrieval.policy_scope("org2", "db1", permitted, joins, policy)
    assert first != retrieval.policy_scope("org1", "db2", permitted, joins, policy)
    changed = {**policy, "row_rules": [{"table": "orders", "column": "amount", "op": "eq", "value": 1}]}
    assert first != retrieval.policy_scope("org1", "db1", permitted, joins, changed)
    policy["table_columns"]["orders"].remove("amount")
    restricted, joins = retrieval.permitted_schema(schema, policy, [])
    assert "amount" not in restricted["orders"]
    assert first != retrieval.policy_scope("org1", "db1", restricted, joins, policy)
    assert vector_search.fingerprint("db1", permitted, scope=first, revision="a"*40) != vector_search.fingerprint("db1", permitted, scope=first, revision="b"*40)


def test_no_signal_large_schema_fails_closed_and_small_schema_works():
    schema = wide_schema()
    assert retrieval.select_context("unrelated nonsense", schema, []) == {}
    assert retrieval.select_context("anything", {"a": {"id": "int"}}, []) == {"a": {"id": "int"}}


def test_long_join_path_cannot_exceed_context_budget():
    schema = {t: {"id": "int"} for t in ["orders", "products"] + [f"bridge_{i}" for i in range(30)]}
    path = ["orders"] + [f"bridge_{i}" for i in range(30)] + ["products"]
    edges = [(a, "id", b, "id") for a, b in zip(path, path[1:])]
    result = retrieval.select_context("orders products", schema, edges)
    assert set(result) == {"orders", "products"}
    assert len(result) <= retrieval.TABLE_LIMIT


def test_hybrid_and_determinism():
    schema = wide_schema()
    result = retrieval.select_context("client", schema, [], ["products"])
    assert set(result) == {"customers", "products", "orders", "mapping"}
    assert result == retrieval.select_context("client", dict(reversed(list(schema.items()))), [], ["products"])


def test_lexical_retrieval_fixture_recall_and_denied_rate():
    schema = wide_schema()
    permitted, edges = retrieval.permitted_schema(schema, policy_for(schema), [])
    cases = [
        ("customer names", {"customers"}),
        ("order amounts", {"orders"}),
        ("product prices", {"products"}),
        ("client orders", {"customers", "orders"}),
        ("customer product mapping", {"customers", "products", "mapping"}),
        ("price by product", {"products"}),
        ("staff private salary", set()),
    ]
    found = total = unauthorized = 0
    for question, gold in cases:
        selected = retrieval.select_context(question, permitted, edges)
        total += len(gold)
        found += len(gold & set(selected))
        unauthorized += len(set(selected) - set(permitted))
        assert len(selected) <= retrieval.TABLE_LIMIT
    assert found == total == 9
    assert unauthorized == 0


def test_missing_or_broken_encoder_falls_back(monkeypatch):
    monkeypatch.setenv("MORPHY_EMBEDDINGS", "auto")
    monkeypatch.setattr(retrieval, "local_encoder", Mock(side_effect=RuntimeError("sensitive details")))
    schema = wide_schema()
    context, _ = asyncio.run(retrieval.retrieve_context("orders", schema, policy_for(schema), []))
    assert "orders" in context


def test_offline_mode_does_not_load_model(monkeypatch):
    monkeypatch.setenv("MORPHY_EMBEDDINGS", "off")
    encoder = Mock(side_effect=AssertionError("unexpected model load"))
    monkeypatch.setattr(retrieval, "local_encoder", encoder)
    assert asyncio.run(retrieval.semantic_anchors("orders", wide_schema())) == []
    encoder.assert_not_called()


def test_large_encoder_input_and_invalid_vectors(monkeypatch):
    monkeypatch.setenv("MORPHY_EMBEDDINGS", "auto")
    encoder = Mock()
    encoder.encode.side_effect = lambda value, **kw: (
        [[0.0] * 384 for _ in value] if isinstance(value, list) else [float("nan")] * 384
    )
    monkeypatch.setattr(retrieval, "local_encoder", Mock(return_value=encoder))
    schema = {f"table_{i}": {"long": "int"} for i in range(300)}
    assert retrieval.encode_context("x", schema) is None
    assert len(encoder.encode.call_args_list[0].args[0]) == retrieval.EMBED_LIMIT


def test_unknown_revision_never_reaches_redis(monkeypatch):
    monkeypatch.setenv("MORPHY_EMBEDDING_REVISION", "main")
    remote = AsyncMock()
    monkeypatch.setattr(vector_search, "search", remote)
    monkeypatch.setattr(retrieval, "encode_context", Mock(return_value=None))
    assert asyncio.run(retrieval.semantic_anchors("x", wide_schema(), database_id="db", scope="sc")) == []
    remote.assert_not_awaited()


def test_no_relevant_schema_never_calls_generation(monkeypatch):
    monkeypatch.setenv("MORPHY_EMBEDDINGS", "off")
    provider = SimpleNamespace(name="fake", complete=AsyncMock())
    schema = wide_schema()
    with pytest.raises(ValueError, match="No relevant permitted schema"):
        asyncio.run(draft(SimpleNamespace(), "unrelated nonsense", schema, policy_for(schema), [], provider=provider))
    provider.complete.assert_not_awaited()


def test_draft_cache_includes_organization_and_embedding_revision():
    from app.engine.cache import generation_key
    args = ["db", "question", "model", {}, {}, []]
    first = generation_key(*args, org_id="org1", embedding_revision="a"*40)
    assert first != generation_key(*args, org_id="org2", embedding_revision="a"*40)
    assert first != generation_key(*args, org_id="org1", embedding_revision="b"*40)


def test_redis_results_are_rechecked_against_permitted_subset(monkeypatch):
    monkeypatch.setenv("MORPHY_EMBEDDING_REVISION", "a"*40)
    monkeypatch.setattr(retrieval, "encode_context", Mock(return_value=(
        ["orders"], [[0.0]*384], [0.0]*384,
    )))
    remote = AsyncMock(return_value=["staff_private", "orders", "orders"])
    monkeypatch.setattr(vector_search, "search", remote)
    assert asyncio.run(retrieval.semantic_anchors(
        "orders", {"orders": {"amount": "int"}}, database_id="db", scope="sc"
    )) == ["orders"]


def test_pinned_vector_cache_not_reused_across_scopes(monkeypatch):
    monkeypatch.setenv("MORPHY_EMBEDDINGS", "auto")
    schema = wide_schema()
    encoder = Mock()
    encoder.encode.side_effect = lambda value, **kw: (
        [[0.0]*384 for _ in value] if isinstance(value, list) else [0.0]*384
    )
    monkeypatch.setattr(retrieval, "local_encoder", Mock(return_value=encoder))
    retrieval.schema_vectors.cache_clear()
    try:
        for scope in ("org1", "org1", "org2"):
            assert retrieval.encode_context("orders", schema, scope, "a"*40) is not None
        # Two schema builds, three question encodes; identical permission scope reuses only schema vectors.
        assert sum(isinstance(c.args[0], list) for c in encoder.encode.call_args_list) == 2
    finally:
        retrieval.schema_vectors.cache_clear()


def test_explicit_table_survives_adverse_reranking():
    schema = {"orders": {"id": "int", "amount": "numeric"},
              **{f"orders_{i:02}": {"id": "int"} for i in range(30)}}
    candidates = retrieval.rank_candidates("List order IDs with amount at most 25", schema)
    context = retrieval.select_context("List order IDs with amount at most 25", schema, [],
                                       ranked=list(reversed(candidates)))
    assert "orders" in context
    assert len(context) == retrieval.ANCHOR_LIMIT


def test_semantic_noise_bounded_only_when_explicit_table_present():
    schema = {"orders": {"id": "int", "amount": "numeric"},
              **{f"misc_{i}": {"id": "int"} for i in range(20)}}
    semantic = [f"misc_{i}" for i in range(8)]
    focused = retrieval.select_context("List order IDs with amount at most 25", schema, [], semantic)
    assert "orders" in focused and len(focused) == 3
    vague = retrieval.select_context("unrelated concept", schema, [], semantic)
    assert set(vague) == set(semantic[:vector_search.ANCHOR_LIMIT])


def test_explicit_multitoken_table_references_and_permitted_join():
    schema = {"order_items": {"id": "int"}, "products": {"id": "int"},
              "bridge": {"id": "int"}, **{f"misc_{i}": {"id": "int"} for i in range(20)}}
    assert retrieval.explicit_tables("show order items and products", schema) == ["order_items", "products"]
    assert retrieval.explicit_tables("show items in order", schema) == []
    edges = [("order_items", "id", "bridge", "id"), ("bridge", "id", "products", "id")]
    ctx = retrieval.select_context("show order items and products", schema, edges)
    assert set(ctx) == {"order_items", "bridge", "products"}

