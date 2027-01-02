"""Opt-in staging API router for read-only ClickHouse queries.

Disabled by default (MORPHY_CLICKHOUSE_STAGING=1 required) and blocked on Vercel.
Must never bypass effective_permission(), credential allowlists, remote TLS
verify-full, readonly role verification, or ClickHouseIntegrationContract.
"""

from __future__ import annotations

import hmac
import json
import os
import time
from typing import Any
from uuid import UUID

from cryptography.exceptions import InvalidTag
from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field, SecretStr, StrictInt

from .. import api, quota
from ..result_api import HEADERS
from ..security import decrypt_uri
from .base import (
    HARD_MAX_BYTES,
    HARD_MAX_ROWS,
    HARD_MAX_TIMEOUT_S,
    AdapterError,
    CredentialLease,
    ExecutionLimits,
)
from .clickhouse import ClickHouseAdapter, _parse_clickhouse_uri
from .clickhouse_policy import (
    ALLOWED_POLICY_MODES,
    ClickHousePolicyError,
    build_clickhouse_contract,
    compile_clickhouse_query,
    hash_credential,
    policy_digest,
    verify_clickhouse_contract,
)

STAGING_ENV = "MORPHY_CLICKHOUSE_STAGING"

router = APIRouter(
    prefix="/api/v2/connectors/clickhouse",
    tags=["ClickHouse connector (staging)"],
    route_class=api.EngineRoute,
)


def enabled() -> bool:
    if os.getenv(STAGING_ENV) != "1" or os.getenv("VERCEL"):
        raise HTTPException(503, "ClickHouse staging connector is disabled.")
    return True


class ClickHouseSourceInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    org_id: UUID
    database_id: UUID


class ClickHouseQueryRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    org_id: UUID
    database_id: UUID
    sql: SecretStr = Field(min_length=1, max_length=8000)
    max_rows: StrictInt = Field(default=HARD_MAX_ROWS, ge=1, le=HARD_MAX_ROWS)
    max_bytes: StrictInt = Field(default=HARD_MAX_BYTES, ge=1, le=HARD_MAX_BYTES)
    statement_timeout_s: float = Field(default=10.0, gt=0, le=HARD_MAX_TIMEOUT_S)


async def _load_source_in_tx(
    conn: Any, config: Any, actor: UUID, database_id: UUID, org_id: UUID, *, lock: bool = False
) -> tuple[str, str, dict[str, Any], str]:
    if lock:
        await conn.fetchval("SELECT id FROM public.organizations WHERE id=$1 FOR UPDATE", org_id)
    row = await conn.fetchrow(
        """
        SELECT t.org_id, t.dialect, s.encrypted_credential, s.key_version
        FROM public.target_databases t
        JOIN public.organizations o ON o.id = t.org_id
        JOIN public.memberships m ON m.org_id = o.id AND m.user_id = $3
        LEFT JOIN morphy_private.connection_secrets s ON s.database_id = t.id
        WHERE t.id = $1 AND t.org_id = $2
        """,
        database_id,
        org_id,
        actor,
    )
    if not row:
        raise HTTPException(404, "ClickHouse source unavailable.")
    await conn.execute("SELECT set_config('request.jwt.claim.sub',$1,true)", str(actor))
    raw = await conn.fetchval("SELECT public.effective_permission($1)", database_id)
    policy = json.loads(raw) if isinstance(raw, str) else raw
    if not policy or policy.get("mode") not in ALLOWED_POLICY_MODES:
        raise HTTPException(403, "Your current database policy does not allow queries.")
    if row["dialect"] != "clickhouse":
        raise HTTPException(409, "Target source is not a ClickHouse connector.")
    if row["key_version"] != "aesgcm-v1" or not row["encrypted_credential"]:
        raise HTTPException(409, "An administrator must configure this ClickHouse source first.")
    try:
        uri = decrypt_uri(row["encrypted_credential"], config.encryption_key, database_id)
        target = _parse_clickhouse_uri(uri, config.target_hosts)
    except InvalidTag:
        raise HTTPException(503, "Connection key mismatch.") from None
    except AdapterError as error:
        raise HTTPException(error.http_status, str(error)) from None
    return uri, target.database, policy, hash_credential(uri)


