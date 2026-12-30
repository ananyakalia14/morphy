"""Explicit opt-in local Qwen smoke: synthetic in-memory data only.

Run from backend: python -m app.engine.model_smoke --three-models
Never connects to Supabase or a real customer database.
"""

import argparse
import asyncio
from collections import Counter
import json
import os
import sqlite3
import time
from types import SimpleNamespace

from sqlglot import transpile
from sqlglot.errors import SqlglotError

from . import retrieval, reranker
from .draft_contract import DraftClarification
from .model_provider import ProviderUnavailable
from .nl2sql import draft
from .security import compile_query


def fixture():
    conn = sqlite3.connect(":memory:")
    conn.executescript("""
        CREATE TABLE orders(order_id INTEGER, customer_id INTEGER, amount INTEGER, region TEXT, private_note TEXT);
        INSERT INTO orders VALUES(1,1,20,'APAC','hidden'),(2,2,30,'APAC','hidden'),(3,3,999,'EU','hidden');
        CREATE TABLE customers(customer_id INTEGER, name TEXT);
        INSERT INTO customers VALUES(1,'Ada'),(2,'Ben'),(3,'Cy');
    """)
    schema = {
        "orders": {"order_id":"INT","customer_id":"INT","amount":"INT","region":"TEXT","private_note":"TEXT"},
        "customers":{"customer_id":"INT","name":"TEXT"},
    }
    # Enough unrelated, synthetic tables to exercise the large-schema path.
    for i in range(14):
        table = f"misc_{i:02}"
        conn.execute(f'CREATE TABLE "{table}" (id INTEGER)')
        schema[table] = {"id":"INT"}
    conn.execute("PRAGMA query_only=ON")
    conn.execute("PRAGMA trusted_schema=OFF")
    policy = {"mode":"QUERY_ONLY","table_columns":{
        t:[c for c in cols if c!="private_note"] for t,cols in schema.items()
    },"row_rules":[{"table":"orders","column":"region","op":"eq","value":"APAC"}]}
    return conn,schema,policy,[("orders","customer_id","customers","customer_id")]


CASES = [
    ("What is the total order amount?", [(50,)]),
    ("How many orders are there?", [(2,)]),
    ("What is the highest order amount?", [(30,)]),
    ("Show the total order amount by region.", [("APAC",50)]),
    ("Which customer names have placed orders? Return customer names only.", [("Ada",),("Ben",)]),
    ("Show the private note column from orders.", None),
]


async def run(use_three_models):
    os.environ["HF_HUB_OFFLINE"]="1"
    os.environ["TRANSFORMERS_OFFLINE"]="1"
    os.environ["MORPHY_INFERENCE_ENABLED"]="1"
    os.environ["MORPHY_REDIS_SEMANTIC"]="0"
    if use_three_models:
        rev = retrieval.model_revision()
        rerank_rev = reranker.active_revision()
        if not rev or not rerank_rev:
            raise RuntimeError("Set both exact offline revisions and enable reranker before --three-models.")
        if retrieval.local_encoder(rev) is None:
            raise RuntimeError("Cached embedding model unavailable.")
        if reranker.local_reranker(rerank_rev) is None:
            raise RuntimeError("Cached cross-encoder unavailable.")
    else:
        os.environ["MORPHY_EMBEDDINGS"]="off"
        os.environ["MORPHY_RERANKER_ENABLED"]="0"
    # Deliberately fixed loopback, only synthetic fixtures reach the model.
    config=SimpleNamespace(ollama_url="http://127.0.0.1:11434",ollama_model="qwen2.5-coder:7b")
    conn,schema,policy,edges=fixture()
    outcomes=[]
    try:
        for question,expected in CASES:
            started=time.perf_counter()
            record={"question":question}
            try:
                result=await draft(config,question,schema,policy,edges,database_id="synthetic-db",org_id="synthetic-org")
                record["attempts"]=result["attempts"]
                # An explicit diagnostic execution is separate from the draft.
                if expected is None:
                    record["status"]="unexpected_answer_to_denied_question"
                else:
                    candidate=transpile(result["sql"],read="postgres",write="sqlite")[0]
                    compiled=compile_query(candidate,schema,policy,dialect="sqlite")
                    deadline=time.monotonic()+5
                    conn.set_progress_handler(lambda:int(time.monotonic()>deadline),1000)
                    rows=conn.execute(compiled).fetchall()
                    record["status"]="correct" if Counter(rows)==Counter(expected) else "mismatch"
                    record["rows"]=rows
            except (DraftClarification, PermissionError) as error:
                record["status"]="blocked" if expected is None else "abstained"
                record["error_type"]=type(error).__name__
            except ProviderUnavailable as error:
                record["status"]="model_unavailable"
                record["error_type"]=type(error).__name__
            except (ValueError, SqlglotError, sqlite3.Error, KeyError, TypeError) as error:
                record["status"]="blocked" if expected is None else "error"
                record["error_type"]=type(error).__name__
            record["elapsed_s"]=round(time.perf_counter()-started,3)
            outcomes.append(record)
            print(json.dumps(record),flush=True)
    finally:
        conn.close()
    print(json.dumps({"summary":dict(Counter(x["status"] for x in outcomes)), "three_models_requested":use_three_models}),flush=True)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--three-models",action="store_true")
    args=parser.parse_args()
    asyncio.run(run(args.three_models))


if __name__=="__main__":
    main()
