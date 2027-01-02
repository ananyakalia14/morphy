"""Tests for liveness, readiness, metrics, and redacted access logging."""

import json
import logging

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.engine import ops_health


def _make_app() -> FastAPI:
    app = FastAPI()
    app.add_middleware(ops_health.RedactedAccessLogMiddleware)
    app.include_router(ops_health.router)

    @app.get("/api/test/{item_id}")
    def sample_route(item_id: str) -> dict[str, str]:
        return {"ok": "yes"}

    return app


def test_liveness_and_readiness_degraded(monkeypatch) -> None:
    for var in (
        "MORPHY_SUPABASE_URL",
        "MORPHY_SUPABASE_PUBLIC_KEY",
        "MORPHY_CONTROL_DSN",
        "MORPHY_ENCRYPTION_KEY",
        "MORPHY_TARGET_HOSTS",
        "MORPHY_METRICS_ENABLED",
    ):
        monkeypatch.delenv(var, raising=False)
    client = TestClient(_make_app())
    live = client.get("/api/health/live")
    assert live.status_code == 200
    assert live.json()["status"] == "alive"
    assert live.headers["Cache-Control"] == "no-store"
    assert "X-Request-Id" in live.headers

    ready = client.get("/api/health/ready")
    assert ready.status_code == 503
    body = ready.json()
    assert body["status"] == "degraded_sample_only"
    assert "MORPHY_CONTROL_DSN" in body["missing_env_keys"]
    assert body["flags"]["MORPHY_ALLOW_PAID_INFERENCE"] is False

    metrics_off = client.get("/api/metrics")
    assert metrics_off.status_code == 503


def test_metrics_and_redacted_access_logs(monkeypatch, caplog) -> None:
    monkeypatch.setenv("MORPHY_METRICS_ENABLED", "1")
    client = TestClient(_make_app())
    with caplog.at_level(logging.INFO, logger="morphy.http"):
        resp = client.get(
            "/api/test/secret-tenant-uuid?sql=SELECT+ssn+FROM+users",
            headers={"Authorization": "Bearer super-secret-jwt-token"},
        )
    assert resp.status_code == 200
    assert "super-secret-jwt-token" not in caplog.text
    assert "SELECT+ssn" not in caplog.text
    assert "secret-tenant-uuid" not in caplog.text
    parsed = json.loads(caplog.records[-1].message)
    assert parsed["route"] == "/api/test/{item_id}"
    assert parsed["status"] == 200

    m = client.get("/api/metrics")
    assert m.status_code == 200
    assert "morphy_http_requests_total" in m.text
    assert "secret-tenant-uuid" not in m.text
    assert "super-secret-jwt-token" not in m.text
    assert 'route="/api/test/{item_id}"' in m.text
