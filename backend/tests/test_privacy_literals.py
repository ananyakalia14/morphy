import asyncio
import json
import re
import sqlite3
from types import SimpleNamespace

import pytest
from sqlglot import parse_one, exp

from app.engine import nl2sql
from app.engine.privacy_literals import mask_question, MaskingError, PREFIX


def token_for(masking):
    return masking.mapping[0][0]


def test_exact_filter_restores_quoted_value_without_injection():
    value = "O'Connor"
    masking = mask_question("Orders for O'Connor", (value,))
    token = token_for(masking)
    assert value not in masking.question
    assert value not in repr(masking)
    sql = masking.restore(f"SELECT id FROM customers WHERE name = '{token}'")
    assert next(parse_one(sql, read="postgres").find_all(exp.Literal)).this == value
    with sqlite3.connect(":memory:") as db:
        db.execute("CREATE TABLE customers(id INT,name TEXT)")
        db.executemany("INSERT INTO customers VALUES (?,?)", [(1,value),(2,"Other")])
        assert db.execute(sql).fetchall() == [(1,)]


@pytest.mark.parametrize("template", [
    "SELECT '{token}' FROM customers",
    "SELECT id FROM customers WHERE name LIKE '{token}'",
    "SELECT id FROM customers WHERE name = '{token}x'",
    "SELECT id FROM customers WHERE name = '{token}' OR id = 2",
    "SELECT id FROM customers WHERE NOT name = '{token}'",
    "SELECT id FROM customers WHERE '{token}' = name",
    "SELECT id FROM customers WHERE name = '{token}' AND name = '{token}'",
    "SELECT id FROM customers WHERE id = 2",
    "SELECT id FROM customers WHERE name = '{token}' /* {token} */",
    "SELECT id FROM orders WHERE NOT EXISTS (SELECT 1 FROM customers WHERE name = '{token}')",
    "SELECT id FROM orders EXCEPT SELECT id FROM orders WHERE name = '{token}'",
    "WITH c AS (SELECT id FROM customers WHERE name = '{token}') SELECT id FROM c",
])
def test_unsafe_token_uses_rejected(template):
    mask = mask_question("Orders for Ada", ("Ada",))
    with pytest.raises(MaskingError):
        mask.restore(template.format(token=token_for(mask)))


@pytest.mark.parametrize("question", [
    "Orders for ADA", "Orders for Ａｄａ", "Orders for A\u200bda", "Orders for Ada_Smith", "Orders for AdaSmith",
    "Orders for Ada and fixture@example.invalid", "password: synthetic-value",
    "Orders for morphy_mask_aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
])
def test_variants_unclassified_or_credentials_fail_closed(question):
    with pytest.raises(MaskingError):
        mask_question(question, ("Ada",))


def test_request_scope_and_known_values_not_in_any_message():
    a = mask_question("Orders for Ada", ("Ada",))
    b = mask_question("Orders for Ada", ("Ada",))
    assert token_for(a) != token_for(b)
    with pytest.raises(MaskingError):
        a.restore(f"SELECT id FROM customers WHERE name = '{token_for(b)}'")
    with pytest.raises(MaskingError):
        a.verify_messages([{"role":"system","content":"Name: Ada"}])


