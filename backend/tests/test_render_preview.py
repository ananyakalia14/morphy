"""Free-host preview never exposes live routes or hosted inference."""
from fastapi.testclient import TestClient

from app.render_preview import app

client = TestClient(app)

def test_exact_route_allowlist(monkeypatch):
    monkeypatch.setenv("MORPHY_INFERENCE_ENABLED", "1")
    monkeypatch.setenv("MORPHY_HOSTED_BENCHMARK_ENABLED", "1")
    assert {route.path for route in app.routes} == {
        "/api/health", "/api/health/live", "/api/sample/schema",
        "/api/sample/generate", "/api/sample/query",
    }
    health = client.get("/api/health/live")
    assert health.status_code == 200
    assert health.json()["live_engine"] is False
    assert health.json()["hosted_inference"] is False
    assert health.headers["cache-control"] == "private, no-store"
    assert client.get("/api/sample/schema").json()["freeform_available"] is False
    for path in ("/api/v2/jobs", "/api/v2/mcp-remote", "/api/engine/databases", "/docs", "/openapi.json"):
        assert client.get(path).status_code == 404
    assert client.post("/api/sample/ask", json={"question":"test"}).status_code == 404

def test_curated_query_and_governed_policy():
    generated = client.post("/api/sample/generate", json={"question":"Revenue by product"})
    assert generated.status_code == 200
    result = client.post("/api/sample/query", json={"sql":generated.json()["sql"]})
    assert result.status_code == 200
    assert result.json()["row_count"] > 0
    assert result.headers["x-robots-tag"] == "noindex, nofollow"
    for sql in ("DROP TABLE customers", "SELECT email FROM customers"):
        blocked = client.post("/api/sample/query", json={"sql":sql})
        assert blocked.status_code == 422
    regions = client.post("/api/sample/query", json={"sql":"SELECT region FROM orders"})
    assert regions.status_code == 200
    assert {row[0] for row in regions.json()["rows"]} == {"APAC"}

def test_validation_does_not_echo_input():
    res = client.post("/api/sample/query", json={"sql":{"secret":"synthetic-private-value"}})
    assert res.status_code == 422
    assert "synthetic-private-value" not in res.text
