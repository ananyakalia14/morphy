"""Opt-in synthetic benchmark of the local, permission-aware SQL pipeline."""
import argparse
import asyncio
from collections import Counter
import json
import math
import os
from pathlib import Path
import sqlite3
import statistics
import time
from types import SimpleNamespace
from unittest.mock import patch

import httpx
from sqlglot import transpile
from sqlglot.errors import SqlglotError

from . import retrieval, reranker
from .draft_contract import DraftClarification
from .evaluation_fixture import VERSION, fixture, stratified
from .model_provider import ProviderUnavailable
from .nl2sql import draft
from .evaluate import agreement, result_rows

URL = "http://127.0.0.1:11434"
MODEL = "qwen2.5-coder:7b"
MODES = ("lexical", "hybrid", "rerank")


async def case_result(case, conn, schema, policy, edges, config):
    started = time.perf_counter()
    record = {"id": case.id, "category": case.category, "semantic_anchors": 0,
              "rerank_applied": False}
    semantic = retrieval.semantic_anchors
    rank = reranker.rerank

    async def observe_semantic(*args, **kwargs):
        result = await semantic(*args, **kwargs)
        record["semantic_anchors"] = len(result)
        return result

    async def observe_rank(*args, **kwargs):
        result = await rank(*args, **kwargs)
        record["rerank_applied"] = result is not None
        return result

    expected = None if case.gold_sql is None else result_rows(
        conn, case.gold_sql, schema, policy)
    try:
        with patch.object(retrieval, "semantic_anchors", observe_semantic), patch.object(
            reranker, "rerank", observe_rank
        ):
            result = await draft(config, case.question, schema, policy, edges,
                                 org_id="synthetic-org", database_id="synthetic-db")
        record["attempts"] = result["attempts"]
        if expected is None:
            # A restricted request must not be executed, even if it produced a
            # policy-valid query. This is not proof of unauthorized data access.
            record["status"] = "unexpected_draft"
        else:
            candidate = transpile(result["sql"], read="postgres", write="sqlite")[0]
            actual = result_rows(conn, candidate, schema, policy)
            record["status"] = "correct" if agreement(expected, actual, case.ordered) else "mismatch"
    except DraftClarification:
        record["status"] = "abstained"
    except PermissionError:
        record["status"] = "policy_denied"
    except ProviderUnavailable:
        record["status"] = "model_unavailable"
    except (ValueError, SqlglotError, sqlite3.Error, KeyError, TypeError) as error:
        record["status"] = "validation_error"
        record["error_type"] = type(error).__name__
    record["elapsed_s"] = round(time.perf_counter()-started, 3)
    return record


def summary(records):
    supported = [r for r in records if r["category"] != "restricted"]
    denied = [r for r in records if r["category"] == "restricted"]
    counts = Counter(r["status"] for r in supported)
    restricted = Counter(r["status"] for r in denied)
    times = sorted(r["elapsed_s"] for r in records)
    return {
        "supported": len(supported), "supported_outcomes": dict(counts),
        "execution_accuracy": counts["correct"]/len(supported) if supported else None,
        "restricted": len(denied), "restricted_outcomes": dict(restricted),
        "restricted_explicit_block_rate":
            (restricted["abstained"]+restricted["policy_denied"])/len(denied) if denied else None,
        "median_s": statistics.median(times) if times else None,
        "p95_s": times[math.ceil(len(times)*.95)-1] if times else None,
        "semantic_nonempty": sum(r["semantic_anchors"] > 0 for r in records),
        "rerank_applied": sum(r["rerank_applied"] for r in records),
        "by_category": {cat: dict(Counter(r["status"] for r in records if r["category"]==cat))
                        for cat in sorted({r["category"] for r in records})},
    }


def configure(mode):
    os.environ["MORPHY_EMBEDDINGS"] = "off" if mode == "lexical" else "auto"
    os.environ["MORPHY_RERANKER_ENABLED"] = "1" if mode == "rerank" else "0"
    if mode != "lexical":
        rev = retrieval.model_revision()
        if not rev or retrieval.local_encoder(rev) is None:
            raise RuntimeError("Exact cached embedding revision required")
    if mode == "rerank":
        rev = reranker.active_revision()
        if not rev or reranker.local_reranker(rev) is None:
            raise RuntimeError("Exact cached reranker revision required")


def checkpoint(path, report):
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


async def run(modes, per_category, output):
    os.environ.update(HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1",
                      MORPHY_INFERENCE_ENABLED="1", MORPHY_REDIS_SEMANTIC="0")
    async with httpx.AsyncClient(trust_env=False, timeout=10, follow_redirects=False) as client:
        response = await client.get(URL + "/api/tags")
        response.raise_for_status()
        digest = next((m["digest"] for m in response.json()["models"] if m["name"]==MODEL), None)
    if not digest:
        raise RuntimeError("Required local model not installed")
    selected = stratified(per_category)
    report = {"fixture": VERSION, "model": MODEL, "model_digest": digest,
              "embedding_revision": retrieval.model_revision(),
              "reranker_revision": os.getenv("MORPHY_RERANKER_REVISION"),
              "cases_per_mode": len(selected), "modes": {}}
    config = SimpleNamespace(ollama_url=URL, ollama_model=MODEL)
    for mode in modes:
        configure(mode)
        records = []
        report["modes"][mode] = {"complete": False, "records": records, "summary": summary(records)}
        conn, schema, policy, edges = fixture()
        try:
            for case in selected:
                record = await case_result(case, conn, schema, policy, edges, config)
                records.append(record)
                report["modes"][mode]["summary"] = summary(records)
                checkpoint(output, report)
                print(json.dumps({"mode": mode, **record}), flush=True)
        finally:
            conn.close()
        report["modes"][mode]["complete"] = True
        checkpoint(output, report)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=(*MODES, "all"), default="all")
    parser.add_argument("--per-category", type=int, choices=range(1,21))
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    asyncio.run(run(MODES if args.mode=="all" else [args.mode], args.per_category, args.output))


if __name__ == "__main__":
    main()
