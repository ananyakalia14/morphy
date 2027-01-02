"""Contract unit tests for the thin typed Python MORPHY SDK."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from uuid import uuid4

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from morphy_sdk import MorphyAPIError, MorphySDKClient


def test_url_and_secret_redaction_guards():
    with pytest.raises(ValueError):
        MorphySDKClient("http://remote.example.com")
    with pytest.raises(ValueError):
        MorphySDKClient("https://user:pass@remote.example.com")
    with pytest.raises(ValueError):
        MorphySDKClient("https://api.example.com?token=secret")

    client = MorphySDKClient("https://api.example.com", token="never-leak-token")
    assert "never-leak-token" not in repr(client)
    client.close()


def test_sdk_v1_v2_and_staged_provider_contracts():
    org_id = str(uuid4())
    db_id = str(uuid4())
    job_id = str(uuid4())
    exp_id = str(uuid4())

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/api/health":
            return httpx.Response(200, json={"status": "ready"})
        assert req.headers["authorization"] == "Bearer synth-token"
        if req.url.path == f"/api/engine/databases/{db_id}/schema":
            return httpx.Response(200, json={"dialect": "postgres", "tables": {"orders": {"id": "bigint"}}})
        if req.url.path == f"/api/engine/databases/{db_id}/generate":
            return httpx.Response(200, json={"sql": "SELECT id FROM orders", "requires_execution": True})
        if req.url.path == "/api/v2/jobs" and req.method == "POST":
            assert req.headers["idempotency-key"] == "sdk-key-0001"
            return httpx.Response(202, json={"id": job_id, "state": "QUEUED"})
        if req.url.path == f"/api/v2/jobs/{job_id}/results":
            return httpx.Response(200, json={"columns": ["id"], "rows": [[1]]})
        if req.url.path == "/api/v2/exports":
            return httpx.Response(201, json={"id": exp_id, "format": "csv"})
        if req.url.path == f"/api/v2/exports/{exp_id}/download":
            return httpx.Response(200, content=b"id\r\n1\r\n")
        if req.url.path == f"/api/v2/ai/workspaces/{org_id}/provider":
            if req.method == "PUT":
                body = json.loads(req.content)
                assert body["free_account_confirmed"] is True
                return httpx.Response(200, json={"configured": True, "status": "STORED_UNVERIFIED"})
            return httpx.Response(200, json={"configured": False, "inference_enabled": False})
        return httpx.Response(404, json={"detail": "Not found"})

    with MorphySDKClient(
        "http://127.0.0.1:8000", token="synth-token", transport=httpx.MockTransport(handler)
    ) as client:
        assert client.health()["status"] == "ready"
        assert "orders" in client.get_schema(db_id)["tables"]
        assert client.generate_query(db_id, "list orders")["requires_execution"] is True
        assert client.submit_job(org_id, db_id, "SELECT id FROM orders", idempotency_key="sdk-key-0001")["id"] == job_id
        assert client.get_job_results(job_id, org_id)["rows"] == [[1]]
        assert client.create_export(org_id, job_id, "csv")["id"] == exp_id
        assert client.download_export(exp_id, org_id) == b"id\r\n1\r\n"
        assert client.put_provider_settings(
            org_id, provider="groq", model="openai/gpt-oss-20b", api_key="fake-key", free_account_confirmed=True
        )["status"] == "STORED_UNVERIFIED"
        assert client.delete_provider_settings(org_id)["configured"] is False

        with pytest.raises(ValueError):
            client.put_provider_settings(
                org_id, provider="groq", model="openai/gpt-oss-20b", api_key="fake-key", free_account_confirmed=False
            )
        with pytest.raises(MorphyAPIError) as exc:
            client.get_job(str(uuid4()), org_id)
        assert exc.value.status_code == 404
