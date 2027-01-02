"""Security and Streamable HTTP protocol tests for backend/app/mcp_http.py."""
from __future__ import annotations

import json
from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient
import httpx
import pytest

from app import mcp_http
from app.mcp_server import _WITHHELD_BODY, _WITHHELD_DIGEST, _PRIVACY_POLICY, tool_readiness_catalog


def _build_app() -> FastAPI:
    app = FastAPI()
    app.include_router(mcp_http.router)
    return app


def _clear_env(monkeypatch):
    monkeypatch.setattr(mcp_http, "_SESSIONS", {})
    for key in (
        "VERCEL",
        "MORPHY_MCP_REMOTE_ENABLED",
        "MORPHY_MCP_REMOTE_ALLOWED_ORIGINS",
        "MORPHY_MCP_ENGINE_URL",
        "MORPHY_MCP_SOURCE_IDS",
        "MORPHY_MCP_DISCOVERY_ENABLED",
        "MORPHY_MCP_DISCOVERY_SOURCES",
        "MORPHY_MCP_VALIDATION_ENABLED",
        "MORPHY_MCP_VALIDATION_SOURCES",
        "MORPHY_MCP_RESULT_TOOLS_ENABLED",
        "MORPHY_MCP_RESULT_JOBS",
        "MORPHY_MCP_EXECUTION_ENABLED",
        "MORPHY_MCP_EXECUTION_SOURCES",
        "MORPHY_MCP_FEDERATION_ENABLED",
        "MORPHY_MCP_FEDERATION_SOURCES",
        "MORPHY_MCP_JOB_SUBMIT_ENABLED",
        "MORPHY_MCP_JOB_SOURCES",
        "MORPHY_MCP_EXPORT_ENABLED",
        "MORPHY_MCP_EXPORT_JOBS",
    ):
        monkeypatch.delenv(key, raising=False)


def _rpc(method: str, params: dict | None = None, req_id=1) -> dict:
    body: dict = {"jsonrpc": "2.0", "method": method}
    if req_id is not None:
        body["id"] = req_id
    if params is not None:
        body["params"] = params
    return body


def test_remote_disabled_by_default_and_on_vercel(monkeypatch):
    _clear_env(monkeypatch)
    client = TestClient(_build_app())
    headers = {"Authorization": "Bearer actor-a-token"}
    assert client.get("/api/v2/mcp-remote/health", headers=headers).status_code == 503
    assert client.post("/api/v2/mcp-remote/message", json=_rpc("initialize"), headers=headers).status_code == 503
    assert client.delete("/api/v2/mcp-remote/session", headers=headers).status_code == 503

    monkeypatch.setenv("MORPHY_MCP_REMOTE_ENABLED", "1")
    monkeypatch.setenv("VERCEL", "1")
    assert client.get("/api/v2/mcp-remote/health", headers=headers).status_code == 503


def test_auth_origin_and_payload_limits(monkeypatch):
    _clear_env(monkeypatch)
    monkeypatch.setenv("MORPHY_MCP_REMOTE_ENABLED", "1")
    monkeypatch.setenv("MORPHY_MCP_REMOTE_ALLOWED_ORIGINS", "https://app.morphy.local")
    source = str(uuid4())
    monkeypatch.setenv("MORPHY_MCP_SOURCE_IDS", source)
    app = _build_app()
    client = TestClient(app)

    # Missing / malformed bearer tokens -> 401
    for bad in ({}, {"Authorization": "Basic abc"}, {"Authorization": "Bearer "}, {"Authorization": "Bearer bad token"}):
        assert client.post("/api/v2/mcp-remote/message", json=_rpc("initialize"), headers=bad).status_code == 401

    # Custom verifier rejection -> 401
    app.state.mcp_http_token_verifier = lambda tok: tok == "valid-actor-token"
    assert (
        client.post(
            "/api/v2/mcp-remote/message",
            json=_rpc("initialize"),
            headers={"Authorization": "Bearer revoked-token"},
        ).status_code
        == 401
    )

    # Untrusted browser Origin -> 403
    for origin in ("https://evil.example", "http://app.morphy.local", "https://app.morphy.local/path"):
        res = client.post(
            "/api/v2/mcp-remote/message",
            json=_rpc("initialize"),
            headers={"Authorization": "Bearer valid-actor-token", "Origin": origin},
        )
        assert res.status_code == 403

    # Oversized payload (> 64 KB) -> 413
    oversized = json.dumps(_rpc("initialize", {"pad": "x" * 70_000}))
    res_big = client.post(
        "/api/v2/mcp-remote/message",
        content=oversized,
        headers={
            "Authorization": "Bearer valid-actor-token",
            "Content-Type": "application/json",
        },
    )
    assert res_big.status_code == 413

    # Batch array rejected -> 400
    res_batch = client.post(
        "/api/v2/mcp-remote/message",
        json=[_rpc("ping")],
        headers={"Authorization": "Bearer valid-actor-token"},
    )
    assert res_batch.status_code == 400


