"""Opt-in staging API router for typed MongoDB read-only jobs and queries.

Disabled by default (MORPHY_MONGODB_STAGING=1 required) and blocked on Vercel.
Accepts only typed MongoTypedJobPayload envelopes — raw SQL, arbitrary
aggregation pipelines, dollar operators, and dotted keys are forbidden.
Strictly isolated from legacy sql_v1 jobs (uses job_kind='mongo_read_v1').
"""

from __future__ import annotations

import hmac
import os
from typing import Any, Literal
from uuid import UUID

import asyncpg
from fastapi import APIRouter, Depends, Header, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field

from .. import api, jobs_api, quota
from ..mongo_policy import MongoCollectionSchema, MongoPolicyError, MongoSchemaSnapshot
from ..result_api import HEADERS
from .base import AdapterError, ExecutionLimits
from .contracts import MongoTypedJobPayload
from .mongodb import MongoDbAdapter, mongo_remote_tls_enabled
from .mongodb_job import (
    MONGO_JOB_KIND,
    MONGO_KEY_VERSION,
    MONGO_STAGING_ENV,
    MongoJobSource,
    load_mongo_schema_snapshot,
    load_mongo_schema_snapshot_in_transaction,
    load_mongo_source,
    load_mongo_source_in_transaction,
    mongo_keyed,
    prepare_mongo_job,
    seal_mongo_envelope,
    to_effective_policy,
    upsert_mongo_schema_snapshot,
)

router = APIRouter(
    prefix="/api/v2/connectors/mongodb",
    tags=["MongoDB connector (staging)"],
    route_class=api.EngineRoute,
)

VISIBLE_MONGO = """
  j.actor_id=$1 AND j.org_id=$2 AND j.job_kind='mongo_read_v1'
  AND EXISTS (SELECT 1 FROM public.memberships m WHERE m.org_id=j.org_id AND m.user_id=$1)
  AND public.effective_permission(j.database_id)->>'mode' IN ('QUERY_ONLY','SCHEMA_EDIT')
"""


def enabled() -> bool:
    if os.getenv(MONGO_STAGING_ENV) != "1" or os.getenv("VERCEL"):
        raise HTTPException(503, "MongoDB staging connector is disabled.")
    return True


async def load_schema_snapshot(source: MongoJobSource, config: Any = None) -> MongoSchemaSnapshot:
    """Load tamper-checked server-owned MongoDB schema snapshot (fails closed 503)."""
    if config is None:
        raise HTTPException(
            503,
            "MongoDB server-owned schema snapshot metadata is not configured for this source.",
        )
    try:
        return await load_mongo_schema_snapshot(config, source)
    except (asyncpg.UndefinedTableError, asyncpg.UndefinedFunctionError):
        raise HTTPException(
            503,
            "Database schema migration 032 for MongoDB snapshots has not been applied yet.",
        ) from None


class MongoCollectionSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["collection"] = "collection"
    fields: dict[str, Literal["string", "bool", "int", "long"]] = Field(min_length=1, max_length=256)


