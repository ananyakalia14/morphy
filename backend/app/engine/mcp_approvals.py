"""Backend human-approval contracts for MCP execution, results, and exports.

Default-off behind ``MORPHY_MCP_APPROVALS_STAGING=1`` and unconditionally
blocked on Vercel. Enforces:
- Strict separation of duties (approver_id != proposer_id; self-approval returns 403).
- No raw SQL stored (SHA-256 digest + policy/schema versions only).
- Bounded TTL (<= 3600s), expiry checking, revocation, and org-lock rechecks.
- Result authorizations remain strictly withheld_only=True (raw_rows_exposed=False).
- Export authorizations default remote_authorized=False unless BOTH an admin
  explicitly authorizes remote export AND MORPHY_MCP_REMOTE_EXPORT_AUTH_ENABLED=1.
"""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import hmac
import os
from typing import Any, Literal
from uuid import UUID

import asyncpg
from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt

from . import api, job_auth, result_api
from .result_api import HEADERS

router = APIRouter(
    prefix="/api/v2/mcp",
    tags=["MCP human approvals (staging)"],
    route_class=api.EngineRoute,
)

APPROVALS_STAGING_ENV = "MORPHY_MCP_APPROVALS_STAGING"
REMOTE_EXPORT_FLAG_ENV = "MORPHY_MCP_REMOTE_EXPORT_AUTH_ENABLED"
MAX_TTL_SECONDS = 3600
DEFAULT_TTL_SECONDS = 900


def enabled() -> bool:
    if os.getenv(APPROVALS_STAGING_ENV) != "1" or os.getenv("VERCEL"):
        raise HTTPException(503, "MCP human-approval API is disabled.")
    return True


def _remote_export_flag_enabled() -> bool:
    return os.getenv(REMOTE_EXPORT_FLAG_ENV) == "1" and not os.getenv("VERCEL")


async def _require_admin(conn: Any, org_id: UUID, actor: UUID, *, lock: bool = False) -> None:
    if lock and not await conn.fetchval(
        "SELECT id FROM public.organizations WHERE id=$1 FOR UPDATE", org_id
    ):
        raise HTTPException(404, "Approval unavailable.")
    await conn.execute("SELECT set_config('request.jwt.claim.sub',$1,true)", str(actor))
    try:
        await conn.execute("SELECT morphy_private.require_admin($1)", org_id)
    except asyncpg.InsufficientPrivilegeError:
        raise HTTPException(404, "Approval unavailable.") from None


async def _require_member(conn: Any, org_id: UUID, actor: UUID) -> None:
    is_member = await conn.fetchval(
        "SELECT EXISTS(SELECT 1 FROM public.memberships WHERE org_id=$1 AND user_id=$2)",
        org_id,
        actor,
    )
    if not is_member:
        raise HTTPException(404, "Approval unavailable.")


async def _db_now(conn: Any) -> datetime:
    now = await conn.fetchval("SELECT clock_timestamp()")
    if isinstance(now, datetime):
        return now.astimezone(timezone.utc) if now.tzinfo else now.replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc)


def _is_expired(expires_at: datetime, now: datetime) -> bool:
    exp = expires_at.astimezone(timezone.utc) if expires_at.tzinfo else expires_at.replace(tzinfo=timezone.utc)
    return exp <= now


def _sql_digest(sql: str) -> str:
    return hashlib.sha256(sql.encode("utf-8")).hexdigest()


def _migration_error() -> HTTPException:
    return HTTPException(
        503,
        "Database schema migration 033 for MCP human approvals has not been applied yet.",
    )


class SqlApprovalProposal(BaseModel):
    model_config = ConfigDict(extra="forbid")

    org_id: UUID
    database_id: UUID
    sql: str | None = Field(default=None, min_length=1, max_length=8000)
    sql_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    policy_version: str = Field(min_length=1, max_length=128)
    schema_version: str = Field(min_length=1, max_length=128)
    ttl_seconds: StrictInt = Field(default=DEFAULT_TTL_SECONDS, ge=60, le=MAX_TTL_SECONDS)


