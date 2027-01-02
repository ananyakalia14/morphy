import json

import pytest

from app.engine import privacy_assessment as pa, privacy_results as pr
from app.engine.security import compile_query

SCHEMA = {"customers": {"email": "text", "city": "text", "amount": "numeric"}}
POLICY = {"mode": "QUERY_ONLY", "table_columns": {"customers": ["email", "city", "amount"]},
          "row_rules": [{"table": "customers", "column": "city", "op": "eq", "value": "private"}]}


def analyze(sql, dialect="postgres", schema=SCHEMA):
    compiled = compile_query(sql, schema, POLICY, dialect=dialect)
    return pa.assess_query(compiled, schema, dialect=dialect, source_id="local-test")


@pytest.mark.parametrize("dialect", ["postgres", "sqlite"])
def test_governed_alias_and_calculation_inherit_sensitivity(dialect):
    report = analyze("SELECT email AS innocent, LENGTH(email) AS metric, city FROM customers", dialect)
    assert len(report.columns) == 3
    assert report.columns[0].category == "PII"
    assert report.columns[1].category == "PII"
    assert report.columns[2].category == "NONE"
    assert report.columns[0].direct and report.columns[2].direct
    assert not report.columns[1].direct
    assert "email" not in repr(report)
    assert "private" not in repr(report)


def test_unknown_and_case_collisions_fail_closed():
    result = pa.assess_query("SELECT missing FROM customers", SCHEMA, dialect="postgres", source_id="x")
    assert not result.complete
    assert not pa.assess_query("SELECT email FROM customers", {"customers": {"Email": "text", "email": "text"}},
                               dialect="postgres", source_id="x").complete


def test_assessment_failure_and_limits_are_unavailable(monkeypatch):
    def broken(*args, **kwargs):
        raise RuntimeError("never expose raw schema or SQL")
    monkeypatch.setattr(pa, "classify_schema", broken)
    assert pa.assess_query("SELECT email FROM customers", SCHEMA, dialect="postgres", source_id="x") == pa.PrivacyAssessment()
    assert pa.assess_query("x" * (pa.MAX_SQL_BYTES + 1), SCHEMA, dialect="postgres", source_id="x") == pa.PrivacyAssessment()


def test_complete_advisory_never_releases_rows_or_shape():
    report = analyze("SELECT city FROM customers")
    assert report.complete
    payload = json.dumps({"columns": ["city"], "rows": [["private"]], "row_count": 1}).encode()
    other = json.dumps({"columns": ["x", "y"], "rows": [], "row_count": 0}).encode()
    expected = pr.protect_result(payload)
    for assessment in (None, report, pa.PrivacyAssessment(), {"complete": True}):
        assert pr.protect_assessed_result(payload, assessment) == expected
        assert pr.protect_assessed_result(other, assessment) == expected