def test_actual_draft_pipeline_masks_and_compiles(monkeypatch):
    schema={"customers":{"id":"INT","name":"TEXT","private":"TEXT"}}
    policy={"mode":"QUERY_ONLY","table_columns":{"customers":["id","name"]}}
    async def context(*args,**kwargs):
        return {"customers":{"id":"INT","name":"TEXT"}}, []
    monkeypatch.setattr(nl2sql,"retrieve_context",context)
    glossary=nl2sql.Glossary({"customers":{"id":"INT","name":"TEXT"}},[])
    table=glossary.tables["customers"]
    id_col=glossary.columns["customers"]["id"]
    name_col=glossary.columns["customers"]["name"]
    class Provider:
        name="mock"
        def __init__(self):
            self.calls=[]
        async def complete(self,messages):
            assert all("Ada" not in m["content"] for m in messages)
            self.calls.append(messages)
            token=re.search(PREFIX+r"[a-p]{32}",messages[1]["content"]).group()
            sql=f"SELECT {id_col} FROM {table} WHERE {name_col} = '{token}'"
            return json.dumps({"kind":"sql","sql":sql})

    provider=Provider()
    res=asyncio.run(nl2sql.draft(SimpleNamespace(),"Find customer id for Ada",schema,policy,[],
        provider=provider,synthetic_sensitive_values=("Ada",)))
    assert res["masked_literals"]==1 and res["attempts"]==1
    assert "Ada" in res["sql"] and PREFIX not in res["sql"]
    assert len(provider.calls)==1
    assert "private" not in provider.calls[0][0]["content"]


def test_masked_http_receipt_and_governed_execution(monkeypatch):
    import httpx
    from hashlib import sha256
    from app.engine import hosted_benchmark_provider as hosted
    from app.engine.security import compile_query

    monkeypatch.setenv("MORPHY_HOSTED_BENCHMARK_ENABLED","1")
    monkeypatch.setenv("MORPHY_BENCHMARK_FREE_ACCOUNT_CONFIRMED","1")
    monkeypatch.setenv("MORPHY_GROQ_API_KEY","fixture-secret")
    monkeypatch.delenv("VERCEL",raising=False)
    schema={"customers":{"id":"INT","name":"TEXT","region":"TEXT"}}
    policy={"mode":"QUERY_ONLY","table_columns":{"customers":["id","name"]},
            "row_rules":[{"table":"customers","column":"region","op":"eq","value":"APAC"}]}
    allowed={"customers":{"id":"INT","name":"TEXT"}}
    async def context(*args,**kwargs):
        return allowed, []
    monkeypatch.setattr(nl2sql,"retrieve_context",context)
    glossary=nl2sql.Glossary(allowed,[])
    table=glossary.tables["customers"]
    id_col=glossary.columns["customers"]["id"]
    name_col=glossary.columns["customers"]["name"]
    events, previews, requests = [], [], []
    def respond(req):
        requests.append(req.content)
        assert b"Ada" not in req.content
        body=json.loads(req.content)
        token=re.search(PREFIX+r"[a-p]{32}",body["messages"][1]["content"]).group()
        sql=f"SELECT {id_col} FROM {table} WHERE {name_col} = '{token}'"
        return httpx.Response(200,json={"choices":[{"message":{"content":json.dumps({"kind":"sql","sql":sql})}}]})
    http_client=httpx.AsyncClient
    monkeypatch.setattr(hosted.httpx,"AsyncClient",lambda **kw:http_client(transport=httpx.MockTransport(respond),**kw))
    provider=hosted.create_benchmark_provider("groq","openai/gpt-oss-20b",
        receipt_sink=events.append,synthetic_preview_sink=lambda rid,body:previews.append((rid,body)))
    result=asyncio.run(nl2sql.draft(SimpleNamespace(),"Find customer id for Ada",schema,policy,[],
        provider=provider,synthetic_sensitive_values=("Ada",)))
    assert len(requests)==1 and previews==[(events[-1].receipt_id,requests[0])]
    assert events[-1].payload_sha256==sha256(requests[0]).hexdigest()
    assert events[-1].status=="http_response_received"
    assert result["masked_literals"]==1 and "Ada" in result["sql"]
    governed=compile_query(result["sql"],schema,policy,dialect="sqlite")
    with sqlite3.connect(":memory:") as db:
        db.execute("CREATE TABLE customers(id INT,name TEXT,region TEXT)")
        db.executemany("INSERT INTO customers VALUES (?,?,?)",
                       [(1,"Ada","APAC"),(2,"Ada","EU"),(3,"Ben","APAC")])
        db.execute("PRAGMA query_only=ON")
        assert db.execute(governed).fetchall()==[(1,)]