class JobApprovalProposal(BaseModel):
    model_config = ConfigDict(extra="forbid")

    org_id: UUID
    database_id: UUID
    job_id: UUID
    policy_version: str = Field(min_length=1, max_length=128)
    ttl_seconds: StrictInt = Field(default=DEFAULT_TTL_SECONDS, ge=60, le=MAX_TTL_SECONDS)


class ExportAuthProposal(BaseModel):
    model_config = ConfigDict(extra="forbid")

    org_id: UUID
    database_id: UUID
    job_id: UUID
    format: Literal["csv", "parquet"]
    ttl_seconds: StrictInt = Field(default=DEFAULT_TTL_SECONDS, ge=60, le=MAX_TTL_SECONDS)


class ApprovalDecisionInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    org_id: UUID
    decision: Literal["approve", "reject"]
    allow_remote_export: StrictBool = False


class RevokeInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    org_id: UUID


def _public_sql_approval(row: Any, now: datetime, *, current_policy_version: str | None = None) -> dict[str, Any]:
    expired = _is_expired(row["expires_at"], now)
    self_approved = row["approver_id"] is not None and row["approver_id"] == row["proposer_id"]
    policy_ok = True
    if current_policy_version is not None:
        policy_ok = hmac.compare_digest(str(row["policy_version"]), current_policy_version)
    approved = row["status"] == "approved" and not expired and not self_approved and policy_ok
    effective_status = "expired" if (row["status"] in {"pending", "approved"} and expired) else row["status"]
    return {
        "approval_id": str(row["approval_id"]),
        "org_id": str(row["org_id"]),
        "database_id": str(row["database_id"]),
        "sql_sha256": row["sql_sha256"],
        "policy_version": row["policy_version"],
        "schema_version": row["schema_version"],
        "status": effective_status,
        "approved": approved,
        "self_approved": self_approved,
        "expires_at": row["expires_at"].isoformat(),
    }


def _public_result_auth(row: Any, now: datetime) -> dict[str, Any]:
    expired = _is_expired(row["expires_at"], now)
    self_approved = row["approver_id"] is not None and row["approver_id"] == row["proposer_id"]
    approved = row["status"] == "approved" and not expired and not self_approved
    effective_status = "expired" if (row["status"] in {"pending", "approved"} and expired) else row["status"]
    return {
        "approval_id": str(row["approval_id"]),
        "org_id": str(row["org_id"]),
        "database_id": str(row["database_id"]),
        "job_id": str(row["job_id"]),
        "manifest_epoch": int(row["manifest_epoch"]),
        "policy_version": row["policy_version"],
        "status": effective_status,
        "approved": approved,
        "self_approved": self_approved,
        "withheld_only": True,
        "raw_rows_exposed": False,
        "expires_at": row["expires_at"].isoformat(),
    }


def _public_export_auth(row: Any, now: datetime) -> dict[str, Any]:
    expired = _is_expired(row["expires_at"], now)
    self_approved = row["approver_id"] is not None and row["approver_id"] == row["proposer_id"]
    approved = row["status"] == "approved" and not expired and not self_approved
    remote_ok = bool(approved and row["remote_authorized"] and _remote_export_flag_enabled())
    effective_status = "expired" if (row["status"] in {"pending", "approved"} and expired) else row["status"]
    return {
        "approval_id": str(row["approval_id"]),
        "org_id": str(row["org_id"]),
        "database_id": str(row["database_id"]),
        "job_id": str(row["job_id"]),
        "manifest_epoch": int(row["manifest_epoch"]),
        "format": row["format"],
        "status": effective_status,
        "approved": approved,
        "remote_authorized": remote_ok,
        "self_approved": self_approved,
        "bytes_exposed": False,
        "expires_at": row["expires_at"].isoformat(),
    }


# ---------------------------------------------------------------------------
# 1. SQL execution human approvals (/api/v2/mcp/approvals)
# ---------------------------------------------------------------------------

