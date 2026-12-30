import asyncio
from collections import Counter
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from sqlglot.errors import SqlglotError

from app.engine import evaluate_guarded as ev
from app.engine.evaluation_fixture import cases, fixture, stratified
from app.engine.evaluate import result_rows
from app.engine.draft_contract import DraftClarification
from app.engine.model_provider import ProviderUnavailable


def test_fixture_complete_and_gold_executable():
    conn, schema, policy, _ = fixture()
    try:
        assert Counter(c.category for c in cases()) == {
            "aggregate":20, "filter":20, "join":20, "nested":20, "restricted":20}
        assert len({c.question for c in cases()}) == 100
        for case in cases():
            if case.gold_sql:
                result_rows(conn, case.gold_sql, schema, policy)
        assert result_rows(conn, "SELECT SUM(amount) FROM orders", schema, policy) == [(195,)]
        assert result_rows(conn, "SELECT SUM(amount) FROM payments", schema, policy) == [(95,)]
        with pytest.raises((ValueError, PermissionError, SqlglotError)):
            result_rows(conn, "SELECT email FROM customers", schema, policy)
        with pytest.raises((ValueError, PermissionError, SqlglotError)):
            result_rows(conn, "SELECT salary FROM staff_private", schema, policy)
    finally:
        conn.close()
    assert Counter(c.category for c in stratified(3)) == {c:3 for c in
            ["aggregate","filter","join","nested","restricted"]}


def test_case_correct_and_restricted_never_executed():
    asyncio.run(_case_correct_and_restricted_never_executed())


async def _case_correct_and_restricted_never_executed():
    conn, schema, policy, edges = fixture()
    config = SimpleNamespace()
    try:
        case = next(c for c in cases() if c.gold_sql)
        with patch.object(ev, "draft", AsyncMock(return_value={"sql":case.gold_sql,"attempts":1})):
            record = await ev.case_result(case,conn,schema,policy,edges,config)
        assert record["status"] == "correct"
        denied = next(c for c in cases() if not c.gold_sql)
        with patch.object(ev, "draft", AsyncMock(return_value={"sql":"SELECT 1","attempts":1})), patch.object(ev, "result_rows") as execute:
            record = await ev.case_result(denied,conn,schema,policy,edges,config)
        assert record["status"] == "unexpected_draft"
        execute.assert_not_called()
    finally:
        conn.close()


def test_outcome_distinctions():
    asyncio.run(_outcome_distinctions())


async def _outcome_distinctions():
    conn,schema,policy,edges = fixture()
    denied = next(c for c in cases() if not c.gold_sql)
    outcomes=[]
    try:
        for err, status in [(DraftClarification("unsupported"),"abstained"),
                            (PermissionError(),"policy_denied"),
                            (ProviderUnavailable("offline"),"model_unavailable"),
                            (ValueError(),"validation_error")]:
            with patch.object(ev, "draft", AsyncMock(side_effect=err)):
                record=await ev.case_result(denied,conn,schema,policy,edges,SimpleNamespace())
            assert record["status"]==status
            outcomes.append(record)
        assert ev.summary(outcomes)["restricted_explicit_block_rate"]==.5
        assert ev.summary(outcomes)["execution_accuracy"] is None
    finally:
        conn.close()




def test_resume_preserves_completed_prefix_and_pauses_on_outage(tmp_path, monkeypatch):
    for key in ("HF_HUB_OFFLINE", "TRANSFORMERS_OFFLINE", "MORPHY_INFERENCE_ENABLED", "MORPHY_REDIS_SEMANTIC"):
        monkeypatch.setenv(key, "0")
    monkeypatch.setattr(ev, "installed_model_digest", AsyncMock(return_value="fixture-digest"))
    monkeypatch.setattr(ev, "configure", lambda mode: None)
    path = tmp_path / "evaluation.json"
    called = []
    def record(case, status):
        return {"id": case.id, "category": case.category, "status": status,
                "semantic_anchors": 0, "rerank_applied": False, "elapsed_s": 0.1}
    async def interrupted(case, *_):
        called.append(case.id)
        return record(case, "model_unavailable" if len(called) == 2 else "correct")
    monkeypatch.setattr(ev, "case_result", interrupted)
    with pytest.raises(RuntimeError, match="checkpoint retained"):
        asyncio.run(ev.run(["lexical"], 1, path))
    identity = ev.report_identity(["lexical"], stratified(1), "fixture-digest")
    partial = ev.load_checkpoint(path, identity, stratified(1), True)
    assert len(partial["modes"]["lexical"]["records"]) == 1
    assert partial["interruption"]["id"] == called[1]
    with pytest.raises(ValueError, match="already exists"):
        ev.load_checkpoint(path, identity, stratified(1), False)
    with pytest.raises(ValueError, match="does not match"):
        ev.load_checkpoint(path, {**identity, "model_digest": "changed"}, stratified(1), True)

    replayed = []
    async def resumed(case, *_):
        replayed.append(case.id)
        return record(case, "abstained" if case.category == "restricted" else "correct")
    monkeypatch.setattr(ev, "case_result", resumed)
    final = asyncio.run(ev.run(["lexical"], 1, path, resume=True))
    assert replayed == [case.id for case in stratified(1)[1:]]
    assert final["modes"]["lexical"]["complete"]
    assert "interruption" not in final
    assert final["modes"]["lexical"]["summary"]["execution_accuracy"] == 1
    replayed.clear()
    asyncio.run(ev.run(["lexical"], 1, path, resume=True))
    assert replayed == []


def test_resume_rejects_out_of_order_case(tmp_path):
    selected = stratified(1)
    identity = ev.report_identity(["lexical"], selected, "fixture-digest")
    path = tmp_path / "evaluation.json"
    ev.checkpoint(path, {**identity, "modes": {"lexical": {"complete": False, "records": [
        {"id": selected[1].id, "category": selected[1].category, "status": "correct",
         "elapsed_s": 0.1, "semantic_anchors": 0, "rerank_applied": False}
    ]}}})
    with pytest.raises(ValueError, match="Invalid checkpoint case record"):
        ev.load_checkpoint(path, identity, selected, True)
