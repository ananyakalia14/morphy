"""Tests for typed mongo_read_v1 worker handler, staging API, and registry gate."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import json
from types import SimpleNamespace
from uuid import uuid4

import asyncpg
from cryptography.exceptions import InvalidTag
from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from app.engine import api, job_auth
from app.engine.adapters import (
    AdapterConfigError,
    get_adapter,
    list_capabilities,
)
from app.engine.adapters import mongodb_api
from app.engine.adapters.contracts import MongoTypedJobPayload
from app.engine.adapters.mongodb_job import (
    MONGO_JOB_KIND,
    MONGO_KEY_VERSION,
    MongoJobReauthorizer,
    MongoJobSource,
    MongoJobWorker,
    mongo_keyed,
    prepare_mongo_job,
    seal_mongo_envelope,
    unseal_mongo_envelope,
)
from app.engine.jobs.worker import JobRecord
from app.engine.mongo_policy import (
    MongoCollectionSchema,
    MongoPolicyError,
    MongoSchemaSnapshot,
)
from app.engine.security import encrypt_uri


def _snapshot() -> MongoSchemaSnapshot:
    return MongoSchemaSnapshot(
        database="morphy_fixture",
        collections={
            "orders": MongoCollectionSchema(
                name="orders",
                fields={
                    "order_id": "string",
                    "tenant_id": "string",
                    "region": "string",
                    "amount": "int",
                    "secret_note": "string",
                },
            )
        },
    )


def _policy(tenant: str = "tenant-a") -> dict:
    return {
        "mode": "QUERY_ONLY",
        "table_columns": {"orders": ["order_id", "region", "amount"]},
        "row_rules": [{"table": "orders", "column": "tenant_id", "op": "eq", "value": tenant}],
    }


def _make_app() -> FastAPI:
    app = FastAPI()
    app.include_router(mongodb_api.router)
    return app


def _fake_mongo_client_factory(docs: list[dict]):
    class _FakeCursor:
        def __init__(self, items):
            self._items = items
            self.closed = False

        def __iter__(self):
            return iter(self._items)

        def close(self):
            self.closed = True

    class _FakeCollection:
        def __init__(self):
            self.calls = []

        def aggregate(self, pipeline, **kwargs):
            self.calls.append((pipeline, kwargs))
            return _FakeCursor(docs)

    class _FakeAdmin:
        def command(self, name):
            assert name == "ping"
            return {"ok": 1}

    class _FakeClient:
        def __init__(self, _target, _timeout_ms):
            self.admin = _FakeAdmin()
            self.collection = _FakeCollection()
            self.closed = False

        def __getitem__(self, _db):
            return {"orders": self.collection}

        def close(self):
            self.closed = True

    return lambda target, timeout_ms: _FakeClient(target, timeout_ms)


def test_mongo_envelope_domain_isolation():
    key = b"m" * 32
    org_id, db_id, actor_id = uuid4(), uuid4(), uuid4()
    payload = {"job_kind": MONGO_JOB_KIND, "credential_hash": "a" * 64}
    sealed = seal_mongo_envelope(key, org_id, db_id, actor_id, payload)
    assert unseal_mongo_envelope(key, org_id, db_id, actor_id, sealed) == payload

    with pytest.raises(InvalidTag):
        unseal_mongo_envelope(key, org_id, db_id, uuid4(), sealed)

    # Cannot cross-decrypt legacy sql_v1 envelope under mongo_read_v1 domain.
    legacy = job_auth.seal(key, org_id, db_id, actor_id, {"sql": "SELECT 1", "credential_hash": "x"})
    with pytest.raises(InvalidTag):
        unseal_mongo_envelope(key, org_id, db_id, actor_id, legacy)


def test_prepare_mongo_job_validates_scope_and_policy():
    org_id, db_id = uuid4(), uuid4()
    key = b"m" * 32
    uri = "mongodb://reader:pw@127.0.0.1:27017/morphy_fixture?directConnection=true"
    src = MongoJobSource(
        org_id=org_id,
        database_id=db_id,
        database_name="morphy_fixture",
        uri=uri,
        policy=_policy(),
        credential_hash=mongo_keyed(key, b"credential", ["aesgcm-v1", uri]),
    )
    payload = MongoTypedJobPayload(
        org_id=org_id,
        database_id=db_id,
        database_name="morphy_fixture",
        collection="orders",
        operation="list",
        projection_fields=("order_id", "amount"),
        filters={"region": "APAC"},
        max_rows=50,
        max_bytes=4096,
        statement_timeout_s=5.0,
    )
    prepared = prepare_mongo_job(src, payload, snapshot=_snapshot())
    assert prepared.contract.allow_raw_sql is False
    assert prepared.contract.allow_disk_use is False
    assert prepared.plan.output_columns == ("order_id", "amount")

    # Wrong database_id rejected
    with pytest.raises(MongoPolicyError):
        prepare_mongo_job(
            src,
            payload.model_copy(update={"database_id": uuid4()}),
            snapshot=_snapshot(),
        )
    # Unauthorized column rejected
    with pytest.raises(MongoPolicyError):
        prepare_mongo_job(
            src,
            payload.model_copy(update={"projection_fields": ("secret_note",)}),
            snapshot=_snapshot(),
        )


def test_mongo_job_worker_executes_typed_and_rejects_legacy_sql(monkeypatch):
    monkeypatch.setenv("MORPHY_MONGODB_STAGING", "1")
    monkeypatch.delenv("VERCEL", raising=False)
    org_id, db_id, actor_id, job_id = uuid4(), uuid4(), uuid4(), uuid4()
    key = b"w" * 32
    uri = "mongodb://reader:secretpw@127.0.0.1:27017/morphy_fixture?directConnection=true"
    cred_hash = mongo_keyed(key, b"credential", ["aesgcm-v1", uri])
    cfg = SimpleNamespace(
        encryption_key=key,
        target_hosts=frozenset({"127.0.0.1:27017"}),
    )
    active_policy = {"p": _policy("tenant-a")}
    active_cred = {"h": cred_hash}

    src = MongoJobSource(
        org_id=org_id,
        database_id=db_id,
        database_name="morphy_fixture",
        uri=uri,
        policy=_policy("tenant-a"),
        credential_hash=cred_hash,
    )
    payload = MongoTypedJobPayload(
        org_id=org_id,
        database_id=db_id,
        database_name="morphy_fixture",
        collection="orders",
        operation="list",
        projection_fields=("order_id", "amount"),
        max_rows=10,
        max_bytes=4096,
        statement_timeout_s=5.0,
    )
    prepared = prepare_mongo_job(src, payload, snapshot=_snapshot())
    ciphertext = seal_mongo_envelope(
        key,
        org_id,
        db_id,
        actor_id,
        {"job_kind": MONGO_JOB_KIND, "payload": payload.model_dump(mode="json"), "credential_hash": cred_hash},
    )

    job_row = {
        "id": job_id,
        "org_id": org_id,
        "database_id": db_id,
        "actor_id": actor_id,
        "request_ciphertext": ciphertext,
        "key_version": MONGO_KEY_VERSION,
        "plan_hash": prepared.plan_hash,
        "policy_version": prepared.policy_version,
        "schema_version": prepared.schema_version,
        "attempt": 1,
        "max_attempts": 3,
        "lease_epoch": 1,
        "max_result_bytes": 4096,
        "job_kind": MONGO_JOB_KIND,
    }
    state = {"next_row": job_row, "failed_code": None, "published": False, "stored": None}

    class _FakeTx:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

    class _FakeConn:
        def transaction(self):
            return _FakeTx()

        async def fetchrow(self, sql, *args):
            if "claim_mongo_job" in sql:
                row = state["next_row"]
                state["next_row"] = None
                return row
            if "SELECT state FROM morphy_private.query_jobs" in sql:
                return {"state": "FAILED"}
            return None

        async def fetchval(self, sql, *args):
            if "heartbeat_query_job" in sql:
                return True
            if "reserve_result_artifact" in sql:
                return True
            if "publish_reserved_result" in sql:
                state["published"] = True
                return True
            if "release_reserved_artifact" in sql:
                return True
            if "fail_query_job" in sql:
                state["failed_code"] = args[3]
                return True
            return True

        async def close(self, timeout=None):
            return None

    class _FakeStorage:
        async def put_encrypted(self, data, **kwargs):
            state["stored"] = json.loads(data.decode("utf-8"))
            return SimpleNamespace(
                object_key=kwargs["object_key"],
                plaintext_sha256="a" * 64,
                ciphertext_sha256="b" * 64,
                plaintext_bytes=len(data),
                ciphertext_bytes=len(data) + 28,
                content_type=kwargs["content_type"],
                key_version="aesgcm-v1",
                expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
            )

        async def delete(self, _key):
            return None

    async def _source_loader(_cfg, _actor, _db, _org):
        return MongoJobSource(
            org_id=org_id,
            database_id=db_id,
            database_name="morphy_fixture",
            uri=uri,
            policy=active_policy["p"],
            credential_hash=active_cred["h"],
        )

    async def _source_in_tx(_conn, _cfg, _actor, _db, _org, *, lock=False):
        assert lock is True
        return await _source_loader(_cfg, _actor, _db, _org)

    async def _snap_loader(_source):
        return _snapshot()

    async def _connector(_dsn):
        return _FakeConn()

    reauth = MongoJobReauthorizer(
        cfg,
        snapshot_loader=_snap_loader,
        client_factory=_fake_mongo_client_factory([{"order_id": "o1", "amount": 99}]),
        source_loader=_source_loader,
        source_in_tx=_source_in_tx,
    )
    worker = MongoJobWorker(
        "postgresql://unused",
        _FakeStorage(),
        mongo_reauthorizer=reauth,
        connector=_connector,
    )

    # 1) Happy-path mongo_read_v1 execution succeeds and publishes result.
    outcome = asyncio.run(worker.process_one())
    assert outcome.status == "succeeded"
    assert state["published"] is True
    assert state["stored"]["rows"] == [["o1", 99]]

    # 2) Legacy sql_v1 job is strictly refused by MongoJobWorker.
    state["next_row"] = {**job_row, "job_kind": "sql_v1", "key_version": "job-aesgcm-v1"}
    state["failed_code"] = None
    outcome_sql = asyncio.run(worker.process_one())
    assert outcome_sql.error_code == "POLICY_DENIED"
    assert state["failed_code"] == "POLICY_DENIED"

    # 3) Credential rotation fails closed with PLAN_STALE.
    active_cred["h"] = "f" * 64
    state["next_row"] = job_row
    state["failed_code"] = None
    outcome_rot = asyncio.run(worker.process_one())
    assert outcome_rot.error_code == "PLAN_STALE"

    # 4) Feature flag off blocks mongo_read_v1 immediately.
    active_cred["h"] = cred_hash
    monkeypatch.delenv("MORPHY_MONGODB_STAGING", raising=False)
    state["next_row"] = job_row
    outcome_off = asyncio.run(worker.process_one())
    assert outcome_off.error_code == "POLICY_DENIED"
    assert worker._supports_typed_job(JobRecord.from_row(job_row)) is False


def test_mongodb_api_default_off_vercel_and_validation(monkeypatch):
    app = _make_app()
    monkeypatch.delenv("MORPHY_MONGODB_STAGING", raising=False)
    monkeypatch.delenv("VERCEL", raising=False)
    with TestClient(app) as client:
        assert client.get("/api/v2/connectors/mongodb/health").status_code == 503

    monkeypatch.setenv("MORPHY_MONGODB_STAGING", "1")
    monkeypatch.setenv("VERCEL", "1")
    with TestClient(app) as client:
        assert client.get("/api/v2/connectors/mongodb/health").status_code == 503

    monkeypatch.delenv("VERCEL", raising=False)
    org_id, db_id, actor_id = uuid4(), uuid4(), uuid4()
    key = b"a" * 32
    uri = "mongodb://reader:pw@127.0.0.1:27017/morphy_fixture?directConnection=true"
    enc = encrypt_uri(uri, key, db_id)
    cfg = SimpleNamespace(
        control_dsn="postgresql://unused",
        encryption_key=key,
        target_hosts=frozenset({"127.0.0.1:27017"}),
    )
    app.dependency_overrides[api.identity] = lambda: actor_id
    app.dependency_overrides[api.settings] = lambda: cfg

    async def _mock_snap(_source, _config=None):
        return _snapshot()

    monkeypatch.setattr(mongodb_api, "load_schema_snapshot", _mock_snap)

    valid_body = {
        "org_id": str(org_id),
        "database_id": str(db_id),
        "database_name": "morphy_fixture",
        "collection": "orders",
        "operation": "list",
        "projection_fields": ["order_id", "amount"],
        "filters": {"region": "APAC"},
        "max_rows": 25,
        "max_bytes": 4096,
        "statement_timeout_s": 5.0,
    }

    with TestClient(app) as client:
        hresp = client.get("/api/v2/connectors/mongodb/health")
        assert hresp.status_code == 200
        assert hresp.json()["job_kind"] == "mongo_read_v1"
        assert hresp.json()["production_ready"] is False
        assert hresp.headers["cache-control"] == "private, no-store"

        # Raw SQL rejected by strict extra="forbid"
        assert (
            client.post(
                "/api/v2/connectors/mongodb/jobs",
                headers={"Idempotency-Key": "valid-idem-key-1"},
                json={**valid_body, "sql": "SELECT 1"},
            ).status_code
            == 422
        )
        # Raw MongoDB operator rejected
        assert (
            client.post(
                "/api/v2/connectors/mongodb/jobs",
                headers={"Idempotency-Key": "valid-idem-key-2"},
                json={**valid_body, "filters": {"$where": "1==1"}},
            ).status_code
            == 422
        )
        # Dotted field key rejected
        assert (
            client.post(
                "/api/v2/connectors/mongodb/jobs",
                headers={"Idempotency-Key": "valid-idem-key-3"},
                json={**valid_body, "filters": {"a.b": "x"}},
            ).status_code
            == 422
        )

    # Valid submission with mocked control plane returns 202 and job_kind='mongo_read_v1'.
    now = datetime.now(timezone.utc)
    fake_job_id = uuid4()
    raise_check = {"flag": False}

    class _FakeTx:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

    class _FakeConn:
        def transaction(self):
            return _FakeTx()

        async def fetchval(self, sql, *args):
            if "effective_permission" in sql:
                return json.dumps(_policy("tenant-a"))
            return args[0] if args else None

        async def fetchrow(self, sql, *args):
            if "INSERT INTO morphy_private.query_jobs" in sql:
                if raise_check["flag"]:
                    raise asyncpg.CheckViolationError("query_jobs constraint")
                return {
                    "id": fake_job_id,
                    "org_id": org_id,
                    "database_id": db_id,
                    "state": "QUEUED",
                    "attempt": 0,
                    "max_attempts": 3,
                    "cancel_requested": False,
                    "error_code": None,
                    "created_at": now,
                    "updated_at": now,
                    "finished_at": None,
                }
            if "morphy_private.query_jobs" in sql:
                assert "mongo_read_v1" in sql
                return None
            return {
                "org_id": org_id,
                "dialect": "mongodb",
                "encrypted_credential": enc,
                "key_version": "aesgcm-v1",
            }

        async def execute(self, sql, *args):
            return None

        async def close(self):
            return None

    async def _connect(_cfg):
        return _FakeConn()

    monkeypatch.setattr(api, "control", _connect)
    with TestClient(app) as client:
        ok = client.post(
            "/api/v2/connectors/mongodb/jobs",
            headers={"Idempotency-Key": "valid-idem-key-4"},
            json=valid_body,
        )
        assert ok.status_code == 202
        assert ok.json()["job_kind"] == "mongo_read_v1"

        # Missing migration check constraint returns truthful 503.
        raise_check["flag"] = True
        pending = client.post(
            "/api/v2/connectors/mongodb/jobs",
            headers={"Idempotency-Key": "valid-idem-key-5"},
            json=valid_body,
        )
        assert pending.status_code == 503

        # Missing/wrong job kind returns 404 (isolated from sql_v1).
        assert (
            client.get(
                f"/api/v2/connectors/mongodb/jobs/{uuid4()}",
                params={"org_id": str(org_id)},
            ).status_code
            == 404
        )


def test_registry_mongodb_staging_gate(monkeypatch):
    monkeypatch.delenv("MORPHY_MONGODB_STAGING", raising=False)
    monkeypatch.delenv("VERCEL", raising=False)
    with pytest.raises(AdapterConfigError):
        get_adapter("mongodb", staging_dialects=frozenset({"mongodb"}))

    monkeypatch.setenv("MORPHY_MONGODB_STAGING", "1")
    with pytest.raises(AdapterConfigError):
        get_adapter("mongodb")

    monkeypatch.setenv("VERCEL", "1")
    with pytest.raises(AdapterConfigError):
        get_adapter("mongodb", staging_dialects=frozenset({"mongodb"}))

    monkeypatch.delenv("VERCEL", raising=False)
    adapter = get_adapter(
        "mongodb",
        allowed_hosts=frozenset({"127.0.0.1:27017"}),
        staging_dialects=frozenset({"mongodb"}),
    )
    assert adapter is not None
    caps = {
        c.dialect: c
        for c in list_capabilities(
            allowed_hosts=frozenset({"127.0.0.1:27017"}),
            staging_dialects=frozenset({"mongodb"}),
        )
    }
    assert caps["mongodb"].unavailable_reason is None


def test_remote_mongo_tls_srv_parser_and_snapshot_integrity(monkeypatch):
    from app.engine.adapters.mongodb import _parse_mongo_uri, _RemoteMongoTarget
    from app.engine.adapters.mongodb_job import parse_snapshot_row, snapshot_to_collections_json

    srv_uri = "mongodb+srv://reader:supersecret@morphy-test.example.mongodb.net/morphy_fixture?retryWrites=true&w=majority&authSource=admin"
    allowed = frozenset({"morphy-test.example.mongodb.net"})

    # Default-off: mongodb+srv:// strictly rejected when flag unset or on Vercel.
    monkeypatch.delenv("MORPHY_MONGODB_REMOTE_TLS", raising=False)
    with pytest.raises(AdapterConfigError):
        _parse_mongo_uri(srv_uri, allowed)

    monkeypatch.setenv("MORPHY_MONGODB_REMOTE_TLS", "1")
    monkeypatch.setenv("VERCEL", "1")
    with pytest.raises(AdapterConfigError):
        _parse_mongo_uri(srv_uri, allowed)

    monkeypatch.delenv("VERCEL", raising=False)
    target = _parse_mongo_uri(srv_uri, allowed)
    assert isinstance(target, _RemoteMongoTarget)
    assert target.scheme == "mongodb+srv"
    assert target.host == "morphy-test.example.mongodb.net"
    assert target.database == "morphy_fixture"
    assert "supersecret" not in repr(target)

    # Reject unsafe remote options, wildcards, TLS downgrade, unlisted hosts, and explicit SRV port.
    for bad in (
        "mongodb+srv://reader:supersecret@morphy-test.example.mongodb.net/morphy_fixture?tls=false",
        "mongodb+srv://reader:supersecret@morphy-test.example.mongodb.net/morphy_fixture?ssl=false",
        "mongodb+srv://reader:supersecret@morphy-test.example.mongodb.net/morphy_fixture?tlsInsecure=true",
        "mongodb+srv://reader:supersecret@morphy-test.example.mongodb.net/morphy_fixture?tlsAllowInvalidCertificates=true",
        "mongodb+srv://reader:supersecret@morphy-test.example.mongodb.net/morphy_fixture?directConnection=true",
        "mongodb+srv://reader:supersecret@morphy-test.example.mongodb.net:27017/morphy_fixture",
        "mongodb+srv://reader:supersecret@other.example.mongodb.net/morphy_fixture",
        "mongodb://reader:supersecret@morphy-test.example.mongodb.net:27017/morphy_fixture?tls=false",
    ):
        with pytest.raises(AdapterConfigError) as exc:
            _parse_mongo_uri(bad, allowed)
        assert "supersecret" not in str(exc.value)

    # Non-SRV remote mongodb:// requires explicit tls=true and allowlisted host:port.
    non_srv = _parse_mongo_uri(
        "mongodb://reader:supersecret@db.example.com:27017/morphy_fixture?tls=true",
        frozenset({"db.example.com:27017"}),
    )
    assert isinstance(non_srv, _RemoteMongoTarget) and non_srv.port == 27017

    # Snapshot digest verification detects tampering.
    snap = _snapshot()
    row = {
        "database_name": "morphy_fixture",
        "collections": snapshot_to_collections_json(snap),
        "snapshot_digest": snap.digest(),
    }
    parsed = parse_snapshot_row(row, expected_database="morphy_fixture")
    assert parsed.digest() == snap.digest()

    from fastapi import HTTPException

    with pytest.raises(HTTPException) as exc:
        parse_snapshot_row({**row, "snapshot_digest": "0" * 64}, expected_database="morphy_fixture")
    assert exc.value.status_code == 503