@router.post("/approvals", status_code=201)
async def propose_sql_approval(
    body: SqlApprovalProposal,
    response: Response,
    _=Depends(enabled),
    actor: UUID = Depends(api.identity),
    config: Any = Depends(api.settings),
) -> dict[str, Any]:
    response.headers.update(HEADERS)
    if (body.sql is None) == (body.sql_sha256 is None):
        raise HTTPException(422, "Provide exactly one of sql or sql_sha256.")
    digest = body.sql_sha256 if body.sql_sha256 is not None else _sql_digest(body.sql or "")

    conn = await api.control(config)
    try:
        async with conn.transaction():
            source = await job_auth.source_in_transaction(
                conn, config, actor, body.database_id, body.org_id, lock=True
            )
            current_policy = job_auth.policy_digest(source.policy)
            if not hmac.compare_digest(current_policy, body.policy_version):
                raise HTTPException(409, "Policy version does not match current source policy.")
            row = await conn.fetchrow(
                """
                INSERT INTO morphy_private.mcp_sql_approvals(
                    org_id, database_id, proposer_id, sql_sha256,
                    policy_version, schema_version, status, expires_at
                )
                VALUES($1, $2, $3, $4, $5, $6, 'pending',
                       clock_timestamp() + make_interval(secs => $7))
                RETURNING *
                """,
                body.org_id,
                body.database_id,
                actor,
                digest,
                body.policy_version,
                body.schema_version,
                int(body.ttl_seconds),
            )
            await result_api.audit(conn, body.org_id, actor, "mcp.sql_approval_proposed", body.database_id)
            return _public_sql_approval(row, await _db_now(conn), current_policy_version=current_policy)
    except (asyncpg.UndefinedTableError, asyncpg.UndefinedFunctionError):
        raise _migration_error() from None
    finally:
        await conn.close()


