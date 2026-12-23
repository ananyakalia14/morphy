"""P0-05: v1 HTTP contract regression, using the shipped FastAPI app."""
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.engine import api

CONTRACTS = Path(__file__).resolve().parents[2] / "docs" / "contracts"
SNAPSHOT = json.loads((CONTRACTS / "openapi.v1.json").read_text(encoding="utf-8"))
CASES = json.loads((CONTRACTS / "fixtures.v1.json").read_text(encoding="utf-8"))["cases"]
OID = UUID("00000000-0000-4000-8000-000000000001")


def _operation_shape(document):
    # Compare request semantics rather than framework-generated summaries, titles
    # or response schema IDs. Unmodeled responses are covered by fixture tests.
    def resolve(schema):
        if "$ref" in schema:
            schema = document["components"]["schemas"][schema["$ref"].split("/")[-1]]
        return {
            "required": sorted(schema.get("required", [])),
            "properties": {
                name: {
                    key: val for key, val in value.items()
                    if key in {"type", "format", "minLength", "maxLength", "default", "writeOnly"}
                }
                for name, value in schema.get("properties", {}).items()
            },
        }

    return {
        (path, verb): {
            "parameters": sorted(
                (p["in"], p["name"], p.get("required", False),
                 p.get("schema", {}).get("type"), p.get("schema", {}).get("format"))
                for p in operation.get("parameters", [])
            ),
            "body": {
                content_type: resolve(content.get("schema", {}))
                for content_type, content in operation.get("requestBody", {}).get("content", {}).items()
            },
        }
        for path, methods in document["paths"].items()
        for verb, operation in methods.items()
    }


def test_v1_request_surface():
    # Additive endpoints allowed; removing/altering a legacy route is not.
    current = _operation_shape(app.openapi())
    baseline = _operation_shape(SNAPSHOT)
    for key, expected in baseline.items():
        assert key in current, f"Removed v1 operation: {key}"
        assert current[key] == expected, f"Changed v1 request contract: {key}"


@pytest.fixture
def fixture_client(monkeypatch):
    monkeypatch.setenv("MORPHY_INFERENCE_ENABLED", "0")
    original = dict(app.dependency_overrides)
    app.dependency_overrides[api.settings] = lambda: SimpleNamespace()
    app.dependency_overrides[api.identity] = lambda: OID
    source = "region,revenue,private_note\nWest,42,redacted\nNorth,31,redacted\nWest,8,redacted\n"
    policy = {"mode": "QUERY_ONLY", "table_columns": {"records": ["region", "revenue"]}, "row_rules": []}
    monkeypatch.setattr(api, "authorized_target", AsyncMock(return_value=(source, policy, OID, "csv-v1")))
    monkeypatch.setattr(api, "audit_query", AsyncMock())
    try:
        with TestClient(app) as client:
            yield client
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(original)


@pytest.mark.parametrize("case", CASES, ids=lambda c: c["name"])
def test_v1_response_fixtures(fixture_client, case):
    route = case["path"].replace("{database_id}", str(OID))
    response = fixture_client.request(case["method"], route, json=case["request"])
    assert response.status_code == case["status"]
    actual = response.json()
    expected = case["response"]
    assert expected.keys() <= actual.keys()
    for name, value in expected.items():
        if name == "elapsed_ms":
            assert isinstance(actual[name], (float, int)) and actual[name] >= 0
        elif name == "id":
            assert isinstance(actual[name], str) and actual[name]
        elif name == "sql":
            # Formatting/quoting can vary between supported sqlglot releases.
            assert isinstance(actual[name], str) and actual[name].strip()
        elif name == "detail" and case["name"] == "sample_denied":
            assert isinstance(actual[name], str) and actual[name]
        else:
            assert actual[name] == value


def test_v1_missing_bearer_is_denied():
    original = dict(app.dependency_overrides)
    app.dependency_overrides[api.settings] = lambda: SimpleNamespace()
    app.dependency_overrides.pop(api.identity, None)
    try:
        with TestClient(app) as client:
            r = client.get(f"/api/engine/databases/{OID}/schema")
        assert r.status_code == 401
        assert isinstance(r.json()["detail"], str)
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(original)