async def load_clickhouse_source(
    config: Any, actor: UUID, database_id: UUID, org_id: UUID
) -> tuple[str, str, dict[str, Any], str]:
    conn = await api.control(config)
    try:
        async with conn.transaction():
            return await _load_source_in_tx(conn, config, actor, database_id, org_id)
    finally:
        await conn.close()


async def _verify_readonly_role(adapter: ClickHouseAdapter) -> bool:
    """Confirm the ClickHouse session enforces readonly=1 or readonly=2."""
    try:
        _, target, client = adapter._require_session()
        resp = await client.post(
            target.base_url,
            params={"database": target.database},
            headers=target.headers(),
            content=(
                "SELECT value FROM system.settings "
                "WHERE name = 'readonly' FORMAT TabSeparated"
            ),
        )
        if resp.status_code != 200:
            return False
        value = resp.text.strip()
        return value in {"1", "2"}
    except Exception:
        return False


def _filter_schema_for_policy(
    schema: dict[str, dict[str, str]], policy: dict[str, Any]
) -> dict[str, dict[str, str]]:
    allowed: dict[str, dict[str, str]] = {}
    for table, cols in (policy.get("table_columns") or {}).items():
        if table in schema:
            permitted = {c: schema[table][c] for c in cols if c in schema[table]}
            if permitted:
                allowed[table] = permitted
    return allowed


@router.get("/health")
async def health(response: Response, _=Depends(enabled)) -> dict[str, Any]:
    response.headers.update(HEADERS)
    return {
        "status": "staging_enabled",
        "dialect": "clickhouse",
        "production_ready": False,
    }


@router.post("/test-connection")
async def test_connection(
    body: ClickHouseSourceInput,
    response: Response,
    _=Depends(enabled),
    actor: UUID = Depends(api.identity),
    config: Any = Depends(api.settings),
) -> dict[str, Any]:
    response.headers.update(HEADERS)
    uri, database_name, _, _ = await load_clickhouse_source(
        config, actor, body.database_id, body.org_id
    )
    adapter = ClickHouseAdapter(config.target_hosts)
    lease = CredentialLease(
        database_id=body.database_id,
        dialect="clickhouse",
        secret_uri_or_payload=uri,
        source_schema=database_name,
    )
    started = time.perf_counter()
    try:
        await adapter.connect(lease)
        ro_verified = await _verify_readonly_role(adapter)
        if not ro_verified:
            return {
                "ok": False,
                "latency_ms": round((time.perf_counter() - started) * 1000, 2),
                "table_count": None,
                "readonly_role_verified": False,
                "error_code": "SOURCE_AUTH_DENIED",
                "safe_hint": "ClickHouse account must enforce readonly=1 or readonly=2.",
            }
        schema = await adapter.reflect_schema()
        return {
            "ok": True,
            "latency_ms": round((time.perf_counter() - started) * 1000, 2),
            "table_count": len(schema),
            "readonly_role_verified": True,
            "error_code": None,
            "safe_hint": None,
        }
    except AdapterError as error:
        return {
            "ok": False,
            "latency_ms": round((time.perf_counter() - started) * 1000, 2),
            "table_count": None,
            "readonly_role_verified": False,
            "error_code": error.code,
            "safe_hint": str(error),
        }
    finally:
        await adapter.close()


