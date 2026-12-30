import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.engine import nl2sql
from app.engine.draft_contract import DraftClarification, diagnostic_code, parse_draft, safe_type

SCHEMA = {"orders": {"amount": "numeric", "private_note": "text"}}
POLICY = {"mode": "QUERY_ONLY", "table_columns": {"orders": ["amount"]}, "row_rules": []}


def test_legacy_and_typed_sql_response():
    assert parse_draft('{"sql":"SELECT 1"}') == "SELECT 1"
    assert parse_draft('{"kind":"sql","sql":"SELECT 1"}') == "SELECT 1"


@pytest.mark.parametrize("payload", [
    "null", "[]", '"text"', "{}", '{"sql":null}', '{"sql":" "}',
    '{"sql":"x","sql":"y"}', '{"kind":"sql","sql":"x","explanation":"ignored"}',
    '{"kind":"clarification","sql":"SELECT 1"}', '{"sql":NaN}',
    '{"sql":"SELECT 1"} trailing', '{"sql":"' + "x"*12001 + '"}',
    '{"sql":"' + "x"*32001 + '"}',
])
def test_malformed_drafts_rejected(payload):
    with pytest.raises(ValueError):
        parse_draft(payload)


@pytest.mark.parametrize("kind", ["clarification", "unsupported"])
def test_model_abstention_is_not_retried(kind):
    provider = SimpleNamespace(name="fixture", complete=AsyncMock(return_value=json.dumps({"kind": kind})))
    with pytest.raises(DraftClarification):
        asyncio.run(nl2sql.draft(SimpleNamespace(), "ambiguous metric", SCHEMA, POLICY, [], provider=provider))
    provider.complete.assert_awaited_once()


def test_denied_policy_fails_before_retrieval(monkeypatch):
    retrieve = AsyncMock()
    provider = SimpleNamespace(name="fixture", complete=AsyncMock())
    monkeypatch.setattr(nl2sql, "retrieve_context", retrieve)
    with pytest.raises(PermissionError):
        asyncio.run(nl2sql.draft(SimpleNamespace(), "total", SCHEMA, {**POLICY,"mode":"VIEW_ONLY"}, [], provider=provider))
    retrieve.assert_not_awaited()
    provider.complete.assert_not_awaited()


def test_repair_never_replays_untrusted_response_or_error():
    g = nl2sql.Glossary({"orders":{"amount":"numeric"}}, [])
    good = json.dumps({"kind":"sql","sql":f'SELECT SUM({g.columns["orders"]["amount"]}) FROM {g.tables["orders"]}'})
    provider = SimpleNamespace(name="fixture", complete=AsyncMock(side_effect=[
        "INVALID_MODEL_SECRET", good, good,
    ]))
    validate = AsyncMock(side_effect=[ValueError("PostgreSQL validation: PRIVATE_MARKER"), None])
    result = asyncio.run(nl2sql.draft(SimpleNamespace(), "sum amount", SCHEMA, POLICY, [], validate, provider=provider))
    assert result["attempts"] == 3
    assert validate.await_count == 2
    for call in provider.complete.await_args_list[1:]:
        assert len(call.args[0]) == 3
        assert "INVALID_MODEL_SECRET" not in str(call.args[0])
        assert "PRIVATE_MARKER" not in str(call.args[0])
    assert diagnostic_code(ValueError("PostgreSQL validation: 42703")) == "POSTGRES_42703"


def test_alias_limits_and_collision_detection(monkeypatch):
    assert len(nl2sql.alias("customer_"*200,"table","entity")) <= 63
    monkeypatch.setattr(nl2sql, "alias", lambda *args: "same")
    with pytest.raises(ValueError, match="collision"):
        nl2sql.Glossary({"a":{"x":"text"},"b":{"x":"text"}}, [])


def test_type_metadata_is_normalized_not_echoed():
    g = nl2sql.Glossary({"orders":{"amount":"decimal(12,2)", "note":"malicious_type DROP TABLE"}}, [])
    assert list(g.schema.values())[0] == {g.columns["orders"]["amount"]:"DECIMAL",g.columns["orders"]["note"]:"TEXT"}
    assert safe_type("timestamp with time zone") == "TIMESTAMP"


def test_invalid_question_fails_before_model():
    provider = SimpleNamespace(name="fixture", complete=AsyncMock())
    for question in ("", " "*10, "x"*2001):
        with pytest.raises(ValueError, match="Invalid question"):
            asyncio.run(nl2sql.draft(SimpleNamespace(), question, SCHEMA, POLICY, [], provider=provider))
    provider.complete.assert_not_awaited()


def test_explicit_table_hint_is_masked_and_permission_scoped(monkeypatch):
    schema = {"orders": {"amount": "numeric"}, "payments": {"amount": "numeric"},
              "staff_private": {"salary": "numeric"}}
    policy = {"mode": "QUERY_ONLY", "table_columns": {"orders": ["amount"], "payments": ["amount"]}, "row_rules": []}
    g = nl2sql.Glossary({"orders": schema["orders"], "payments": schema["payments"]}, [])
    good = json.dumps({"kind": "sql", "sql": f'SELECT SUM({g.columns["orders"]["amount"]}) FROM {g.tables["orders"]}'})
    provider = SimpleNamespace(name="fixture", complete=AsyncMock(return_value=good))
    monkeypatch.setenv("MORPHY_EMBEDDINGS", "off")
    asyncio.run(nl2sql.draft(SimpleNamespace(), "total amount for orders; staff private", schema, policy, [], provider=provider))
    guide = json.loads(provider.complete.await_args.args[0][0]["content"].split("Schema data (JSON): ", 1)[1])
    assert guide["explicit_table_hints"] == [g.tables["orders"]]
    assert "staff_private" not in json.dumps(guide)
