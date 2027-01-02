"""End-to-end MCP governance suite combining mcp_server, mcp_http, and mcp_approvals.

Exercises authentication, origin isolation, cross-workspace denial, schema discovery,
policy validation, real human-approval contracts (blocking self-approval), governed
execution submission, job polling, withheld-only result retrieval, export
authorization gating, and Streamable HTTP default-disabled enforcement.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import hashlib
import json
from types import SimpleNamespace
from uuid import UUID, uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient
import httpx
import pytest

from app import mcp_http
from app.engine import api, job_auth, mcp_approvals, result_api
from app.mcp_server import (
    EngineClient,
    MCPUnavailable,
    _PRIVACY_POLICY,
    _WITHHELD_BODY,
    _WITHHELD_DIGEST,
)


def _build_integrated_app(monkeypatch):
    monkeypatch.setenv("MORPHY_MCP_APPROVALS_STAGING", "1")
    monkeypatch.setenv("MORPHY_MCP_REMOTE_ENABLED", "1")
    monkeypatch.setenv("MORPHY_MCP_REMOTE_ALLOWED_ORIGINS", "https://studio.morphy.local")
    monkeypatch.delenv("MORPHY_MCP_REMOTE_EXPORT_AUTH_ENABLED", raising=False)
    monkeypatch.delenv("VERCEL", raising=False)

    org_a, org_b, db_a, job_id, receipt_id, export_id = (uuid4() for _ in range(6))
    proposer, reviewer, outsider = (uuid4() for _ in range(3))
    policy = {"mode": "QUERY_ONLY", "table_columns": {"orders": ["id", "amount"]}, "row_rules": []}
    pol_digest = job_auth.policy_digest(policy)

    tokens = {
        "proposer-token": proposer,
        "reviewer-token": reviewer,
        "outsider-token": outsider,
    }
    members = {(org_a, str(proposer)), (org_a, str(reviewer)), (org_b, str(outsider))}
    admins = {(org_a, str(proposer)), (org_a, str(reviewer))}
    store = {"sql": {}, "result": {}, "export": {}, "audit": []}

    class _Tx:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

    class _Conn:
        def __init__(self):
            self._actor = None

        def transaction(self):
            return _Tx()

        async def execute(self, sql, *args):
            if "request.jwt.claim.sub" in sql:
                self._actor = args[0]
            if "require_admin" in sql:
                import asyncpg

                if (args[0], self._actor) not in admins:
                    raise asyncpg.InsufficientPrivilegeError("admin required")
            if "audit_events" in sql:
                store["audit"].append(sql)

        async def fetchval(self, sql, *args):
            if "clock_timestamp()" in sql:
                return datetime.now(timezone.utc)
            if "public.organizations" in sql:
                return args[0]
            if "public.memberships" in sql:
                return (args[0], str(args[1])) in members
            return None

        async def fetchrow(self, sql, *args):
            now = datetime.now(timezone.utc)
            if "INSERT INTO morphy_private.mcp_sql_approvals" in sql:
                aid = uuid4()
                row = {
                    "approval_id": aid,
                    "org_id": args[0],
                    "database_id": args[1],
                    "proposer_id": args[2],
                    "approver_id": None,
                    "sql_sha256": args[3],
                    "policy_version": args[4],
                    "schema_version": args[5],
                    "status": "pending",
                    "expires_at": now + timedelta(seconds=args[6]),
                }
                store["sql"][aid] = row
                return dict(row)
            if "SELECT * FROM morphy_private.mcp_sql_approvals" in sql:
                r = store["sql"].get(args[0])
                return dict(r) if r and r["org_id"] == args[1] else None
            if "UPDATE morphy_private.mcp_sql_approvals" in sql and "decided_at" in sql:
                r = store["sql"].get(args[0])
                if r and r["org_id"] == args[1] and r["status"] == "pending" and r["proposer_id"] != args[3]:
                    r.update(status=args[2], approver_id=args[3], decided_at=now)
                    return dict(r)
                return None
            if "INSERT INTO morphy_private.mcp_export_authorizations" in sql:
                aid = uuid4()
                row = {
                    "approval_id": aid,
                    "org_id": args[0],
                    "database_id": args[1],
                    "job_id": args[2],
                    "manifest_epoch": args[3],
                    "format": args[4],
                    "proposer_id": args[5],
                    "approver_id": None,
                    "remote_authorized": False,
                    "status": "pending",
                    "expires_at": now + timedelta(seconds=args[6]),
                }
                store["export"][aid] = row
                return dict(row)
            if "SELECT * FROM morphy_private.mcp_export_authorizations" in sql:
                r = store["export"].get(args[0])
                return dict(r) if r and r["org_id"] == args[1] else None
            if "UPDATE morphy_private.mcp_export_authorizations" in sql and "decided_at" in sql:
                r = store["export"].get(args[0])
                if r and r["org_id"] == args[1] and r["status"] == "pending" and r["proposer_id"] != args[3]:
                    r.update(status=args[2], approver_id=args[3], remote_authorized=args[4], decided_at=now)
                    return dict(r)
                return None
            return None

        async def close(self):
            return None

    async def _connect(_cfg):
        return _Conn()

    async def _source_tx(_conn, _cfg, _actor, _db, _org, lock=False):
        return SimpleNamespace(policy=policy)

    async def _manifest(_conn, _actor, _org, _job):
        return {"database_id": db_a, "manifest_epoch": 1}

    async def _audit(*args, **kwargs):
        store["audit"].append(args[3])

    monkeypatch.setattr(api, "control", _connect)
    monkeypatch.setattr(job_auth, "source_in_transaction", _source_tx)
    monkeypatch.setattr(result_api, "manifest", _manifest)
    monkeypatch.setattr(result_api, "audit", _audit)

    app = FastAPI()
    app.include_router(mcp_approvals.router)
    app.include_router(mcp_http.router)

    async def _identity_override():
        raise AssertionError("override below replaces this")

    from fastapi import Header, HTTPException

    async def _auth(authorization: str = Header(default="")) -> UUID:
        if not authorization.startswith("Bearer "):
            raise HTTPException(401, "Missing bearer token.")
        tok = authorization[7:]
        if tok not in tokens:
            raise HTTPException(401, "Invalid bearer token.")
        return tokens[tok]

    app.dependency_overrides[api.identity] = _auth
    app.dependency_overrides[api.settings] = lambda: SimpleNamespace(
        encryption_key=b"e" * 32, target_hosts=frozenset()
    )
    app.state.mcp_http_token_verifier = lambda tok: tok in tokens
    return app, store, org_a, org_b, db_a, job_id, receipt_id, export_id, pol_digest


def test_mcp_full_e2e_approvals_discovery_execution_results_and_exports(monkeypatch):
    app, store, org_a, org_b, db_a, job_id, receipt_id, export_id, pol_digest = _build_integrated_app(monkeypatch)
    api_client = TestClient(app)

    # Wire EngineClient directly to the real FastAPI app endpoints + minimal v1/v2 job stubs.
    def _bridge_handler(req: httpx.Request) -> httpx.Response:
        path = req.url.path
        if path.startswith("/api/v2/mcp/approvals") or path.startswith("/api/v2/mcp/export-authorizations"):
            r = api_client.request(
                req.method,
                str(req.url.path) + (f"?{req.url.query.decode()}" if req.url.query else ""),
                headers=dict(req.headers),
                content=req.content,
            )
            return httpx.Response(r.status_code, headers=dict(r.headers), content=r.content)
        if req.headers.get("authorization") != "Bearer proposer-token":
            return httpx.Response(401, json={"detail": "Unauthorized"})
        if path == f"/api/engine/databases/{db_a}/schema":
            return httpx.Response(200, json={"dialect": "postgres", "tables": {"orders": {"id": "int", "amount": "numeric"}}})
        if path == "/api/v2/mcp/discover-sources":
            body = json.loads(req.content)
            if body["org_id"] != str(org_a):
                return httpx.Response(404, json={"detail": "Not found"})
            return httpx.Response(200, json={"org_id": str(org_a), "sources": [{"source_id": str(db_a), "dialect": "postgres"}]})
        if path == "/api/v2/mcp/validate-query":
            return httpx.Response(200, json={"status": "policy_validated", "requires_human_approval": True, "execution_enabled": False})
        if path == "/api/v2/jobs" and req.method == "POST":
            return httpx.Response(202, json={"id": str(job_id), "org_id": str(org_a), "database_id": str(db_a), "state": "QUEUED"})
        if path == f"/api/v2/jobs/{job_id}" and req.method == "GET":
            return httpx.Response(200, json={"id": str(job_id), "org_id": str(org_a), "database_id": str(db_a), "state": "SUCCEEDED", "cancel_requested": False})
        if path == f"/api/v2/jobs/{job_id}/privacy-preview":
            return httpx.Response(
                200,
                content=_WITHHELD_BODY,
                headers={
                    "X-Morphy-Privacy-Policy": _PRIVACY_POLICY,
                    "X-Morphy-Privacy-SHA256": _WITHHELD_DIGEST,
                    "X-Morphy-Privacy-Receipt-ID": str(receipt_id),
                },
            )
        if path == "/api/v2/exports" and req.method == "POST":
            return httpx.Response(201, json={"id": str(export_id), "job_id": str(job_id), "format": "csv", "status": "AVAILABLE_ON_DEMAND"})
        return httpx.Response(404, json={"detail": "Unavailable"})

    orig_async_client = httpx.AsyncClient
    monkeypatch.setattr(
        "app.mcp_server.httpx.AsyncClient",
        lambda **kw: orig_async_client(transport=httpx.MockTransport(_bridge_handler), **kw),
    )

    sql_text = "SELECT COUNT(*) FROM orders"
    # 1. Remote HTTP auth & origin checks
    assert api_client.get("/api/v2/mcp-remote/health").status_code == 401
    assert api_client.get(
        "/api/v2/mcp-remote/health",
        headers={"Authorization": "Bearer bogus", "Origin": "https://studio.morphy.local"},
    ).status_code == 401
    assert api_client.get(
        "/api/v2/mcp-remote/health",
        headers={"Authorization": "Bearer proposer-token", "Origin": "https://evil.example"},
    ).status_code == 403
    health = api_client.get(
        "/api/v2/mcp-remote/health",
        headers={"Authorization": "Bearer proposer-token", "Origin": "https://studio.morphy.local"},
    )
    assert health.status_code == 200
    assert health.json()["remote_disabled_tools"] == ["execute_query", "export_results", "get_results"]

    # 2. Propose SQL execution approval as proposer -> self-approval rejected 403
    prop = api_client.post(
        "/api/v2/mcp/approvals",
        headers={"Authorization": "Bearer proposer-token"},
        json={
            "org_id": str(org_a),
            "database_id": str(db_a),
            "sql": sql_text,
            "policy_version": pol_digest,
            "schema_version": "sch-v1",
        },
    )
    assert prop.status_code == 201
    sql_aid = prop.json()["approval_id"]
    assert api_client.post(
        f"/api/v2/mcp/approvals/{sql_aid}/decide",
        headers={"Authorization": "Bearer proposer-token"},
        json={"org_id": str(org_a), "decision": "approve"},
    ).status_code == 403

    # Outsider cross-workspace lookup denied 404
    assert api_client.get(
        f"/api/v2/mcp/approvals/{sql_aid}",
        params={"org_id": str(org_a)},
        headers={"Authorization": "Bearer outsider-token"},
    ).status_code == 404

    client = EngineClient(
        "http://127.0.0.1:8000",
        "proposer-token",
        frozenset({db_a}),
        approved_jobs=frozenset({(org_a, db_a, job_id)}),
        approved_discovery_sources=frozenset({(org_a, db_a)}),
        approved_validation_sources=frozenset({(org_a, db_a)}),
        approved_execution_sources=frozenset({(org_a, db_a)}),
        approved_export_jobs=frozenset({(org_a, db_a, job_id)}),
        results_metadata_enabled=True,
    )

    async def scenario():
        # Discovery + schema + validation
        ws = await client.list_workspaces()
        assert ws == {"workspaces": [{"org_id": str(org_a)}]}
        schema = await client.get_schema(str(db_a))
        assert "orders" in schema["tables"]
        val = await client.validate_query(str(org_a), str(db_a), sql_text)
        assert val["execution_enabled"] is False and val["requires_human_approval"] is True

        # Pending approval MUST fail closed on execute_query
        with pytest.raises(MCPUnavailable):
            await client.execute_query(str(org_a), str(db_a), sql_text, sql_aid)

        # Distinct human reviewer approves
        ok = api_client.post(
            f"/api/v2/mcp/approvals/{sql_aid}/decide",
            headers={"Authorization": "Bearer reviewer-token"},
            json={"org_id": str(org_a), "decision": "approve"},
        )
        assert ok.status_code == 200 and ok.json()["approved"] is True

        # Now governed execution submission succeeds
        exec_res = await client.execute_query(str(org_a), str(db_a), sql_text, sql_aid)
        assert exec_res["job_id"] == str(job_id) and exec_res["raw_rows_exposed"] is False

        # Job polling + withheld-only result retrieval
        status = await client.get_job_status(str(org_a), str(db_a), str(job_id))
        assert status["state"] == "SUCCEEDED"
        results = await client.get_results(str(org_a), str(db_a), str(job_id))
        assert results["status"] == "withheld" and results["rows"] == [] and results["raw_rows_exposed"] is False

        # Export auth: fails closed when MORPHY_MCP_REMOTE_EXPORT_AUTH_ENABLED is off
        ep = api_client.post(
            "/api/v2/mcp/export-authorizations",
            headers={"Authorization": "Bearer proposer-token"},
            json={"org_id": str(org_a), "database_id": str(db_a), "job_id": str(job_id), "format": "csv"},
        )
        eaid = ep.json()["approval_id"]
        api_client.post(
            f"/api/v2/mcp/export-authorizations/{eaid}/decide",
            headers={"Authorization": "Bearer reviewer-token"},
            json={"org_id": str(org_a), "decision": "approve", "allow_remote_export": True},
        )
        with pytest.raises(MCPUnavailable, match="export_disabled_pending_remote_authorization"):
            await client.export_results(str(org_a), str(db_a), str(job_id), "csv", eaid)

        # With explicit flag + fresh distinct admin decision, metadata handle only (bytes_exposed=False)
        monkeypatch.setenv("MORPHY_MCP_REMOTE_EXPORT_AUTH_ENABLED", "1")
        ep2 = api_client.post(
            "/api/v2/mcp/export-authorizations",
            headers={"Authorization": "Bearer proposer-token"},
            json={"org_id": str(org_a), "database_id": str(db_a), "job_id": str(job_id), "format": "csv"},
        )
        eaid2 = ep2.json()["approval_id"]
        api_client.post(
            f"/api/v2/mcp/export-authorizations/{eaid2}/decide",
            headers={"Authorization": "Bearer reviewer-token"},
            json={"org_id": str(org_a), "decision": "approve", "allow_remote_export": True},
        )
        exp_res = await client.export_results(str(org_a), str(db_a), str(job_id), "csv", eaid2)
        assert exp_res["export_id"] == str(export_id) and exp_res["bytes_exposed"] is False

    asyncio.run(scenario())
    assert len(store["audit"]) >= 4