def test_streamable_http_lifecycle_sse_and_session_hijack_blocked(monkeypatch):
    _clear_env(monkeypatch)
    org, source, receipt, job = (uuid4() for _ in range(4))
    monkeypatch.setenv("MORPHY_MCP_REMOTE_ENABLED", "1")
    monkeypatch.setenv("MORPHY_MCP_REMOTE_ALLOWED_ORIGINS", "https://app.morphy.local")
    monkeypatch.setenv("MORPHY_MCP_SOURCE_IDS", str(source))
    monkeypatch.setenv("MORPHY_MCP_DISCOVERY_ENABLED", "1")
    monkeypatch.setenv("MORPHY_MCP_DISCOVERY_SOURCES", f"{org}/{source}")
    monkeypatch.setenv("MORPHY_MCP_VALIDATION_ENABLED", "1")
    monkeypatch.setenv("MORPHY_MCP_VALIDATION_SOURCES", f"{org}/{source}")
    monkeypatch.setenv("MORPHY_MCP_RESULT_TOOLS_ENABLED", "1")
    monkeypatch.setenv("MORPHY_MCP_RESULT_JOBS", f"{org}/{source}/{job}")
    monkeypatch.setenv("MORPHY_MCP_EXECUTION_ENABLED", "1")
    monkeypatch.setenv("MORPHY_MCP_EXECUTION_SOURCES", f"{org}/{source}")
    monkeypatch.setenv("MORPHY_MCP_EXPORT_ENABLED", "1")
    monkeypatch.setenv("MORPHY_MCP_EXPORT_JOBS", f"{org}/{source}/{job}")

    seen_auth = []

    def handler(req):
        seen_auth.append(req.headers.get("authorization"))
        if req.url.path == f"/api/engine/databases/{source}/schema":
            return httpx.Response(
                200,
                json={"dialect": "postgres", "tables": {"orders": {"id": "bigint", "amount": "numeric"}}},
            )
        if req.url.path == f"/api/engine/databases/{source}/generate":
            return httpx.Response(
                200,
                json={"sql": "SELECT SUM(amount) FROM orders", "requires_execution": True},
            )
        if req.url.path == f"/api/v2/jobs/{job}":
            return httpx.Response(
                200,
                json={
                    "id": str(job),
                    "org_id": str(org),
                    "database_id": str(source),
                    "state": "SUCCEEDED",
                    "cancel_requested": False,
                },
            )
        if req.url.path == f"/api/v2/jobs/{job}/privacy-preview":
            return httpx.Response(
                200,
                content=_WITHHELD_BODY,
                headers={
                    "X-Morphy-Privacy-Policy": _PRIVACY_POLICY,
                    "X-Morphy-Privacy-SHA256": _WITHHELD_DIGEST,
                    "X-Morphy-Privacy-Receipt-ID": str(receipt),
                },
            )
        return httpx.Response(404, json={"detail": "secret-backend-detail"})

    orig = httpx.AsyncClient
    monkeypatch.setattr(
        "app.mcp_server.httpx.AsyncClient",
        lambda **kw: orig(transport=httpx.MockTransport(handler), **kw),
    )

    client = TestClient(_build_app())
    actor_a = {
        "Authorization": "Bearer actor-a-secret-token",
        "Origin": "https://app.morphy.local",
        "MCP-Protocol-Version": "2025-06-18",
    }

    # Capability discovery health check
    health = client.get("/api/v2/mcp-remote/health", headers=actor_a)
    assert health.status_code == 200
    hdata = health.json()
    assert hdata["remote_disabled_tools"] == ["execute_query", "export_results", "get_results"]
    assert len(hdata["tools_readiness"]) == 15
    assert "actor-a-secret-token" not in health.text

    # 1. initialize
    init = client.post(
        "/api/v2/mcp-remote",
        json=_rpc("initialize", {"protocolVersion": "2025-06-18"}),
        headers=actor_a,
    )
    assert init.status_code == 200
    sid = init.headers["Mcp-Session-Id"]
    assert sid
    assert init.headers["MCP-Protocol-Version"] == "2025-06-18"
    assert "actor-a-secret-token" not in json.dumps(mcp_http._SESSIONS[sid].__dict__)
    session_headers = {**actor_a, "Mcp-Session-Id": sid}

    # 2. notifications/initialized -> 202
    notif = client.post(
        "/api/v2/mcp-remote/message",
        json=_rpc("notifications/initialized", req_id=None),
        headers=session_headers,
    )
    assert notif.status_code == 202

    # 3. ping with SSE Accept negotiation
    ping = client.post(
        "/api/v2/mcp-remote/message",
        json=_rpc("ping", req_id=2),
        headers={**session_headers, "Accept": "text/event-stream"},
    )
    assert ping.status_code == 200
    assert "text/event-stream" in ping.headers["content-type"]
    assert "event: message" in ping.text and '"id":2' in ping.text

    # 4. tools/list contains enabled tools + disabled remote stubs, NO approve tools
    listed = client.post("/api/v2/mcp-remote/message", json=_rpc("tools/list", req_id=3), headers=session_headers)
    assert listed.status_code == 200
    tool_names = {t["name"] for t in listed.json()["result"]["tools"]}
    assert {
        "get_schema",
        "generate_query",
        "list_workspaces",
        "list_data_sources",
        "search_schema",
        "validate_query",
        "get_job_status",
        "get_privacy_preview",
        "get_privacy_receipt",
        "get_data_lineage",
        "execute_query",
        "get_results",
        "export_results",
    }.issubset(tool_names)
    assert not any("approve" in n for n in tool_names)

    # 5. tools/call works for get_schema and get_data_lineage using request bearer token
    call_schema = client.post(
        "/api/v2/mcp-remote/message",
        json=_rpc("tools/call", {"name": "get_schema", "arguments": {"source_id": str(source)}}, req_id=4),
        headers=session_headers,
    )
    assert call_schema.status_code == 200
    assert call_schema.json()["result"]["isError"] is False
    assert seen_auth[-1] == "Bearer actor-a-secret-token"

    # 6. execute_query, get_results, export_results fail closed over remote HTTP
    for tool_name, expected_code, args in (
        (
            "execute_query",
            "execution_disabled_pending_remote_authorization",
            {"org_id": str(org), "source_id": str(source), "sql": "SELECT 1", "human_approval_id": str(uuid4())},
        ),
        (
            "get_results",
            "results_disabled_pending_remote_authorization",
            {"org_id": str(org), "source_id": str(source), "job_id": str(job)},
        ),
        (
            "export_results",
            "export_disabled_pending_remote_authorization",
            {
                "org_id": str(org),
                "source_id": str(source),
                "job_id": str(job),
                "format": "csv",
                "human_approval_id": str(uuid4()),
            },
        ),
        ("approve_federation", "self_approval_forbidden", {"approval_id": str(uuid4())}),
    ):
        before = len(seen_auth)
        resp = client.post(
            "/api/v2/mcp-remote/message",
            json=_rpc("tools/call", {"name": tool_name, "arguments": args}, req_id=5),
            headers=session_headers,
        )
        assert resp.status_code == 200
        result = resp.json()["result"]
        assert result["isError"] is True
        assert expected_code in result["content"][0]["text"]
        assert len(seen_auth) == before

    # 7. Cross-actor session hijack blocked -> 403
    actor_b = {
        "Authorization": "Bearer actor-b-different-token",
        "Origin": "https://app.morphy.local",
        "Mcp-Session-Id": sid,
        "MCP-Protocol-Version": "2025-06-18",
    }
    assert client.post("/api/v2/mcp-remote/message", json=_rpc("ping"), headers=actor_b).status_code == 403
    assert client.delete("/api/v2/mcp-remote/session", headers=actor_b).status_code == 403

    # 8. Cross-origin session hijack (no Origin header) blocked -> 403
    no_origin = {
        "Authorization": "Bearer actor-a-secret-token",
        "Mcp-Session-Id": sid,
        "MCP-Protocol-Version": "2025-06-18",
    }
    assert client.post("/api/v2/mcp-remote/message", json=_rpc("ping"), headers=no_origin).status_code == 403

    # 9. Protocol version mismatch blocked -> 400
    bad_ver = {**session_headers, "MCP-Protocol-Version": "2025-03-26"}
    assert client.post("/api/v2/mcp-remote/message", json=_rpc("ping"), headers=bad_ver).status_code == 400

    # 10. DELETE /session terminates cleanly and prevents reuse
    deleted = client.delete("/api/v2/mcp-remote/session", headers=session_headers)
    assert deleted.status_code == 204
    assert client.post("/api/v2/mcp-remote/message", json=_rpc("ping"), headers=session_headers).status_code == 404


def test_remote_readiness_matches_server_catalog():
    names = {t["name"] for t in tool_readiness_catalog()}
    assert {"execute_query", "get_results", "export_results"}.issubset(names)
    assert set(mcp_http.REMOTE_DISABLED_TOOLS) == {"execute_query", "get_results", "export_results"}
