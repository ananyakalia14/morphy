"""Live validation responses must never echo submitted secrets or query text."""
from types import SimpleNamespace
from uuid import UUID

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.engine import api

SOURCE_ID = "00000000-0000-4000-8000-000000000001"
BASE = f"/api/engine/databases/{SOURCE_ID}"
MARKER = "SYNTHETIC_PRIVATE_MARKER"


@pytest.fixture
def client():
    original = dict(app.dependency_overrides)
    app.dependency_overrides[api.settings] = lambda: SimpleNamespace()
    app.dependency_overrides[api.identity] = lambda: UUID(SOURCE_ID)
    try:
        with TestClient(app) as c:
            yield c
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(original)


@pytest.mark.parametrize(
    "method,path,body,field",
    [
        ("PUT", "/connection", {"uri": "postgresql://user:" + MARKER + "@example.test/db?" + "x" * 2049}, "uri"),
        ("PUT", "/connection", {"uri": {"password": MARKER}}, "uri"),
        ("POST", "/query", {"sql": MARKER + "x" * 12000}, "sql"),
        ("POST", "/generate", {"question": MARKER + "x" * 2000}, "question"),
    ],
)
def test_live_validation_redacts_input(client, method, path, body, field):
    response = client.request(method, BASE + path, json=body)
    assert response.status_code == 422
    assert MARKER not in response.text
    detail = response.json()["detail"]
    assert detail and detail[0]["loc"] == ["body", field]
    for item in detail:
        assert set(item) == {"type", "loc", "msg"}
        assert isinstance(item["msg"], str) and item["msg"]


def test_live_malformed_json_redacts_input(client):
    response = client.put(BASE + "/connection", content='{"uri":"' + MARKER, headers={"Content-Type": "application/json"})
    assert response.status_code == 422
    assert MARKER not in response.text
    assert all(set(item) == {"type", "loc", "msg"} for item in response.json()["detail"])


def test_validations_remain_scoped_to_live_engine(client):
    response = client.post("/api/sample/query", json={"sql": ""})
    assert response.status_code == 422
    assert isinstance(response.json()["detail"], list)
