"""API & stored-evidence verification tests for independent reviewer attestation."""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import subprocess
import sys
from types import SimpleNamespace
from uuid import uuid4

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from app.engine import (
    api,
    job_auth,
    quota,
    release_attestation as ra,
    release_attestation_api as ra_api,
    release_review,
    result_api,
)


def _setup(monkeypatch):
    monkeypatch.setenv("MORPHY_JOBS_ENABLED", "1")
    monkeypatch.setenv("MORPHY_RESULTS_ENABLED", "1")
    monkeypatch.setenv("MORPHY_RESULT_PREVIEW_STAGING", "1")
    monkeypatch.setenv("MORPHY_RELEASE_REVIEW_STAGING", "1")
    monkeypatch.setenv("MORPHY_RELEASE_ATTESTATION_STAGING", "1")
    monkeypatch.delenv("VERCEL", raising=False)

    org_id, job_id, owner, reviewer = uuid4(), uuid4(), uuid4(), uuid4()
    key = b"r" * 32
    priv = Ed25519PrivateKey.generate()
    pub = priv.public_key().public_bytes_raw()
    key_cfg = json.dumps({f"{org_id}:{reviewer}": ra.encode(pub)})
    monkeypatch.setenv("MORPHY_RELEASE_REVIEWER_KEYS", key_cfg)

    manifest_row = {
        "id": job_id,
        "org_id": org_id,
        "database_id": uuid4(),
        "actor_id": owner,
        "manifest_epoch": 1,
        "plan_hash": "p" * 64,
        "policy_version": "pol-1",
        "schema_version": "sch-1",
        "object_key": "results/fake.enc",
        "plaintext_sha256": "a" * 64,
        "ciphertext_sha256": "b" * 64,
        "plaintext_bytes": 16,
        "ciphertext_bytes": 44,
        "content_type": "application/json",
        "result_key_version": "aesgcm-v1",
        "expires_at": datetime(2027, 2, 1, tzinfo=timezone.utc),
    }
    binding = job_auth.keyed(
        key,
        b"release-review",
        release_review.binding_fields(manifest_row, (0,), True),
    )
    review_row = {
        "org_id": org_id,
        "job_id": job_id,
        "actor_id": owner,
        "manifest_epoch": 1,
        "binding_hmac": binding,
        "output_positions": [0],
        "request_row_cardinality": True,
        "status": "proposed",
        "revision": 1,
    }
    state = {"review": review_row, "attestations": {}, "now": 1700000000, "admins": {owner, reviewer}}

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

                if self._actor not in {str(a) for a in state["admins"]}:
                    raise asyncpg.InsufficientPrivilegeError("admin required")

        async def fetchval(self, sql, *args):
            if "public.organizations" in sql:
                return args[0]
            if "clock_timestamp()" in sql:
                return state["now"]
            if "EXISTS(SELECT 1 FROM morphy_private.release_review_attestations" in sql:
                return (args[0], args[1]) in state["attestations"]
            if "INSERT INTO morphy_private.release_review_attestations" in sql:
                k = (args[0], args[2])
                if k in state["attestations"]:
                    return None
                state["attestations"][k] = {
                    "job_id": args[0],
                    "org_id": args[1],
                    "revision": args[2],
                    "proposer_id": args[3],
                    "reviewer_id": args[4],
                    "challenge": args[5],
                    "signature": args[6],
                    "reviewer_public_key": args[7],
                    "attested_at": datetime.fromtimestamp(state["now"], tz=timezone.utc),
                }
                return args[2]
            return None

        async def fetchrow(self, sql, *args):
            if "FROM morphy_private.privacy_release_reviews" in sql:
                r = state["review"]
                if r["org_id"] != args[0] or r["job_id"] != args[1]:
                    return None
                if "status='proposed'" in sql and r["status"] != "proposed":
                    return None
                if "actor_id<>$3" in sql and r["actor_id"] == args[2]:
                    return None
                return dict(r)
            if "FROM morphy_private.release_review_attestations" in sql:
                a = state["attestations"].get((args[1], args[2]))
                return dict(a) if a and a["org_id"] == args[0] else None
            return None

        async def close(self):
            return None

    async def _connect(_cfg):
        return _Conn()

    async def _manifest(_conn, _owner, _org, _job):
        return dict(manifest_row)

    async def _enforce(*args, **kwargs):
        return None

    async def _verify_job(_cfg, _job):
        return SimpleNamespace(policy_version="pol-1")

    async def _final_check(*args, **kwargs):
        return dict(manifest_row)

    async def _audit(*args, **kwargs):
        return None

    monkeypatch.setattr(api, "control", _connect)
    monkeypatch.setattr(result_api, "manifest", _manifest)
    monkeypatch.setattr(quota, "_enforce", _enforce)
    monkeypatch.setattr(job_auth, "verify_job", _verify_job)
    monkeypatch.setattr(result_api, "final_check", _final_check)
    monkeypatch.setattr(result_api, "audit", _audit)

    cfg = SimpleNamespace(encryption_key=key)
    current_actor = {"id": reviewer}
    app = FastAPI()
    app.include_router(ra_api.router)
    app.dependency_overrides[api.identity] = lambda: current_actor["id"]
    app.dependency_overrides[api.settings] = lambda: cfg
    return app, state, current_actor, org_id, job_id, owner, reviewer, priv, pub


