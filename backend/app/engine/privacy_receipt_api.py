"""Staging-only privacy receipt & dry-run grant preview API.

Default-off behind ``MORPHY_PRIVACY_RECEIPTS_STAGING=1`` and unconditionally
blocked when ``VERCEL`` is set. Never enables raw customer-data egress.
"""
from __future__ import annotations

import base64
import binascii
from dataclasses import dataclass
import os
from uuid import UUID

import asyncpg
from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field

from . import api, privacy_dispatch, privacy_receipt, result_api
from .privacy_egress import POLICY_VERSION as DEFAULT_POLICY_VERSION
from .privacy_store_pg import PostgresDispatchLedger, PostgresReceiptStore

router = APIRouter(
    prefix="/api/v2/privacy",
    tags=["Staging privacy receipts"],
    route_class=api.EngineRoute,
)
HEADERS = result_api.HEADERS

_DEFAULT_STORE = privacy_receipt.InMemoryReceiptStore(max_entries=1024)


@dataclass(frozen=True)
class PreviewContext:
    signing_secret: bytes
    current_policy_version: str
    revoked_grant_ids: frozenset[UUID] = frozenset()
    revoked_policy_versions: frozenset[str] = frozenset()


def enabled() -> bool:
    if os.getenv("MORPHY_PRIVACY_RECEIPTS_STAGING") != "1" or os.getenv("VERCEL"):
        raise HTTPException(
            503,
            "Privacy receipts staging API is disabled.",
            headers=HEADERS,
        )
    return True


def durable_mode_enabled() -> bool:
    return os.getenv("MORPHY_PRIVACY_RECEIPTS_DURABLE") == "1"


def get_receipt_store() -> privacy_receipt.ReceiptStore:
    if durable_mode_enabled():
        # Never silently fall back to process memory when durable mode is requested.
        cfg = api.settings()
        return PostgresReceiptStore(cfg)
    return _DEFAULT_STORE


def get_preview_context() -> PreviewContext:
    raw_secret = os.getenv("MORPHY_RELEASE_GRANT_SECRET", "")
    policy_version = os.getenv("MORPHY_PRIVACY_POLICY_VERSION", DEFAULT_POLICY_VERSION)
    try:
        secret = base64.b64decode(raw_secret, altchars=b"-_", validate=True)
    except (ValueError, binascii.Error):
        secret = b""
    if len(secret) < privacy_dispatch.MIN_SECRET_BYTES:
        raise HTTPException(
            503,
            "Release grant verification is not configured.",
            headers=HEADERS,
        )
    return PreviewContext(
        signing_secret=secret,
        current_policy_version=policy_version,
    )


class DispatchPreviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    org_id: UUID
    job_id: UUID
    purpose: str = Field(min_length=3, max_length=64)
    grant: privacy_dispatch.ReleaseGrant
    provider: str = Field(default="dry-run", min_length=1, max_length=64)
    model: str = Field(default="none", min_length=1, max_length=128)
    sanitized_question: str = Field(default="", max_length=2000)
    sanitized_outbound_content: str = Field(default="", max_length=8000)


@router.get("/receipts/{receipt_id}")
async def get_receipt(
    receipt_id: UUID,
    org_id: UUID,
    response: Response,
    _=Depends(enabled),
    actor: UUID = Depends(api.identity),
    store: privacy_receipt.ReceiptStore = Depends(get_receipt_store),
):
    """Fetch a tenant- and actor-scoped receipt. Returns 404 with no existence oracle."""
    try:
        receipt = await store.fetch(receipt_id, org_id=org_id, actor_id=actor)
    except (asyncpg.UndefinedTableError, asyncpg.UndefinedFunctionError):
        raise HTTPException(
            503,
            "Database schema migration 034 for durable privacy receipts has not been applied yet.",
            headers=HEADERS,
        ) from None
    if receipt is None:
        raise HTTPException(404, "Receipt unavailable.", headers=HEADERS)
    response.headers.update(HEADERS)
    return receipt.model_dump(mode="json")


@router.post("/dispatch/preview")
async def preview_dispatch(
    body: DispatchPreviewRequest,
    response: Response,
    _=Depends(enabled),
    actor: UUID = Depends(api.identity),
    ctx: PreviewContext = Depends(get_preview_context),
    store: privacy_receipt.ReceiptStore = Depends(get_receipt_store),
):
    """Dry-run validation of a ReleaseGrant against current policy.

    Always returns ``dry_run: true`` and ``egress_enabled: false``. Cross-tenant
    or cross-actor grant attempts fail with 404 and zero metadata leak.
    """
    if body.grant.org_id != body.org_id or body.grant.actor_id != actor:
        raise HTTPException(404, "Grant unavailable.", headers=HEADERS)
    revoked_grants = ctx.revoked_grant_ids
    revoked_policies = ctx.revoked_policy_versions
    if durable_mode_enabled():
        try:
            cfg = api.settings()
            conn = await api.control(cfg)
            try:
                async with conn.transaction():
                    is_revoked = await PostgresDispatchLedger.is_grant_or_policy_revoked(
                        conn, body.grant.grant_id, body.grant.policy_version
                    )
                if is_revoked:
                    revoked_grants = revoked_grants | frozenset({body.grant.grant_id})
            finally:
                await conn.close()
        except (asyncpg.UndefinedTableError, asyncpg.UndefinedFunctionError):
            raise HTTPException(
                503,
                "Database schema migration 034 for durable privacy receipts has not been applied yet.",
                headers=HEADERS,
            ) from None
    try:
        decision = await privacy_dispatch.preview_release_grant(
            grant=body.grant,
            signing_secret=ctx.signing_secret,
            org_id=body.org_id,
            actor_id=actor,
            job_id=body.job_id,
            purpose=body.purpose,
            current_policy_version=ctx.current_policy_version,
            provider=body.provider,
            model=body.model,
            sanitized_question=body.sanitized_question,
            sanitized_outbound_content=body.sanitized_outbound_content,
            revoked_grant_ids=revoked_grants,
            revoked_policy_versions=revoked_policies,
            receipt_store=store,
        )
    except privacy_receipt.ReceiptSecurityError:
        raise HTTPException(422, "Invalid preview metadata.", headers=HEADERS) from None
    except (asyncpg.UndefinedTableError, asyncpg.UndefinedFunctionError):
        raise HTTPException(
            503,
            "Database schema migration 034 for durable privacy receipts has not been applied yet.",
            headers=HEADERS,
        ) from None
    response.headers.update(HEADERS)
    return {
        "dry_run": True,
        "egress_enabled": False,
        "eligible": decision.allowed,
        "reason_code": decision.reason_code,
        "receipt": decision.receipt.model_dump(mode="json"),
    }
