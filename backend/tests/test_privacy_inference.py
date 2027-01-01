import pytest

from app.engine.privacy_inference import simple_governed_projection
from app.engine.security import compile_query

SCHEMA={"customers":{"email":"text","city":"text","amount":"numeric"}}
POLICY={"mode":"QUERY_ONLY","table_columns":{"customers":["email","city","amount"]},"row_rules":[]}


def compile(sql,dialect,policy=POLICY):
    options={"source_schema":"fixture"} if dialect=="mysql" else {}
    return compile_query(sql,SCHEMA,policy,dialect=dialect,**options)


@pytest.mark.parametrize("dialect",["postgres","sqlite","mysql"])
def test_simple_direct_projection_supported(dialect):
    for sql in ("SELECT email AS contact, city FROM customers","SELECT * FROM customers"):
        assert simple_governed_projection(compile(sql,dialect),dialect)


@pytest.mark.parametrize("sql",[
    "SELECT email FROM customers WHERE amount>10",
    "SELECT email FROM customers ORDER BY amount",
    "SELECT email FROM customers LIMIT 5",
    "SELECT email FROM customers OFFSET 1",
    "SELECT DISTINCT email FROM customers",
    "SELECT email,COUNT(*) AS n FROM customers GROUP BY email",
    "SELECT LENGTH(email) AS n FROM customers",
    "SELECT email AS a,email AS b FROM customers",
    "SELECT c.email FROM customers c JOIN customers d ON c.city=d.city",
    "WITH c AS (SELECT email FROM customers) SELECT email FROM c",
    "SELECT email FROM customers UNION ALL SELECT email FROM customers",
])
def test_indirect_query_shapes_fail_closed(sql):
    assert not simple_governed_projection(compile(sql,"postgres"),"postgres")


def test_governed_row_predicate_is_conservatively_denied():
    policy={**POLICY,"row_rules":[{"table":"customers","column":"city","op":"eq","value":"synthetic"}]}
    assert not simple_governed_projection(compile("SELECT email FROM customers","sqlite",policy),"sqlite")


def test_malformed_uncompiled_and_modified_wrapper_denied():
    query=compile("SELECT email FROM customers","postgres")
    for bad in ("", "SELECT email FROM customers",query+"; SELECT 1",query.replace("LIMIT 1000","LIMIT 999"),
                query.replace('AS governed','AS other'),query.replace('"public"','"other"')):
        assert not simple_governed_projection(bad,"postgres")
