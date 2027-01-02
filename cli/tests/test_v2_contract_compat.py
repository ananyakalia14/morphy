"""Compatibility tests verifying MorphyClient against v2 jobs, results, and exports contracts."""

from __future__ import annotations

import json
from uuid import uuid4

import httpx
import pytest

from morphy_cli.client import EngineError, MorphyClient


def _wire_mock(client: MorphyClient, handler) -> None:
    client._http = httpx.Client(
        base_url=client.base_url,
        transport=httpx.MockTransport(handler),
        timeout=30.0,
        follow_redirects=False,
    )


def test_cli_v2_jobs_results_exports_full_contract():
    org_id = str(uuid4())
    db_id = str(uuid4())
    job_id = str(uuid4())
    export_id = str(uuid4())
    seen: list[tuple[str, str, dict, dict, dict | None]] = []
    poll_state = {"calls": 0}

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content) if req.content else None
        seen.append((req.method, req.url.path, dict(req.url.params), dict(req.headers), body))
        assert req.headers.get("authorization") == "Bearer test-token"

        if req.method == "POST" and req.url.path == "/api/v2/jobs":
            assert "idempotency-key" in req.headers
            assert body == {"org_id": org_id, "database_id": db_id, "sql": "SELECT 1", "max_result_bytes": 4096}
            return httpx.Response(202, json={"id": job_id, "org_id": org_id, "database_id": db_id, "state": "QUEUED"})
        if req.method == "GET" and req.url.path == "/api/v2/jobs":
            assert req.url.params["org_id"] == org_id
            assert req.url.params["limit"] == "10" and req.url.params["offset"] == "0"
            return httpx.Response(200, json={"jobs": [{"id": job_id, "state": "QUEUED"}]})
        if req.method == "GET" and req.url.path == f"/api/v2/jobs/{job_id}":
            poll_state["calls"] += 1
            st = "RUNNING" if poll_state["calls"] == 1 else "SUCCEEDED"
            return httpx.Response(200, json={"id": job_id, "state": st})
        if req.method == "POST" and req.url.path == f"/api/v2/jobs/{job_id}/cancel":
            assert req.url.params["org_id"] == org_id
            return httpx.Response(200, json={"id": job_id, "state": "CANCELLED", "cancel_requested": True})
        if req.method == "GET" and req.url.path == f"/api/v2/jobs/{job_id}/results":
            assert req.url.params["org_id"] == org_id
            return httpx.Response(
                200,
                json={"columns": ["n"], "rows": [[1]], "row_count": 1},
                headers={"Cache-Control": "private, no-store"},
            )
        if req.method == "POST" and req.url.path == "/api/v2/exports":
            assert body == {"org_id": org_id, "job_id": job_id, "format": "csv"}
            return httpx.Response(
                201,
                json={"id": export_id, "job_id": job_id, "format": "csv", "status": "AVAILABLE_ON_DEMAND"},
            )
        if req.method == "GET" and req.url.path == f"/api/v2/exports/{export_id}/download":
            assert req.url.params["org_id"] == org_id
            return httpx.Response(200, content=b"n\r\n1\r\n", headers={"Content-Type": "text/csv"})
        return httpx.Response(404, json={"detail": "Unexpected route"})

    client = MorphyClient("http://127.0.0.1:8000", token="test-token")
    _wire_mock(client, handler)
    try:
        sub = client.submit_job(org_id, db_id, "SELECT 1", idempotency_key="compat-key-1", max_result_bytes=4096)
        assert sub["state"] == "QUEUED"
        assert client.list_jobs(org_id, limit=10, offset=0)["jobs"][0]["id"] == job_id
        polled = client.poll_job(job_id, org_id, interval_s=0.0, max_wait_s=5.0)
        assert polled["state"] == "SUCCEEDED" and poll_state["calls"] == 2
        assert client.cancel_job(job_id, org_id)["cancel_requested"] is True
        assert client.get_job_results(job_id, org_id)["rows"] == [[1]]
        exp = client.create_export(org_id, job_id, "csv")
        assert exp["id"] == export_id
        assert client.download_export(export_id, org_id) == b"n\r\n1\r\n"
    finally:
        client.close()


def test_cli_v2_validation_disabled_503_and_error_codes():
    org_id, db_id, job_id, exp_id = str(uuid4()), str(uuid4()), str(uuid4()), str(uuid4())
    client = MorphyClient("http://127.0.0.1:8000", token="test-token")
    try:
        # Invalid Idempotency-Key / export format / UUID rejected client-side.
        with pytest.raises(ValueError):
            client.submit_job(org_id, db_id, "SELECT 1", idempotency_key="short")
        with pytest.raises(ValueError):
            client.submit_job(org_id, db_id, "SELECT 1", idempotency_key="has space key")
        with pytest.raises(ValueError):
            client.create_export(org_id, job_id, "xlsx")
        with pytest.raises(ValueError):
            client.get_job("not-a-uuid", org_id)

        # Disabled 503 / conflict 409 / unauthorized 401 / denied 404 surfaced cleanly.
        for code in (401, 403, 404, 409, 422, 503):
            _wire_mock(client, lambda req, c=code: httpx.Response(c, json={"detail": f"err-{c}"}))
            with pytest.raises(EngineError) as exc:
                client.get_job(job_id, org_id)
            assert exc.value.status_code == code

        # Export max_bytes guard rejects oversized download.
        _wire_mock(client, lambda req: httpx.Response(200, content=b"x" * 100))
        with pytest.raises(EngineError) as exc_big:
            client._request_bytes(f"/api/v2/exports/{exp_id}/download", params={"org_id": org_id}, max_bytes=32)
        assert exc_big.value.status_code == 413
    finally:
        client.close()


def test_cli_v2_matches_live_backend_503_when_flags_off(monkeypatch):
    """Verify MorphyClient talks cleanly to the real PR #89 FastAPI app with feature flags off."""
    import sys
    from pathlib import Path

    backend_dir = str(Path(__file__).resolve().parents[2] / "backend")
    if backend_dir not in sys.path:
        sys.path.insert(0, backend_dir)
    pytest.importorskip("fastapi")
    from app.main import app

    monkeypatch.delenv("MORPHY_JOBS_ENABLED", raising=False)
    monkeypatch.delenv("MORPHY_RESULTS_ENABLED", raising=False)

    org_id, db_id, job_id, exp_id = str(uuid4()), str(uuid4()), str(uuid4()), str(uuid4())
    from fastapi.testclient import TestClient

    client = MorphyClient("http://127.0.0.1:8000", token="test-token")
    client._http = TestClient(app)  # type: ignore[assignment]
    try:
        for fn in (
            lambda: client.submit_job(org_id, db_id, "SELECT 1", idempotency_key="valid-key-123"),
            lambda: client.list_jobs(org_id),
            lambda: client.get_job(job_id, org_id),
            lambda: client.cancel_job(job_id, org_id),
            lambda: client.get_job_results(job_id, org_id),
            lambda: client.create_export(org_id, job_id, "csv"),
            lambda: client.download_export(exp_id, org_id),
        ):
            with pytest.raises(EngineError) as exc:
                fn()
            assert exc.value.status_code == 503
    finally:
        client._http.close()
