"""Unit & concurrency tests for durable DB-backed privacy receipts and nonce ledger."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import hashlib
from uuid import uuid4

import pytest

from app.engine import privacy_dispatch, privacy_receipt
from app.engine.privacy_store_pg import (
    PostgresDispatchLedger,
    PostgresReceiptStore,
    authorize_durable_dispatch,
)

SECRET = b"S" * 32
POLICY = "egress-alpha-3"
NOW = datetime(2027, 1, 2, 12, 0, 0, tzinfo=timezone.utc)


class _FakeDurableDB:
    def __init__(self):
        self.lock = asyncio.Lock()
        self.receipts: dict = {}
        self.nonces: set[str] = set()
        self.grants: set = set()
        self.revoked_grants: set = set()
        self.revoked_policies: set[str] = set()
        self.latch: set = set()

    def conn(self) -> "_FakeDurableConn":
        return _FakeDurableConn(self)


class _FakeTx:
    def __init__(self, db: _FakeDurableDB):
        self._db = db

    async def __aenter__(self):
        await self._db.lock.acquire()
        return self

    async def __aexit__(self, *args):
        self._db.lock.release()
        return None


class _FakeDurableConn:
    def __init__(self, db: _FakeDurableDB):
        self._db = db

    def transaction(self):
        return _FakeTx(self._db)

    async def close(self):
        return None

    async def execute(self, sql, *args):
        if "INSERT INTO morphy_private.privacy_revoked_grants" in sql:
            self._db.revoked_grants.add(args[0])
        elif "INSERT INTO morphy_private.privacy_revoked_policies" in sql:
            self._db.revoked_policies.add(args[0])

    async def fetchval(self, sql, *args):
        if "public.organizations" in sql:
            return args[0]
        if "INSERT INTO morphy_private.privacy_receipts" in sql:
            rid = args[0]
            if rid in self._db.receipts:
                return None
            self._db.receipts[rid] = {
                "receipt_id": args[0],
                "org_id": args[1],
                "actor_id": args[2],
                "timestamp_utc": args[3],
                "policy_version": args[4],
                "provider": args[5],
                "model": args[6],
                "sanitized_question": args[7],
                "sanitized_outbound_content": args[8],
                "masked_categories": args[9],
                "blocked_operations": args[10],
                "permission_decisions": args[11],
                "approval_decisions": args[12],
                "payload_sha256": args[13],
                "payload_bytes": args[14],
                "dispatch_status": args[15],
                "disclaimer": args[16],
            }
            return rid
        if "privacy_revoked_grants" in sql:
            return args[0] in self._db.revoked_grants
        if "privacy_revoked_policies" in sql:
            return args[0] in self._db.revoked_policies
        if "INSERT INTO morphy_private.privacy_dispatch_nonces" in sql:
            nh = args[0]
            if nh in self._db.nonces:
                return None
            self._db.nonces.add(nh)
            return nh
        if "INSERT INTO morphy_private.privacy_consumed_grants" in sql:
            gid = args[0]
            if gid in self._db.grants:
                return None
            self._db.grants.add(gid)
            return gid
        if "privacy_dry_run_exposure_latch" in sql:
            oid = args[0]
            if oid in self._db.latch:
                return None
            self._db.latch.add(oid)
            return oid
        return None

    async def fetchrow(self, sql, *args):
        if "FROM morphy_private.privacy_receipts" in sql:
            row = self._db.receipts.get(args[0])
            if row and row["org_id"] == args[1] and row["actor_id"] == args[2]:
                return dict(row)
            return None
        return None


def test_durable_receipt_roundtrip_immutability_and_isolation():
    db = _FakeDurableDB()

    async def _connect(_cfg):
        return db.conn()

    store = PostgresReceiptStore(None, connector=_connect)
    org_id, actor_id = uuid4(), uuid4()
    receipt = privacy_receipt.build_privacy_receipt(
        org_id=org_id,
        provider="groq",
        model="openai/gpt-oss-20b",
        dispatch_status="prepared",
        sanitized_question="total paid revenue",
        outbound_bytes=b'{"ok":true}',
        policy_version=POLICY,
    )

    async def scenario():
        await store.save(receipt, actor_id=actor_id)
        loaded = await store.fetch(receipt.receipt_id, org_id=org_id, actor_id=actor_id)
        assert loaded is not None and loaded.receipt_id == receipt.receipt_id
        # Cross-org & cross-actor return None.
        assert await store.fetch(receipt.receipt_id, org_id=uuid4(), actor_id=actor_id) is None
        assert await store.fetch(receipt.receipt_id, org_id=org_id, actor_id=uuid4()) is None
        # Immutable on duplicate save.
        with pytest.raises(privacy_receipt.ReceiptSecurityError):
            await store.save(receipt, actor_id=actor_id)

    asyncio.run(scenario())


def test_durable_dispatch_single_winner_replay_and_revocation():
    db = _FakeDurableDB()

    async def _connect(_cfg):
        return db.conn()

    store = PostgresReceiptStore(None, connector=_connect)
    org_id, actor_id, job_id = uuid4(), uuid4(), uuid4()
    grant = privacy_dispatch.issue_release_grant(
        SECRET,
        org_id=org_id,
        actor_id=actor_id,
        job_id=job_id,
        purpose="synthetic_benchmark",
        allowed_positions=(0,),
        policy_version=POLICY,
        issued_at=NOW,
    )
    nonce = f"durable_nonce_{uuid4().hex}"

    async def scenario():
        # 20-way concurrent race simulating multiple replicas sharing PostgreSQL.
        results = await asyncio.gather(
            *[
                authorize_durable_dispatch(
                    conn=db.conn(),
                    receipt_store=store,
                    grant=grant,
                    signing_secret=SECRET,
                    org_id=org_id,
                    actor_id=actor_id,
                    job_id=job_id,
                    purpose="synthetic_benchmark",
                    nonce=nonce,
                    current_policy_version=POLICY,
                    provider="groq",
                    model="openai/gpt-oss-20b",
                    sanitized_question="aggregate revenue",
                    now=NOW,
                )
                for _ in range(20)
            ]
        )
        winners = [r for r in results if r.allowed]
        assert len(winners) == 1
        # Raw nonce must never be stored; only SHA-256 digest.
        assert nonce not in db.nonces
        assert hashlib.sha256(nonce.encode("utf-8")).hexdigest() in db.nonces

        # Revoked grant rejected cleanly even with a brand-new nonce.
        org2, actor2, job2 = uuid4(), uuid4(), uuid4()
        g2 = privacy_dispatch.issue_release_grant(
            SECRET,
            org_id=org2,
            actor_id=actor2,
            job_id=job2,
            purpose="synthetic_benchmark",
            allowed_positions=(0,),
            policy_version=POLICY,
            issued_at=NOW,
        )
        await PostgresDispatchLedger.revoke_grant(
            db.conn(), grant_id=g2.grant_id, org_id=org2, revoked_by=actor2
        )
        denied = await authorize_durable_dispatch(
            conn=db.conn(),
            receipt_store=store,
            grant=g2,
            signing_secret=SECRET,
            org_id=org2,
            actor_id=actor2,
            job_id=job2,
            purpose="synthetic_benchmark",
            nonce=f"fresh_nonce_{uuid4().hex}",
            current_policy_version=POLICY,
            now=NOW,
        )
        assert denied.allowed is False and denied.reason_code == "grant_revoked"

    asyncio.run(scenario())


def test_privacy_receipt_api_durable_mode_fails_closed_and_masks(monkeypatch):
    import base64
    import json
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.engine import api, privacy_receipt_api

    db = _FakeDurableDB()
    monkeypatch.setenv("MORPHY_PRIVACY_RECEIPTS_STAGING", "1")
    monkeypatch.setenv("MORPHY_PRIVACY_RECEIPTS_DURABLE", "1")
    monkeypatch.setenv("MORPHY_RELEASE_GRANT_SECRET", base64.urlsafe_b64encode(SECRET).decode())
    monkeypatch.setenv("MORPHY_PRIVACY_POLICY_VERSION", POLICY)
    monkeypatch.delenv("VERCEL", raising=False)

    org_id, other_org, actor_id, other_actor, job_id = uuid4(), uuid4(), uuid4(), uuid4(), uuid4()
    grant = privacy_dispatch.issue_release_grant(
        SECRET,
        org_id=org_id,
        actor_id=actor_id,
        job_id=job_id,
        purpose="synthetic_benchmark",
        allowed_positions=(0,),
        policy_version=POLICY,
    )

    async def _connect(_cfg):
        return db.conn()

    monkeypatch.setattr(api, "control", _connect)
    monkeypatch.setattr(api, "settings", lambda: object())
    current_actor = {"id": actor_id}
    app = FastAPI()
    app.include_router(privacy_receipt_api.router)
    app.dependency_overrides[api.identity] = lambda: current_actor["id"]

    with TestClient(app) as client:
        # PII in preview question is redacted & persisted durably.
        resp = client.post(
            "/api/v2/privacy/dispatch/preview",
            json={
                "org_id": str(org_id),
                "job_id": str(job_id),
                "purpose": "synthetic_benchmark",
                "grant": grant.model_dump(mode="json"),
                "provider": "groq",
                "model": "openai/gpt-oss-20b",
                "sanitized_question": "email alice@example.com revenue",
            },
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["eligible"] is False
        assert body["reason_code"] == "egress_content_blocked"
        assert "alice@example.com" not in json.dumps(body)
        rid = body["receipt"]["receipt_id"]

        # Same tenant + actor can fetch from durable store.
        ok_get = client.get(f"/api/v2/privacy/receipts/{rid}", params={"org_id": str(org_id)})
        assert ok_get.status_code == 200

        # Cross-tenant & cross-actor return 404 (zero existence oracle).
        assert client.get(f"/api/v2/privacy/receipts/{rid}", params={"org_id": str(other_org)}).status_code == 404
        current_actor["id"] = other_actor
        assert client.get(f"/api/v2/privacy/receipts/{rid}", params={"org_id": str(org_id)}).status_code == 404

    # Revoking the grant in DB causes durable preview to deny cleanly.
    asyncio.run(
        PostgresDispatchLedger.revoke_grant(
            db.conn(), grant_id=grant.grant_id, org_id=org_id, revoked_by=actor_id
        )
    )
    current_actor["id"] = actor_id
    with TestClient(app) as client:
        rev = client.post(
            "/api/v2/privacy/dispatch/preview",
            json={
                "org_id": str(org_id),
                "job_id": str(job_id),
                "purpose": "synthetic_benchmark",
                "grant": grant.model_dump(mode="json"),
            },
        )
        assert rev.status_code == 200
        assert rev.json()["eligible"] is False and rev.json()["reason_code"] == "grant_revoked"
