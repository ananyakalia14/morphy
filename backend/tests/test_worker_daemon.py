"""Tests for worker daemon entrypoint, redacted JSON logs, readiness, and load concurrency."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import os
from types import SimpleNamespace
from uuid import UUID, uuid4

import asyncpg
import pytest

from app.engine.jobs import AuthorizedExecution, JobWorker
from app.engine.jobs import __main__ as worker_main
from app.engine.jobs.logging_utils import JsonRedactingFormatter, redact_text
from app.engine.results import LocalEncryptedStore


def test_redact_text_and_json_formatter():
    raw = (
        "Failed connecting to postgresql://admin:supersecret@db.internal:5432/morphy "
        "with Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.abcdefghij.klmnopqrst "
        "and MORPHY_RESULT_KEY=dGhpc2lzYXNlY3JldA== password=my_pass"
    )
    cleaned = redact_text(raw)
    assert "supersecret" not in cleaned
    assert "eyJhbGciOi" not in cleaned
    assert "dGhpc2lzYXNlY3JldA==" not in cleaned
    assert "my_pass" not in cleaned
    assert "[REDACTED_URI]" in cleaned

    rec = logging.LogRecord("morphy.test", logging.ERROR, __file__, 1, raw, (), None)
    parsed = json.loads(JsonRedactingFormatter().format(rec))
    assert parsed["level"] == "ERROR"
    assert parsed["logger"] == "morphy.test"
    assert "supersecret" not in parsed["message"]


def test_worker_env_validation_fail_closed(tmp_path, monkeypatch):
    valid_key = base64.urlsafe_b64encode(b"k" * 32).decode()
    monkeypatch.setenv("MORPHY_SUPABASE_URL", "https://example.supabase.co")
    monkeypatch.setenv("MORPHY_SUPABASE_PUBLIC_KEY", "anon-test")
    monkeypatch.setenv("MORPHY_CONTROL_DSN", "postgresql://postgres@127.0.0.1:55432/postgres")
    monkeypatch.setenv("MORPHY_ENCRYPTION_KEY", valid_key)
    monkeypatch.setenv("MORPHY_TARGET_HOSTS", "127.0.0.1:55432")

    base_env = {
        "MORPHY_JOBS_ENABLED": "1",
        "MORPHY_RESULTS_ENABLED": "1",
        "MORPHY_RESULT_ROOT": str(tmp_path),
        "MORPHY_RESULT_KEY": valid_key,
        "MORPHY_RESULT_KEY_VERSION": "res-v1",
    }

    # Vercel blocked.
    with pytest.raises(RuntimeError, match="Vercel"):
        worker_main.load_worker_runtime_env({**base_env, "VERCEL": "1"})

    # Feature flags required.
    with pytest.raises(RuntimeError, match="MORPHY_JOBS_ENABLED"):
        worker_main.load_worker_runtime_env({**base_env, "MORPHY_JOBS_ENABLED": "0"})
    with pytest.raises(RuntimeError, match="MORPHY_RESULTS_ENABLED"):
        worker_main.load_worker_runtime_env({**base_env, "MORPHY_RESULTS_ENABLED": "0"})

    # Relative root or bad key rejected.
    with pytest.raises(ValueError, match="absolute"):
        worker_main.load_worker_runtime_env({**base_env, "MORPHY_RESULT_ROOT": "relative/dir"})
    with pytest.raises(ValueError, match="32 bytes"):
        worker_main.load_worker_runtime_env(
            {**base_env, "MORPHY_RESULT_KEY": base64.urlsafe_b64encode(b"short").decode()}
        )

    with pytest.raises(RuntimeError,match="MORPHY_FEDERATION_STAGING"):
        worker_main.load_worker_runtime_env(base_env,kind="federation")
    with pytest.raises(RuntimeError,match="Vercel"):
        worker_main.load_worker_runtime_env({**base_env,"MORPHY_FEDERATION_STAGING":"1","VERCEL":"1"},kind="federation")
    settings_fed,*_=worker_main.load_worker_runtime_env({**base_env,"MORPHY_FEDERATION_STAGING":"1"},kind="federation")
    assert settings_fed.control_dsn.startswith("postgresql://")
    with pytest.raises(RuntimeError,match="MORPHY_MONGODB_STAGING"):
        worker_main.load_worker_runtime_env(base_env,kind="mongodb")
    with pytest.raises(RuntimeError,match="Vercel"):
        worker_main.load_worker_runtime_env({**base_env,"MORPHY_MONGODB_STAGING":"1","VERCEL":"1"},kind="mongodb")
    settings_mongo,*_=worker_main.load_worker_runtime_env({**base_env,"MORPHY_MONGODB_STAGING":"1"},kind="mongodb")
    assert settings_mongo.control_dsn.startswith("postgresql://")
    settings, root, key, kv = worker_main.load_worker_runtime_env(base_env)
    assert root == tmp_path
    assert len(key) == 32
    assert kv == "res-v1"
    assert settings.control_dsn.startswith("postgresql://")


def test_readiness_probe_healthy_and_missing_migrations(tmp_path, monkeypatch):
    valid_key = base64.urlsafe_b64encode(b"k" * 32).decode()
    monkeypatch.setenv("MORPHY_SUPABASE_URL", "https://example.supabase.co")
    monkeypatch.setenv("MORPHY_SUPABASE_PUBLIC_KEY", "anon-test")
    monkeypatch.setenv("MORPHY_CONTROL_DSN", "postgresql://postgres@127.0.0.1:55432/postgres")
    monkeypatch.setenv("MORPHY_ENCRYPTION_KEY", valid_key)
    monkeypatch.setenv("MORPHY_TARGET_HOSTS", "127.0.0.1:55432")
    env = {
        "MORPHY_JOBS_ENABLED": "1",
        "MORPHY_RESULTS_ENABLED": "1",
        "MORPHY_RESULT_ROOT": str(tmp_path),
        "MORPHY_RESULT_KEY": valid_key,
    }

    class _FakeConn:
        def __init__(self, present: bool):
            self.present = present

        async def fetchval(self, sql: str, rel: str):
            return self.present

        async def close(self, timeout=3):
            pass

    async def healthy_conn(dsn):
        return _FakeConn(True)

    async def missing_conn(dsn):
        return _FakeConn(False)

    ok = asyncio.run(worker_main.check_readiness(env=env, connector=healthy_conn))
    assert ok == {"ok": True, "storage_writable": True, "database_ready": True}

    bad = asyncio.run(worker_main.check_readiness(env=env, connector=missing_conn))
    assert bad["ok"] is False and len(bad["missing"]) == len(worker_main.REQUIRED_RELATIONS)

    fed_env={**env,"MORPHY_FEDERATION_STAGING":"1"}
    assert asyncio.run(worker_main.check_readiness(env=fed_env,connector=healthy_conn,kind="federation"))["ok"]
    class MissingClaim(_FakeConn):
        async def fetchval(self,sql,rel):
            return "claim_federation_job" not in rel
    async def missing_claim(dsn):
        return MissingClaim(True)
    bad=asyncio.run(worker_main.check_readiness(env=fed_env,connector=missing_claim,kind="federation"))
    assert not bad["ok"] and bad["missing"]==["morphy_private.claim_federation_job(uuid)"]


@pytest.mark.skipif(
    not os.getenv("MORPHY_INTEGRATION_DSN"),
    reason="Set MORPHY_INTEGRATION_DSN to run multi-worker concurrency load test.",
)
def test_concurrent_multi_worker_load_no_duplicates(tmp_path):
    """4 concurrent JobWorker instances draining 20 queued jobs with zero duplicate manifests."""
    dsn = os.environ["MORPHY_INTEGRATION_DSN"]
    store = LocalEncryptedStore(tmp_path, os.urandom(32), key_version="load-v1")
    job_count = 20

    class _FastAdapter:
        def __init__(self, idx: int):
            self._idx = idx

        async def connect(self, lease):
            pass

        async def validate_plan(self, plan):
            pass

        async def execute_readonly(self, plan, limits, cancel=None):
            await asyncio.sleep(0.01)
            return SimpleNamespace(
                columns=["n"],
                column_types=["int4"],
                rows=[[self._idx]],
                row_count=1,
                truncated=False,
                elapsed_ms=1.0,
            )

        async def close(self):
            pass

    class _LoadReauth:
        async def authorize(self, job):
            return AuthorizedExecution(
                adapter=_FastAdapter(job.attempt),
                lease=object(),
                plan=object(),
                limits=object(),
                policy_version=job.policy_version,
                schema_version=job.schema_version,
                plan_hash=job.plan_hash,
            )

    async def scenario():
        admin = await asyncpg.connect(dsn)
        actor = uuid4()
        org: UUID | None = None
        jids: list[UUID] = []
        try:
            async with admin.transaction():
                await admin.execute("INSERT INTO auth.users(id) VALUES($1)", actor)
                await admin.execute(
                    "INSERT INTO public.profiles(id,username,display_name) VALUES($1,$2,'Load')",
                    actor,
                    "load_" + actor.hex[:12],
                )
                await admin.execute("SELECT set_config('request.jwt.claim.sub',$1,true)", str(actor))
                org = await admin.fetchval("SELECT public.create_workspace('Load Org')")
                db = await admin.fetchval("SELECT public.register_database($1,'Load DB','sqlite')", org)

            digest = "a" * 64
            payload = b"\x01" * 40
            for i in range(job_count):
                idem = hashlib.sha256(f"load-{actor}-{i}".encode()).hexdigest()
                row = await admin.fetchrow(
                    "SELECT * FROM morphy_private.enqueue_query_job($1,$2,$3,$4,$5,$6,'v1',$7,$7,$7,65536)",
                    org, db, actor, idem, digest, payload, digest,
                )
                jids.append(row["id"])

            workers = [
                JobWorker(dsn, store, reauthorizer=_LoadReauth(), heartbeat_interval_s=0.1)
                for _ in range(4)
            ]
            processed: list[UUID] = []
            lock = asyncio.Lock()

            async def drain(w: JobWorker):
                while True:
                    out = await w.process_one()
                    if out.status == "idle":
                        return
                    assert out.status == "succeeded"
                    async with lock:
                        processed.append(out.job_id)

            await asyncio.gather(*(drain(w) for w in workers))
            assert len(processed) == job_count
            assert len(set(processed)) == job_count
            assert set(processed) == set(jids)

            manifest_count = await admin.fetchval(
                "SELECT count(*) FROM morphy_private.result_manifests WHERE job_id = ANY($1::uuid[])",
                jids,
            )
            reserved_left = await admin.fetchval(
                "SELECT count(*) FROM morphy_private.result_artifact_reservations "
                "WHERE job_id = ANY($1::uuid[]) AND state = 'RESERVED'",
                jids,
            )
            assert manifest_count == job_count
            assert reserved_left == 0
        finally:
            if org is not None:
                await admin.execute("DELETE FROM public.organizations WHERE id=$1", org)
            if jids:
                await admin.execute(
                    "DELETE FROM morphy_private.result_artifact_reservations WHERE job_id=ANY($1::uuid[])",
                    jids,
                )
                await admin.execute(
                    "DELETE FROM morphy_private.result_cleanup_queue WHERE job_id=ANY($1::uuid[])",
                    jids,
                )
            await admin.execute("DELETE FROM auth.users WHERE id=$1", actor)
            await admin.close()

    asyncio.run(scenario())