def test_attestation_default_off(monkeypatch):
    monkeypatch.delenv("MORPHY_RELEASE_ATTESTATION_STAGING", raising=False)
    app = FastAPI()
    app.include_router(ra_api.router)
    with TestClient(app) as client:
        assert (
            client.get(
                f"/api/v2/jobs/{uuid4()}/release-review/attestations/verify",
                params={"org_id": str(uuid4())},
            ).status_code
            == 503
        )


def test_full_attestation_challenge_sign_attest_verify_and_tamper_detection(monkeypatch):
    app, state, current_actor, org_id, job_id, owner, reviewer, priv, pub = _setup(monkeypatch)
    expected_fp = hashlib.sha256(pub).hexdigest()

    with TestClient(app) as client:
        # 1) Proposer cannot self-attest (cannot even get challenge).
        current_actor["id"] = owner
        assert (
            client.post(
                f"/api/v2/jobs/{job_id}/release-review/challenge",
                params={"org_id": str(org_id)},
            ).status_code
            == 404
        )

        # 2) Distinct reviewer obtains challenge, signs offline, attests.
        current_actor["id"] = reviewer
        ch_resp = client.post(
            f"/api/v2/jobs/{job_id}/release-review/challenge",
            params={"org_id": str(org_id)},
        )
        assert ch_resp.status_code == 200
        assert ch_resp.json()["release_enabled"] is False
        challenge = ch_resp.json()["challenge"]
        signature = ra.encode(priv.sign(ra.decode(challenge, ra.MAX_CHALLENGE)))

        att_resp = client.post(
            f"/api/v2/jobs/{job_id}/release-review/attest",
            params={"org_id": str(org_id)},
            json={"challenge": challenge, "signature": signature},
        )
        assert att_resp.status_code == 200
        assert att_resp.json() == {"status": "attested", "revision": 1, "release_enabled": False}

        # 3) Replay rejected with 409.
        replay = client.post(
            f"/api/v2/jobs/{job_id}/release-review/attest",
            params={"org_id": str(org_id)},
            json={"challenge": challenge, "signature": signature},
        )
        assert replay.status_code == 409

        # 4) Independent verification succeeds with matching fingerprint.
        ver = client.get(
            f"/api/v2/jobs/{job_id}/release-review/attestations/verify",
            params={"org_id": str(org_id)},
        )
        assert ver.status_code == 200
        assert ver.json() == {
            "verified": True,
            "revision": 1,
            "reviewer_key_fingerprint": expected_fp,
            "release_enabled": False,
        }

        # 5) Tampering stored signature immediately fails verification.
        orig_sig = state["attestations"][(job_id, 1)]["signature"]
        state["attestations"][(job_id, 1)]["signature"] = bytes([orig_sig[0] ^ 0xFF]) + orig_sig[1:]
        assert (
            client.get(
                f"/api/v2/jobs/{job_id}/release-review/attestations/verify",
                params={"org_id": str(org_id)},
            ).json()["verified"]
            is False
        )
        state["attestations"][(job_id, 1)]["signature"] = orig_sig

        # 6) Key rotation invalidates stored attestation.
        other_pub = Ed25519PrivateKey.generate().public_key().public_bytes_raw()
        monkeypatch.setenv("MORPHY_RELEASE_REVIEWER_KEYS", json.dumps({f"{org_id}:{reviewer}": ra.encode(other_pub)}))
        assert (
            client.get(
                f"/api/v2/jobs/{job_id}/release-review/attestations/verify",
                params={"org_id": str(org_id)},
            ).json()["verified"]
            is False
        )

        # 7) Restoring key & revoking review invalidates verification.
        monkeypatch.setenv("MORPHY_RELEASE_REVIEWER_KEYS", json.dumps({f"{org_id}:{reviewer}": ra.encode(pub)}))
        state["review"]["status"] = "revoked"
        assert (
            client.get(
                f"/api/v2/jobs/{job_id}/release-review/attestations/verify",
                params={"org_id": str(org_id)},
            ).json()["verified"]
            is False
        )


def test_duplicate_json_key_and_signing_cli_non_tty_guard(tmp_path):
    org, rev = str(uuid4()), str(uuid4())
    pub = ra.encode(Ed25519PrivateKey.generate().public_key().public_bytes_raw())
    dup = f'{{"{org}:{rev}":"{pub}","{org}:{rev}":"{pub}"}}'
    with pytest.raises(ra.AttestationDenied):
        ra.reviewer_key(dup, org, rev)

    # Signing CLI refuses non-interactive stdin (prevents unattended auto-signing).
    ch_file = tmp_path / "challenge.txt"
    k_file = tmp_path / "key.pem"
    ch_file.write_text("placeholder", encoding="utf-8")
    k_file.write_text("placeholder", encoding="utf-8")
    proc = subprocess.run(
        [sys.executable, "-m", "app.engine.release_attestation_sign",
         "--challenge-file", str(ch_file), "--key-file", str(k_file)],
        cwd=str(ra.__file__.split("app\\")[0].split("app/")[0]),
        input="yes\n",
        text=True,
        capture_output=True,
        timeout=10,
    )
    assert proc.returncode != 0