@router.get("/databases/{database_id}/schema")
async def get_schema(
    database_id: UUID,
    org_id: UUID,
    response: Response,
    _=Depends(enabled),
    actor: UUID = Depends(api.identity),
    config: Any = Depends(api.settings),
) -> dict[str, Any]:
    response.headers.update(HEADERS)
    uri, database_name, policy, _ = await load_clickhouse_source(
        config, actor, database_id, org_id
    )
    adapter = ClickHouseAdapter(config.target_hosts)
    lease = CredentialLease(
        database_id=database_id,
        dialect="clickhouse",
        secret_uri_or_payload=uri,
        source_schema=database_name,
    )
    try:
        await adapter.connect(lease)
        if not await _verify_readonly_role(adapter):
            raise HTTPException(
                403, "ClickHouse account must enforce readonly=1 or readonly=2."
            )
        reflected = await adapter.reflect_schema()
        return {
            "dialect": "clickhouse",
            "database": database_name,
            "schema": _filter_schema_for_policy(reflected, policy),
        }
    except AdapterError as error:
        raise HTTPException(error.http_status, str(error)) from None
    finally:
        await adapter.close()


@router.post("/query")
async def query(
    body: ClickHouseQueryRequest,
    response: Response,
    _=Depends(enabled),
    actor: UUID = Depends(api.identity),
    config: Any = Depends(api.settings),
) -> dict[str, Any]:
    response.headers.update(HEADERS)
    sql_text = body.sql.get_secret_value()
    uri, database_name, policy, cred_hash = await load_clickhouse_source(
        config, actor, body.database_id, body.org_id
    )
    await quota.enforce(config, body.org_id, actor, "query")
    initial_policy_ver = policy_digest(policy)

    adapter = ClickHouseAdapter(config.target_hosts)
    lease = CredentialLease(
        database_id=body.database_id,
        dialect="clickhouse",
        secret_uri_or_payload=uri,
        source_schema=database_name,
    )
    try:
        await adapter.connect(lease)
        ro_verified = await _verify_readonly_role(adapter)
        if not ro_verified:
            raise HTTPException(
                403, "ClickHouse account must enforce readonly=1 or readonly=2."
            )
        schema = await adapter.reflect_schema()
        compiled = compile_clickhouse_query(
            sql_text,
            schema,
            policy,
            database_name=database_name,
            max_rows=body.max_rows,
        )
        contract, _ = build_clickhouse_contract(
            org_id=body.org_id,
            lease=lease,
            database_name=database_name,
            compiled_sql=compiled,
            schema=schema,
            policy=policy,
            readonly_role_verified=ro_verified,
            max_rows=body.max_rows,
            max_bytes=body.max_bytes,
            statement_timeout_s=body.statement_timeout_s,
        )
        verified_plan = verify_clickhouse_contract(
            contract,
            org_id=body.org_id,
            lease=lease,
            database_name=database_name,
            schema=schema,
            policy=policy,
            readonly_role_verified=ro_verified,
        )
        limits = ExecutionLimits(
            max_rows=body.max_rows,
            max_bytes=body.max_bytes,
            statement_timeout_s=body.statement_timeout_s,
        )
        result = await adapter.execute_readonly(verified_plan, limits)
    except ClickHousePolicyError as error:
        raise HTTPException(error.http_status, str(error)) from None
    except AdapterError as error:
        raise HTTPException(error.http_status, str(error)) from None
    finally:
        await adapter.close()

    # Final locked check before releasing rows to catch concurrent revocation/rotation.
    conn = await api.control(config)
    try:
        async with conn.transaction():
            _, fresh_db, fresh_policy, fresh_cred_hash = await _load_source_in_tx(
                conn, config, actor, body.database_id, body.org_id, lock=True
            )
            if (
                fresh_db != database_name
                or not hmac.compare_digest(fresh_cred_hash, cred_hash)
                or policy_digest(fresh_policy) != initial_policy_ver
            ):
                raise HTTPException(409, "Source or policy changed during query execution.")
    finally:
        await conn.close()

    return {
        "dialect": "clickhouse",
        "columns": result.columns,
        "column_types": result.column_types,
        "rows": result.rows,
        "row_count": result.row_count,
        "truncated": result.truncated,
        "elapsed_ms": result.elapsed_ms,
        "bytes_read": result.bytes_read,
        "plan_hash": contract.plan_hash,
        "policy_version": contract.binding.policy_version,
        "schema_version": contract.binding.schema_version,
    }
