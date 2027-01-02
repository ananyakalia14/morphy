"""Tests for backend MCP human-approval contracts (execution, results, exports)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
from types import SimpleNamespace
from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from app.engine import api, job_auth, mcp_approvals, result_api


def _app() -> FastAPI:
    app = FastAPI()
    app.include_router(mcp_approvals.router)
    return app


def _make_fake_control(store: dict, members: set[tuple], admins: set[tuple], policy_digest: str):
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
                    "created_at": now,
                    "decided_at": None,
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
            if "UPDATE morphy_private.mcp_sql_approvals" in sql and "revoked" in sql:
                r = store["sql"].get(args[0])
                if r and r["org_id"] == args[1] and r["status"] in {"pending", "approved"}:
                    r["status"] = "revoked"
                    return dict(r)
                return None
            if "INSERT INTO morphy_private.mcp_result_authorizations" in sql:
                aid = uuid4()
                row = {
                    "approval_id": aid,
                    "org_id": args[0],
                    "database_id": args[1],
                    "job_id": args[2],
                    "manifest_epoch": args[3],
                    "policy_version": args[4],
                    "proposer_id": args[5],
                    "approver_id": None,
                    "withheld_only": True,
                    "status": "pending",
                    "expires_at": now + timedelta(seconds=args[6]),
                }
                store["result"][aid] = row
                return dict(row)
            if "SELECT * FROM morphy_private.mcp_result_authorizations" in sql:
                r = store["result"].get(args[0])
                return dict(r) if r and r["org_id"] == args[1] else None
            if "UPDATE morphy_private.mcp_result_authorizations" in sql and "decided_at" in sql:
                r = store["result"].get(args[0])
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
            if "UPDATE morphy_private.mcp_export_authorizations" in sql and "revoked" in sql:
                r = store["export"].get(args[0])
                if r and r["org_id"] == args[1] and r["status"] in {"pending", "approved"}:
                    r.update(status="revoked", remote_authorized=False)
                    return dict(r)
                return None
            return None

        async def close(self):
            return None

    return _Conn


def test_mcp_approvals_default_off_and_vercel(monkeypatch):
    app = _app()
    monkeypatch.delenv("MORPHY_MCP_APPROVALS_STAGING", raising=False)
    monkeypatch.delenv("VERCEL", raising=False)
    with TestClient(app) as client:
        assert client.get(f"/api/v2/mcp/approvals/{uuid4()}", params={"org_id": str(uuid4())}).status_code == 503

    monkeypatch.setenv("MORPHY_MCP_APPROVALS_STAGING", "1")
    monkeypatch.setenv("VERCEL", "1")
    with TestClient(app) as client:
        assert client.get(f"/api/v2/mcp/approvals/{uuid4()}", params={"org_id": str(uuid4())}).status_code == 503


def test_mcp_sql_result_export_approval_lifecycle_and_self_approval_block(monkeypatch):
    monkeypatch.setenv("MORPHY_MCP_APPROVALS_STAGING", "1")
    monkeypatch.delenv("VERCEL", raising=False)
    monkeypatch.delenv("MORPHY_MCP_REMOTE_EXPORT_AUTH_ENABLED", raising=False)

    org_id, other_org, db_id, job_id = uuid4(), uuid4(), uuid4(), uuid4()
    proposer, reviewer, outsider = uuid4(), uuid4(), uuid4()
    policy = {"mode": "QUERY_ONLY", "table_columns": {"orders": ["id"]}, "row_rules": []}
    pol_digest = job_auth.policy_digest(policy)
    store = {"sql": {}, "result": {}, "export": {}}
    members = {(org_id, str(proposer)), (org_id, str(reviewer))}
    admins = {(org_id, str(proposer)), (org_id, str(reviewer))}
    conn_cls = _make_fake_control(store, members, admins, pol_digest)
    cfg = SimpleNamespace(encryption_key=b"k" * 32, target_hosts=frozenset())

    async def _connect(_cfg):
        return conn_cls()

    async def _source_tx(_conn, _cfg, _actor, _db, _org, lock=False):
        return SimpleNamespace(policy=policy)

    async def _manifest(_conn, _actor, _org, _job):
        return {"database_id": db_id, "manifest_epoch": 2}

    monkeypatch.setattr(api, "control", _connect)
    monkeypatch.setattr(job_auth, "source_in_transaction", _source_tx)
    monkeypatch.setattr(result_api, "manifest", _manifest)

    current_actor = {"id": proposer}
    app = _app()
    app.dependency_overrides[api.identity] = lambda: current_actor["id"]
    app.dependency_overrides[api.settings] = lambda: cfg

    sql_text = "SELECT count(*) FROM orders"
    sql_sha = hashlib.sha256(sql_text.encode("utf-8")).hexdigest()

    with TestClient(app) as client:
        # 1) SQL approval lifecycle (stores SHA-256 only, never raw SQL).
        created = client.post(
            "/api/v2/mcp/approvals",
            json={
                "org_id": str(org_id),
                "database_id": str(db_id),
                "sql": sql_text,
                "policy_version": pol_digest,
                "schema_version": "sch-v1",
            },
        )
        assert created.status_code == 201
        aid = created.json()["approval_id"]
        assert created.json()["approved"] is False
        assert created.json()["sql_sha256"] == sql_sha
        assert "sql" not in created.json()

        # Self-approval rejected 403.
        self_dec = client.post(
            f"/api/v2/mcp/approvals/{aid}/decide",
            json={"org_id": str(org_id), "decision": "approve"},
        )
        assert self_dec.status_code == 403
        assert self_dec.json()["detail"] == "self_approval_forbidden"

        # Outsider & cross-tenant get 404.
        current_actor["id"] = outsider
        assert client.get(f"/api/v2/mcp/approvals/{aid}", params={"org_id": str(org_id)}).status_code == 404
        current_actor["id"] = reviewer
        assert client.get(f"/api/v2/mcp/approvals/{aid}", params={"org_id": str(other_org)}).status_code == 404

        # Distinct admin approves.
        ok_dec = client.post(
            f"/api/v2/mcp/approvals/{aid}/decide",
            json={"org_id": str(org_id), "decision": "approve"},
        )
        assert ok_dec.status_code == 200
        assert ok_dec.json()["approved"] is True
        assert ok_dec.json()["self_approved"] is False

        # Matches mcp_server._verify_sql_approval exact field contract.
        fetched = client.get(f"/api/v2/mcp/approvals/{aid}", params={"org_id": str(org_id)}).json()
        assert (
            fetched["approval_id"] == aid
            and fetched["org_id"] == str(org_id)
            and fetched["database_id"] == str(db_id)
            and fetched["sql_sha256"] == sql_sha
            and fetched["approved"] is True
            and fetched["self_approved"] is False
        )

        # Revocation invalidates immediately.
        rev = client.post(f"/api/v2/mcp/approvals/{aid}/revoke", json={"org_id": str(org_id)})
        assert rev.status_code == 200 and rev.json()["approved"] is False

        # 2) Result authorization lifecycle (strictly withheld_only=True, raw_rows_exposed=False).
        current_actor["id"] = proposer
        res_prop = client.post(
            "/api/v2/mcp/result-authorizations",
            json={
                "org_id": str(org_id),
                "database_id": str(db_id),
                "job_id": str(job_id),
                "policy_version": pol_digest,
            },
        )
        assert res_prop.status_code == 201
        raid = res_prop.json()["approval_id"]
        assert res_prop.json()["raw_rows_exposed"] is False
        assert res_prop.json()["withheld_only"] is True
        assert client.post(
            f"/api/v2/mcp/result-authorizations/{raid}/decide",
            json={"org_id": str(org_id), "decision": "approve"},
        ).status_code == 403
        current_actor["id"] = reviewer
        r_ok = client.post(
            f"/api/v2/mcp/result-authorizations/{raid}/decide",
            json={"org_id": str(org_id), "decision": "approve"},
        )
        assert r_ok.status_code == 200 and r_ok.json()["approved"] is True
        assert r_ok.json()["raw_rows_exposed"] is False

        # 3) Export authorization lifecycle: remote_authorized stays False when flag off!
        current_actor["id"] = proposer
        exp_prop = client.post(
            "/api/v2/mcp/export-authorizations",
            json={
                "org_id": str(org_id),
                "database_id": str(db_id),
                "job_id": str(job_id),
                "format": "csv",
            },
        )
        assert exp_prop.status_code == 201
        eaid = exp_prop.json()["approval_id"]
        assert exp_prop.json()["remote_authorized"] is False
        assert exp_prop.json()["bytes_exposed"] is False

        assert client.post(
            f"/api/v2/mcp/export-authorizations/{eaid}/decide",
            json={"org_id": str(org_id), "decision": "approve", "allow_remote_export": True},
        ).status_code == 403

        current_actor["id"] = reviewer
        e_off = client.post(
            f"/api/v2/mcp/export-authorizations/{eaid}/decide",
            json={"org_id": str(org_id), "decision": "approve", "allow_remote_export": True},
        )
        assert e_off.status_code == 200
        assert e_off.json()["approved"] is True
        assert e_off.json()["remote_authorized"] is False

        # Even after flag turns on, previously approved record with remote_authorized=False stays False.
        monkeypatch.setenv("MORPHY_MCP_REMOTE_EXPORT_AUTH_ENABLED", "1")
        e_still_false = client.get(
            f"/api/v2/mcp/export-authorizations/{eaid}", params={"org_id": str(org_id)}
        )
        assert e_still_false.json()["remote_authorized"] is False

        # New proposal approved with explicit flag + allow_remote_export=True becomes remote_authorized=True.
        current_actor["id"] = proposer
        eaid2 = client.post(
            "/api/v2/mcp/export-authorizations",
            json={"org_id": str(org_id), "database_id": str(db_id), "job_id": str(job_id), "format": "parquet"},
        ).json()["approval_id"]
        current_actor["id"] = reviewer
        e_on = client.post(
            f"/api/v2/mcp/export-authorizations/{eaid2}/decide",
            json={"org_id": str(org_id), "decision": "approve", "allow_remote_export": True},
        )
        assert e_on.status_code == 200
        assert e_on.json()["remote_authorized"] is True
        assert e_on.json()["bytes_exposed"] is False