class MongoSnapshotUpsert(BaseModel):
    model_config = ConfigDict(extra="forbid")

    org_id: UUID
    database_id: UUID
    database_name: str = Field(pattern=r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
    collections: dict[str, MongoCollectionSpec] = Field(min_length=1, max_length=128)


def _public_job(row: Any) -> dict[str, Any]:
    return {
        **{field: row[field] for field in jobs_api.PUBLIC_FIELDS},
        "job_kind": MONGO_JOB_KIND,
    }


@router.get("/health")
async def health(response: Response, _=Depends(enabled)) -> dict[str, Any]:
    response.headers.update(HEADERS)
    return {
        "status": "staging_enabled",
        "dialect": "mongodb",
        "job_kind": MONGO_JOB_KIND,
        "remote_tls_srv_enabled": mongo_remote_tls_enabled(),
        "production_ready": False,
    }


@router.put("/snapshots")
async def put_snapshot(
    body: MongoSnapshotUpsert,
    response: Response,
    _=Depends(enabled),
    actor: UUID = Depends(api.identity),
    config: Any = Depends(api.settings),
) -> dict[str, Any]:
    """Admin-only endpoint to register a server-owned MongoDB schema snapshot."""
    response.headers.update(HEADERS)
    try:
        snapshot = MongoSchemaSnapshot(
            database=body.database_name,
            collections={
                cname: MongoCollectionSchema(
                    name=cname,
                    fields=dict(spec.fields),
                    collection_type="collection",
                )
                for cname, spec in body.collections.items()
            },
        )
    except (MongoPolicyError, ValueError) as error:
        raise HTTPException(422, str(error)) from None

    conn = await api.control(config)
    try:
        async with conn.transaction():
            saved = await upsert_mongo_schema_snapshot(
                conn, body.org_id, body.database_id, actor, snapshot
            )
            await conn.execute(
                "INSERT INTO public.audit_events(org_id,actor_id,action,subject_id) "
                "VALUES($1,$2,'mongo_snapshot.updated',$3)",
                body.org_id,
                actor,
                body.database_id,
            )
            return {
                "org_id": saved["org_id"],
                "database_id": saved["database_id"],
                "database_name": saved["database_name"],
                "snapshot_digest": saved["snapshot_digest"],
                "revision": saved["revision"],
                "updated_at": saved["updated_at"],
            }
    except asyncpg.InsufficientPrivilegeError:
        raise HTTPException(404, "MongoDB source unavailable.") from None
    except (asyncpg.UndefinedTableError, asyncpg.UndefinedFunctionError):
        raise HTTPException(
            503,
            "Database schema migration 032 for MongoDB snapshots has not been applied yet.",
        ) from None
    finally:
        await conn.close()


@router.get("/snapshots/{database_id}")
async def get_snapshot(
    database_id: UUID,
    org_id: UUID,
    response: Response,
    _=Depends(enabled),
    actor: UUID = Depends(api.identity),
    config: Any = Depends(api.settings),
) -> dict[str, Any]:
    response.headers.update(HEADERS)
    source = await load_mongo_source(config, actor, database_id, org_id)
    conn = await api.control(config)
    try:
        async with conn.transaction():
            snapshot = await load_mongo_schema_snapshot_in_transaction(conn, source)
            return {
                "org_id": org_id,
                "database_id": database_id,
                "database_name": snapshot.database,
                "snapshot_digest": snapshot.digest(),
                "collections": {
                    cname: {"type": c.collection_type, "fields": dict(sorted(c.fields.items()))}
                    for cname, c in sorted(snapshot.collections.items())
                },
            }
    except (asyncpg.UndefinedTableError, asyncpg.UndefinedFunctionError):
        raise HTTPException(
            503,
            "Database schema migration 032 for MongoDB snapshots has not been applied yet.",
        ) from None
    finally:
        await conn.close()


@router.post("/jobs", status_code=202)
async def submit_job(
    payload: MongoTypedJobPayload,
    response: Response,
    idempotency_key: str = Header(alias="Idempotency-Key", min_length=8, max_length=128),
    _=Depends(enabled),
    actor: UUID = Depends(api.identity),
    config: Any = Depends(api.settings),
) -> dict[str, Any]:
    response.headers.update(HEADERS)
    if not idempotency_key.isascii() or not all(33 <= ord(c) <= 126 for c in idempotency_key):
        raise HTTPException(422, "Invalid idempotency key.")

    source = await load_mongo_source(config, actor, payload.database_id, payload.org_id)
    await quota.enforce(config, payload.org_id, actor, "job_submit")
    snapshot = await load_schema_snapshot(source, config)
    try:
        prepared = prepare_mongo_job(source, payload, snapshot=snapshot)
    except (MongoPolicyError, ValueError) as error:
        raise HTTPException(422, str(error)) from None

    key_hash = mongo_keyed(
        config.encryption_key,
        b"idempotency",
        [str(actor), str(payload.org_id), MONGO_JOB_KIND, idempotency_key],
    )
    request_hash = mongo_keyed(
        config.encryption_key,
        b"request",
        [MONGO_JOB_KIND, payload.model_dump(mode="json")],
    )
    encrypted = seal_mongo_envelope(
        config.encryption_key,
        payload.org_id,
        payload.database_id,
        actor,
        {
            "job_kind": MONGO_JOB_KIND,
            "payload": payload.model_dump(mode="json"),
            "credential_hash": source.credential_hash,
        },
    )

    conn = await api.control(config)
    try:
        async with conn.transaction():
            current = await load_mongo_source_in_transaction(
                conn, config, actor, payload.database_id, payload.org_id, lock=True
            )
            if (
                current.database_name != source.database_name
                or not hmac.compare_digest(current.credential_hash, source.credential_hash)
                or to_effective_policy(current.policy).digest() != prepared.policy_version
            ):
                raise HTTPException(409, "Source or policy changed. Submit again.")
            row = await conn.fetchrow(
                """
                INSERT INTO morphy_private.query_jobs(
                    org_id, database_id, actor_id, job_kind,
                    idempotency_key_hash, request_hash,
                    request_ciphertext, key_version,
                    plan_hash, policy_version, schema_version, max_result_bytes
                )
                VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12)
                ON CONFLICT (org_id, actor_id, idempotency_key_hash) DO UPDATE
                  SET updated_at = morphy_private.query_jobs.updated_at
                  WHERE morphy_private.query_jobs.request_hash = EXCLUDED.request_hash
                    AND morphy_private.query_jobs.job_kind = EXCLUDED.job_kind
                RETURNING *
                """,
                payload.org_id,
                payload.database_id,
                actor,
                MONGO_JOB_KIND,
                key_hash,
                request_hash,
                encrypted,
                MONGO_KEY_VERSION,
                prepared.plan_hash,
                prepared.policy_version,
                prepared.schema_version,
                payload.max_bytes,
            )
            if row is None:
                raise HTTPException(
                    409, "Idempotency key already used for a different request."
                )
            return _public_job(row)
    except (asyncpg.CheckViolationError, asyncpg.UndefinedTableError, asyncpg.UndefinedFunctionError):
        raise HTTPException(
            503,
            "Database schema migration 032 for mongo_read_v1 jobs has not been applied yet.",
        ) from None
    except asyncpg.UniqueViolationError:
        raise HTTPException(
            409, "Idempotency key already used for a different request."
        ) from None
    finally:
        await conn.close()


async def _visible_mongo_job(conn: Any, actor: UUID, org_id: UUID, job_id: UUID) -> Any:
    await jobs_api.identity_context(conn, actor)
    row = await conn.fetchrow(
        f"SELECT {jobs_api.COLUMNS} FROM morphy_private.query_jobs j "
        f"WHERE {VISIBLE_MONGO} AND j.id=$3",
        actor,
        org_id,
        job_id,
    )
    if not row:
        raise HTTPException(404, "Job unavailable.")
    return row


@router.get("/jobs/{job_id}")
async def get_job(
    job_id: UUID,
    org_id: UUID,
    response: Response,
    _=Depends(enabled),
    actor: UUID = Depends(api.identity),
    config: Any = Depends(api.settings),
) -> dict[str, Any]:
    response.headers.update(HEADERS)
    conn = await api.control(config)
    try:
        async with conn.transaction():
            return _public_job(await _visible_mongo_job(conn, actor, org_id, job_id))
    finally:
        await conn.close()


@router.post("/jobs/{job_id}/cancel")
async def cancel_job(
    job_id: UUID,
    org_id: UUID,
    response: Response,
    _=Depends(enabled),
    actor: UUID = Depends(api.identity),
    config: Any = Depends(api.settings),
) -> dict[str, Any]:
    response.headers.update(HEADERS)
    conn = await api.control(config)
    try:
        async with conn.transaction():
            await conn.fetchval(
                "SELECT id FROM public.organizations WHERE id=$1 FOR UPDATE", org_id
            )
            await _visible_mongo_job(conn, actor, org_id, job_id)
            changed = await conn.fetchval(
                "SELECT morphy_private.cancel_query_job($1,$2,$3)",
                job_id,
                org_id,
                actor,
            )
            if changed:
                await conn.execute(
                    "INSERT INTO public.audit_events(org_id,actor_id,action,subject_id) "
                    "VALUES($1,$2,'mongo_job.cancel_requested',$3)",
                    org_id,
                    actor,
                    job_id,
                )
            return _public_job(await _visible_mongo_job(conn, actor, org_id, job_id))
    finally:
        await conn.close()


@router.post("/query")
async def query(
    payload: MongoTypedJobPayload,
    response: Response,
    _=Depends(enabled),
    actor: UUID = Depends(api.identity),
    config: Any = Depends(api.settings),
) -> dict[str, Any]:
    response.headers.update(HEADERS)
    source = await load_mongo_source(config, actor, payload.database_id, payload.org_id)
    await quota.enforce(config, payload.org_id, actor, "query")
    snapshot = await load_schema_snapshot(source, config)
    try:
        prepared = prepare_mongo_job(source, payload, snapshot=snapshot)
    except (MongoPolicyError, ValueError) as error:
        raise HTTPException(422, str(error)) from None

    adapter = MongoDbAdapter(allowed_hosts=config.target_hosts)
    limits = ExecutionLimits(
        max_rows=payload.max_rows,
        max_bytes=payload.max_bytes,
        statement_timeout_s=payload.statement_timeout_s,
    )
    try:
        await adapter.connect(prepared.lease)
        result = await adapter.execute_readonly(
            prepared.plan,
            limits,
            snapshot=prepared.snapshot,
            policy=prepared.effective_policy,
        )
    except AdapterError as error:
        raise HTTPException(error.http_status, str(error)) from None
    finally:
        await adapter.close()

    conn = await api.control(config)
    try:
        async with conn.transaction():
            current = await load_mongo_source_in_transaction(
                conn, config, actor, payload.database_id, payload.org_id, lock=True
            )
            if (
                current.database_name != source.database_name
                or not hmac.compare_digest(current.credential_hash, source.credential_hash)
                or to_effective_policy(current.policy).digest() != prepared.policy_version
            ):
                raise HTTPException(409, "Source or policy changed during query execution.")
    finally:
        await conn.close()

    return {
        "dialect": "mongodb",
        "job_kind": MONGO_JOB_KIND,
        "columns": result.columns,
        "column_types": result.column_types,
        "rows": result.rows,
        "row_count": result.row_count,
        "truncated": result.truncated,
        "elapsed_ms": result.elapsed_ms,
        "bytes_read": result.bytes_read,
        "plan_hash": prepared.plan_hash,
        "policy_version": prepared.policy_version,
        "schema_version": prepared.schema_version,
    }
