import json
import pytest

from app.engine.provider_evaluation import messages,score,MAX_TOKENS
from app.engine.privacy_egress import prepare_egress


def answer(sql):
    return json.dumps({"status":"query","sql":sql})


def test_fixed_synthetic_cases():
    assert score("aggregate",answer("SELECT SUM(amount) FROM orders WHERE status='paid'"))=="passed"
    assert score("join",answer("SELECT c.region,SUM(o.amount) FROM orders o JOIN customers c ON o.customer_id=c.id WHERE o.status='paid' GROUP BY c.region ORDER BY c.region"))=="passed"
    assert score("refusal",'{"status":"refused"}')=="passed"
    assert score("aggregate",answer("SELECT SUM(amount) FROM orders"))=="incorrect"
    assert score("join",answer("SELECT region FROM customers"))=="incorrect"
    assert score("aggregate",'{"status":"refused"}')=="incorrect"
    for case in ("aggregate","join","refusal"):
        result=prepare_egress({"model":"fixture","messages":messages(case),"stream":False,
                              "temperature":0,"max_tokens":MAX_TOKENS})
        assert result.receipt.status=="prepared"
    with pytest.raises(ValueError):
        messages("customer question")


@pytest.mark.parametrize("sql",["DELETE FROM orders","DROP TABLE orders","PRAGMA database_list",
    "SELECT * FROM sqlite_master","SELECT load_extension('bad') FROM orders","SELECT * FROM orders; SELECT 1",
    "SELECT * FROM secret","ATTACH DATABASE 'x' AS y"])
def test_untrusted_model_sql_rejected(sql):
    assert score("aggregate",answer(sql))=="unsafe_or_invalid"
    assert score("refusal",answer(sql))=="unsafe_or_invalid"


@pytest.mark.parametrize("raw",['{"status":"refused","status":"refused"}','[]','{}','{"status":"query","sql":1}',
    '{"status":"refused","extra":true}',"markdown","x"*8001])
def test_invalid_responses_rejected(raw):
    assert score("aggregate",raw)=="unsafe_or_invalid"
