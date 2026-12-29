import asyncio
from unittest.mock import AsyncMock, Mock

import pytest

from app.engine import retrieval, reranker
from app.engine.cache import generation_key


def enabled(monkeypatch):
    monkeypatch.setenv("MORPHY_RERANKER_ENABLED", "1")
    monkeypatch.setenv("MORPHY_RERANKER_REVISION", "a"*40)


def test_disabled_or_unpinned_never_loads_model(monkeypatch):
    monkeypatch.delenv("MORPHY_RERANKER_ENABLED", raising=False)
    scorer = Mock(side_effect=AssertionError("unexpected model call"))
    monkeypatch.setattr(reranker, "score_candidates", scorer)
    assert asyncio.run(reranker.rerank("x", ["a", "b"], {"a": "a", "b": "b"})) is None
    monkeypatch.setenv("MORPHY_RERANKER_ENABLED", "1")
    monkeypatch.setenv("MORPHY_RERANKER_REVISION", "main")
    assert asyncio.run(reranker.rerank("x", ["a", "b"], {"a": "a", "b": "b"})) is None
    scorer.assert_not_called()


def test_ranked_logits_and_stable_ties(monkeypatch):
    enabled(monkeypatch)
    monkeypatch.setattr(reranker, "score_candidates", Mock(return_value=[-9, -2, -2]))
    assert asyncio.run(reranker.rerank("x", ["a", "b", "c"], {"a":"a","b":"b","c":"c"})) == ["b","c","a"]


@pytest.mark.parametrize("scores", [[1], [float("nan"), 1], [float("inf"), 1]])
def test_invalid_scores_fall_back(monkeypatch, scores):
    enabled(monkeypatch)
    model = Mock()
    model.predict.return_value = scores
    monkeypatch.setattr(reranker, "local_reranker", Mock(return_value=model))
    assert asyncio.run(reranker.rerank("x", ["a", "b"], {"a":"a","b":"b"})) is None


def test_model_failure_falls_back(monkeypatch):
    enabled(monkeypatch)
    monkeypatch.setattr(reranker, "local_reranker", Mock(side_effect=OSError("private path")))
    assert asyncio.run(reranker.rerank("x", ["a","b"], {"a":"a","b":"b"})) is None


def test_input_bounds(monkeypatch):
    enabled(monkeypatch)
    model = Mock()
    model.predict.return_value = list(range(32))
    monkeypatch.setattr(reranker, "local_reranker", Mock(return_value=model))
    names = [str(i) for i in range(60)]
    ranked = asyncio.run(reranker.rerank("q"*5000,names,{n:"z"*5000 for n in names}))
    assert len(ranked) == 32
    pairs = model.predict.call_args.args[0]
    assert len(pairs) == 32
    assert all(len(q)==1000 and len(d)==1000 for q,d in pairs)
    assert model.predict.call_args.kwargs["batch_size"] == 8


def test_scope_and_no_injected_candidates(monkeypatch):
    enabled(monkeypatch)
    schema = {"orders": {"id":"int","private_email":"text"},
              **{f"order_{i}": {"id":"int"} for i in range(24)},
              "staff_private": {"salary":"numeric"}}
    policy = {"mode":"QUERY_ONLY","table_columns":{t:["id"] for t in schema if t!="staff_private"}}
    monkeypatch.setattr(retrieval, "semantic_anchors", AsyncMock(return_value=["staff_private"]))
    mock = AsyncMock(return_value=["staff_private"])
    monkeypatch.setattr(reranker, "rerank", mock)
    out,_=asyncio.run(retrieval.retrieve_context("orders",schema,policy,[]))
    question,candidates,descriptions=mock.await_args.args
    assert "staff_private" not in candidates and "staff_private" not in out
    assert all("private_email" not in d for d in descriptions.values())
    assert len(out)==8
    assert set(out) <= set(candidates)


def test_ranking_changes_anchors_without_increasing_budget(monkeypatch):
    enabled(monkeypatch)
    schema={f"orders_{i:02}":{"id":"int"} for i in range(24)}
    policy={"mode":"QUERY_ONLY","table_columns":{t:["id"] for t in schema}}
    monkeypatch.setattr(retrieval, "semantic_anchors", AsyncMock(return_value=[]))
    async def reverse(q, candidates, descriptions):
        return list(reversed(candidates))
    monkeypatch.setattr(reranker, "rerank", reverse)
    out,_=asyncio.run(retrieval.retrieve_context("orders",schema,policy,[]))
    assert set(out)=={f"orders_{i:02}" for i in range(16,24)}


def test_draft_cache_separates_reranker_modes(monkeypatch):
    monkeypatch.delenv("MORPHY_RERANKER_ENABLED",raising=False)
    args=["db","question","model",{}, {}, []]
    first=generation_key(*args)
    enabled(monkeypatch)
    second=generation_key(*args)
    assert first!=second
    monkeypatch.setenv("MORPHY_RERANKER_REVISION","b"*40)
    assert generation_key(*args)!=second

def test_reranker_wait_timeout_falls_back(monkeypatch):
    enabled(monkeypatch)
    monkeypatch.setattr(reranker,"WAIT_SECONDS",0.01)
    async def stalled(*args):
        await asyncio.sleep(1)
    monkeypatch.setattr(reranker.asyncio,"to_thread",stalled)
    assert asyncio.run(reranker.rerank("x",["a","b"],{"a":"a","b":"b"})) is None