@router.get("/approvals/{approval_id}")
async def get_sql_approval(
    approval_id: UUID,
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
            await _require_member(conn, org_id, actor)
            row = await conn.fetchrow(
                "SELECT * FROM morphy_private.mcp_sql_approvals WHERE approval_id=$1 AND org_id=$2",
                approval_id,
                org_id,
            )
            if not row:
                raise HTTPException(404, "Approval unavailable.")
            current_policy: str | None = None
            try:
                source = await job_auth.source_in_transaction(
                    conn, config, actor, row["database_id"], org_id
                )
                current_policy = job_auth.policy_digest(source.policy)
            except HTTPException:
                current_policy = "__stale__"
            return _public_sql_approval(row, await _db_now(conn), current_policy_version=current_policy)
    except (asyncpg.UndefinedTableError, asyncpg.UndefinedFunctionError):
        raise _migration_error() from None
    finally:
        await conn.close()


@router.post("/approvals/{approval_id}/decide")
async def decide_sql_approval(
    approval_id: UUID,
    body: ApprovalDecisionInput,
    response: Response,
    _=Depends(enabled),
    actor: UUID = Depends(api.identity),
    config: Any = Depends(api.settings),
) -> dict[str, Any]:
    response.headers.update(HEADERS)
    conn = await api.control(config)
    try:
        async with conn.transaction():
            await _require_admin(conn, body.org_id, actor, lock=True)
            row = await conn.fetchrow(
                "SELECT * FROM morphy_private.mcp_sql_approvals WHERE approval_id=$1 AND org_id=$2 FOR UPDATE",
                approval_id,
                body.org_id,
            )
            if not row:
                raise HTTPException(404, "Approval unavailable.")
            if row["proposer_id"] == actor:
                raise HTTPException(403, "self_approval_forbidden")
            now = await _db_now(conn)
            if row["status"] != "pending" or _is_expired(row["expires_at"], now):
                raise HTTPException(409, "Approval is no longer pending.")
            new_status = "approved" if body.decision == "approve" else "rejected"
            updated = await conn.fetchrow(
                """
                UPDATE morphy_private.mcp_sql_approvals
                SET status=$3, approver_id=$4, decided_at=clock_timestamp()
                WHERE approval_id=$1 AND org_id=$2 AND status='pending' AND proposer_id<>$4
                RETURNING *
                """,
                approval_id,
                body.org_id,
                new_status,
                actor,
            )
            if not updated:
                raise HTTPException(409, "Approval decision conflict.")
            await result_api.audit(
                conn, body.org_id, actor, f"mcp.sql_approval_{new_status}", row["database_id"]
            )
            return _public_sql_approval(updated, now)
    except (asyncpg.UndefinedTableError, asyncpg.UndefinedFunctionError):
        raise _migration_error() from None
    finally:
        await conn.close()


@router.post("/approvals/{approval_id}/revoke")
async def revoke_sql_approval(
    approval_id: UUID,
    body: RevokeInput,
    response: Response,
    _=Depends(enabled),
    actor: UUID = Depends(api.identity),
    config: Any = Depends(api.settings),
) -> dict[str, Any]:
    response.headers.update(HEADERS)
    conn = await api.control(config)
    try:
        async with conn.transaction():
            await _require_admin(conn, body.org_id, actor, lock=True)
            updated = await conn.fetchrow(
                """
                UPDATE morphy_private.mcp_sql_approvals
                SET status='revoked'
                WHERE approval_id=$1 AND org_id=$2 AND status IN ('pending', 'approved')
                RETURNING *
                """,
                approval_id,
                body.org_id,
            )
            if not updated:
                raise HTTPException(404, "Approval unavailable.")
            await result_api.audit(
                conn, body.org_id, actor, "mcp.sql_approval_revoked", updated["database_id"]
            )
            return _public_sql_approval(updated, await _db_now(conn))
    except (asyncpg.UndefinedTableError, asyncpg.UndefinedFunctionError):
        raise _migration_error() from None
    finally:
        await conn.close()


# ---------------------------------------------------------------------------
# 2. Result retrieval human authorizations (withheld-only metadata for MCP)
# ---------------------------------------------------------------------------

@router.post("/result-authorizations", status_code=201)
async def propose_result_authorization(
    body: JobApprovalProposal,
    response: Response,
    _=Depends(enabled),
    actor: UUID = Depends(api.identity),
    config: Any = Depends(api.settings),
) -> dict[str, Any]:
    response.headers.update(HEADERS)
    conn = await api.control(config)
    try:
        async with conn.transaction():
            await _require_member(conn, body.org_id, actor)
            manifest = await result_api.manifest(conn, actor, body.org_id, body.job_id)
            if manifest["database_id"] != body.database_id:
                raise HTTPException(404, "Result unavailable.")
            row = await conn.fetchrow(
                """
                INSERT INTO morphy_private.mcp_result_authorizations(
                    org_id, database_id, job_id, manifest_epoch, policy_version,
                    proposer_id, withheld_only, status, expires_at
                )
                VALUES($1, $2, $3, $4, $5, $6, true, 'pending',
                       clock_timestamp() + make_interval(secs => $7))
                RETURNING *
                """,
                body.org_id,
                body.database_id,
                body.job_id,
                manifest["manifest_epoch"],
                body.policy_version,
                actor,
                int(body.ttl_seconds),
            )
            await result_api.audit(conn, body.org_id, actor, "mcp.result_auth_proposed", body.job_id)
            return _public_result_auth(row, await _db_now(conn))
    except (asyncpg.UndefinedTableError, asyncpg.UndefinedFunctionError):
        raise _migration_error() from None
    finally:
        await conn.close()


@router.get("/result-authorizations/{approval_id}")
async def get_result_authorization(
    approval_id: UUID,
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
            await _require_member(conn, org_id, actor)
            row = await conn.fetchrow(
                "SELECT * FROM morphy_private.mcp_result_authorizations WHERE approval_id=$1 AND org_id=$2",
                approval_id,
                org_id,
            )
            if not row:
                raise HTTPException(404, "Authorization unavailable.")
            return _public_result_auth(row, await _db_now(conn))
    except (asyncpg.UndefinedTableError, asyncpg.UndefinedFunctionError):
        raise _migration_error() from None
    finally:
        await conn.close()


@router.post("/result-authorizations/{approval_id}/decide")
async def decide_result_authorization(
    approval_id: UUID,
    body: ApprovalDecisionInput,
    response: Response,
    _=Depends(enabled),
    actor: UUID = Depends(api.identity),
    config: Any = Depends(api.settings),
) -> dict[str, Any]:
    response.headers.update(HEADERS)
    conn = await api.control(config)
    try:
        async with conn.transaction():
            await _require_admin(conn, body.org_id, actor, lock=True)
            row = await conn.fetchrow(
                "SELECT * FROM morphy_private.mcp_result_authorizations WHERE approval_id=$1 AND org_id=$2 FOR UPDATE",
                approval_id,
                body.org_id,
            )
            if not row:
                raise HTTPException(404, "Authorization unavailable.")
            if row["proposer_id"] == actor:
                raise HTTPException(403, "self_approval_forbidden")
            now = await _db_now(conn)
            if row["status"] != "pending" or _is_expired(row["expires_at"], now):
                raise HTTPException(409, "Authorization is no longer pending.")
            new_status = "approved" if body.decision == "approve" else "rejected"
            updated = await conn.fetchrow(
                """
                UPDATE morphy_private.mcp_result_authorizations
                SET status=$3, approver_id=$4, decided_at=clock_timestamp()
                WHERE approval_id=$1 AND org_id=$2 AND status='pending' AND proposer_id<>$4
                RETURNING *
                """,
                approval_id,
                body.org_id,
                new_status,
                actor,
            )
            if not updated:
                raise HTTPException(409, "Authorization decision conflict.")
            await result_api.audit(
                conn, body.org_id, actor, f"mcp.result_auth_{new_status}", row["job_id"]
            )
            return _public_result_auth(updated, now)
    except (asyncpg.UndefinedTableError, asyncpg.UndefinedFunctionError):
        raise _migration_error() from None
    finally:
        await conn.close()


@router.post("/result-authorizations/{approval_id}/revoke")
async def revoke_result_authorization(
    approval_id: UUID,
    body: RevokeInput,
    response: Response,
    _=Depends(enabled),
    actor: UUID = Depends(api.identity),
    config: Any = Depends(api.settings),
) -> dict[str, Any]:
    response.headers.update(HEADERS)
    conn = await api.control(config)
    try:
        async with conn.transaction():
            await _require_admin(conn, body.org_id, actor, lock=True)
            updated = await conn.fetchrow(
                """
                UPDATE morphy_private.mcp_result_authorizations
                SET status='revoked'
                WHERE approval_id=$1 AND org_id=$2 AND status IN ('pending', 'approved')
                RETURNING *
                """,
                approval_id,
                body.org_id,
            )
            if not updated:
                raise HTTPException(404, "Authorization unavailable.")
            await result_api.audit(
                conn, body.org_id, actor, "mcp.result_auth_revoked", updated["job_id"]
            )
            return _public_result_auth(updated, await _db_now(conn))
    except (asyncpg.UndefinedTableError, asyncpg.UndefinedFunctionError):
        raise _migration_error() from None
    finally:
        await conn.close()


# ---------------------------------------------------------------------------
# 3. Export human authorizations (/api/v2/mcp/export-authorizations)
# ---------------------------------------------------------------------------

@router.post("/export-authorizations", status_code=201)
async def propose_export_authorization(
    body: ExportAuthProposal,
    response: Response,
    _=Depends(enabled),
    actor: UUID = Depends(api.identity),
    config: Any = Depends(api.settings),
) -> dict[str, Any]:
    response.headers.update(HEADERS)
    conn = await api.control(config)
    try:
        async with conn.transaction():
            await _require_member(conn, body.org_id, actor)
            manifest = await result_api.manifest(conn, actor, body.org_id, body.job_id)
            if manifest["database_id"] != body.database_id:
                raise HTTPException(404, "Result unavailable.")
            row = await conn.fetchrow(
                """
                INSERT INTO morphy_private.mcp_export_authorizations(
                    org_id, database_id, job_id, manifest_epoch, format,
                    proposer_id, remote_authorized, status, expires_at
                )
                VALUES($1, $2, $3, $4, $5, $6, false, 'pending',
                       clock_timestamp() + make_interval(secs => $7))
                RETURNING *
                """,
                body.org_id,
                body.database_id,
                body.job_id,
                manifest["manifest_epoch"],
                body.format,
                actor,
                int(body.ttl_seconds),
            )
            await result_api.audit(conn, body.org_id, actor, "mcp.export_auth_proposed", body.job_id)
            return _public_export_auth(row, await _db_now(conn))
    except (asyncpg.UndefinedTableError, asyncpg.UndefinedFunctionError):
        raise _migration_error() from None
    finally:
        await conn.close()


@router.get("/export-authorizations/{approval_id}")
async def get_export_authorization(
    approval_id: UUID,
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
            await _require_member(conn, org_id, actor)
            row = await conn.fetchrow(
                "SELECT * FROM morphy_private.mcp_export_authorizations WHERE approval_id=$1 AND org_id=$2",
                approval_id,
                org_id,
            )
            if not row:
                raise HTTPException(404, "Export authorization unavailable.")
            return _public_export_auth(row, await _db_now(conn))
    except (asyncpg.UndefinedTableError, asyncpg.UndefinedFunctionError):
        raise _migration_error() from None
    finally:
        await conn.close()


@router.post("/export-authorizations/{approval_id}/decide")
async def decide_export_authorization(
    approval_id: UUID,
    body: ApprovalDecisionInput,
    response: Response,
    _=Depends(enabled),
    actor: UUID = Depends(api.identity),
    config: Any = Depends(api.settings),
) -> dict[str, Any]:
    response.headers.update(HEADERS)
    conn = await api.control(config)
    try:
        async with conn.transaction():
            await _require_admin(conn, body.org_id, actor, lock=True)
            row = await conn.fetchrow(
                "SELECT * FROM morphy_private.mcp_export_authorizations WHERE approval_id=$1 AND org_id=$2 FOR UPDATE",
                approval_id,
                body.org_id,
            )
            if not row:
                raise HTTPException(404, "Export authorization unavailable.")
            if row["proposer_id"] == actor:
                raise HTTPException(403, "self_approval_forbidden")
            now = await _db_now(conn)
            if row["status"] != "pending" or _is_expired(row["expires_at"], now):
                raise HTTPException(409, "Export authorization is no longer pending.")
            new_status = "approved" if body.decision == "approve" else "rejected"
            remote_auth = bool(
                new_status == "approved"
                and body.allow_remote_export
                and _remote_export_flag_enabled()
            )
            updated = await conn.fetchrow(
                """
                UPDATE morphy_private.mcp_export_authorizations
                SET status=$3, approver_id=$4, remote_authorized=$5, decided_at=clock_timestamp()
                WHERE approval_id=$1 AND org_id=$2 AND status='pending' AND proposer_id<>$4
                RETURNING *
                """,
                approval_id,
                body.org_id,
                new_status,
                actor,
                remote_auth,
            )
            if not updated:
                raise HTTPException(409, "Export authorization decision conflict.")
            await result_api.audit(
                conn, body.org_id, actor, f"mcp.export_auth_{new_status}", row["job_id"]
            )
            return _public_export_auth(updated, now)
    except (asyncpg.UndefinedTableError, asyncpg.UndefinedFunctionError):
        raise _migration_error() from None
    finally:
        await conn.close()


@router.post("/export-authorizations/{approval_id}/revoke")
async def revoke_export_authorization(
    approval_id: UUID,
    body: RevokeInput,
    response: Response,
    _=Depends(enabled),
    actor: UUID = Depends(api.identity),
    config: Any = Depends(api.settings),
) -> dict[str, Any]:
    response.headers.update(HEADERS)
    conn = await api.control(config)
    try:
        async with conn.transaction():
            await _require_admin(conn, body.org_id, actor, lock=True)
            updated = await conn.fetchrow(
                """
                UPDATE morphy_private.mcp_export_authorizations
                SET status='revoked', remote_authorized=false
                WHERE approval_id=$1 AND org_id=$2 AND status IN ('pending', 'approved')
                RETURNING *
                """,
                approval_id,
                body.org_id,
            )
            if not updated:
                raise HTTPException(404, "Export authorization unavailable.")
            await result_api.audit(
                conn, body.org_id, actor, "mcp.export_auth_revoked", updated["job_id"]
            )
            return _public_export_auth(updated, await _db_now(conn))
    except (asyncpg.UndefinedTableError, asyncpg.UndefinedFunctionError):
        raise _migration_error() from None
    finally:
        await conn.close()
