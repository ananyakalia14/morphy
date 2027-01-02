"""PostgreSQL-backed durable privacy receipt store and replay/nonce ledger.

Enforces multi-replica atomicity for:
- Immutable, tenant/actor-scoped ``SanitizedPrivacyReceipt`` persistence.
- Global SHA-256 nonce uniqueness (raw nonce values are never stored).
- Single-use grant consumption and durable grant/policy revocation checks.
- Conservative workspace-wide exposure latch integration inside the SAME
  PostgreSQL transaction under the organization row lock.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from datetime import datetime, timezone
import hashlib
import hmac
import json
from typing import Any
from uuid import UUID

import asyncpg

from . import api, privacy_dispatch, privacy_exposure_latch, privacy_receipt
from .privacy_egress import EgressBlocked, prepare_egress


def _hash_nonce(nonce: str) -> str:
    return hashlib.sha256(nonce.encode("utf-8")).hexdigest()


def _decode_json_list(value: Any) -> list[Any]:
    if isinstance(value, str):
        parsed = json.loads(value)
        if not isinstance(parsed, list):
            raise privacy_receipt.ReceiptSecurityError("Corrupt stored receipt list.")
        return parsed
    if isinstance(value, list):
        return value
    raise privacy_receipt.ReceiptSecurityError("Corrupt stored receipt list.")


class PostgresReceiptStore:
    """Durable ``ReceiptStore`` backed by ``morphy_private.privacy_receipts``."""

    def __init__(
        self,
        config: Any,
        *,
        connector: Callable[[Any], Awaitable[Any]] | None = None,
    ) -> None:
        self._config = config
        self._connector = connector

    async def save_in_transaction(
        self, conn: Any, receipt: privacy_receipt.SanitizedPrivacyReceipt, *, actor_id: UUID
    ) -> None:
        if not isinstance(receipt, privacy_receipt.SanitizedPrivacyReceipt) or not isinstance(actor_id, UUID):
            raise privacy_receipt.ReceiptSecurityError("Invalid receipt store input.")
        try:
            inserted = await conn.fetchval(
                """
                INSERT INTO morphy_private.privacy_receipts(
                    receipt_id, org_id, actor_id, timestamp_utc, policy_version,
                    provider, model, sanitized_question, sanitized_outbound_content,
                    masked_categories, blocked_operations, permission_decisions,
                    approval_decisions, payload_sha256, payload_bytes,
                    dispatch_status, disclaimer
                )
                VALUES(
                    $1,$2,$3,$4,$5,$6,$7,$8,$9,
                    $10::jsonb,$11::jsonb,$12::jsonb,$13::jsonb,
                    $14,$15,$16,$17
                )
                ON CONFLICT (receipt_id) DO NOTHING
                RETURNING receipt_id
                """,
                receipt.receipt_id,
                receipt.org_id,
                actor_id,
                receipt.timestamp_utc,
                receipt.policy_version,
                receipt.provider,
                receipt.model,
                receipt.sanitized_question,
                receipt.sanitized_outbound_content,
                json.dumps(list(receipt.masked_categories), ensure_ascii=True),
                json.dumps([item.model_dump(mode="json") for item in receipt.blocked_operations], ensure_ascii=True),
                json.dumps([item.model_dump(mode="json") for item in receipt.permission_decisions], ensure_ascii=True),
                json.dumps([item.model_dump(mode="json") for item in receipt.approval_decisions], ensure_ascii=True),
                receipt.payload_sha256,
                receipt.payload_bytes,
                receipt.dispatch_status,
                receipt.disclaimer,
            )
        except asyncpg.UniqueViolationError:
            raise privacy_receipt.ReceiptSecurityError("Receipt already exists and is immutable.") from None
        if inserted is None:
            raise privacy_receipt.ReceiptSecurityError("Receipt already exists and is immutable.")

    async def save(self, receipt: privacy_receipt.SanitizedPrivacyReceipt, *, actor_id: UUID) -> None:
        conn = await (self._connector or api.control)(self._config)
        try:
            async with conn.transaction():
                await self.save_in_transaction(conn, receipt, actor_id=actor_id)
        finally:
            await conn.close()

    async def fetch_in_transaction(
        self, conn: Any, receipt_id: UUID, *, org_id: UUID, actor_id: UUID
    ) -> privacy_receipt.SanitizedPrivacyReceipt | None:
        if not (isinstance(receipt_id, UUID) and isinstance(org_id, UUID) and isinstance(actor_id, UUID)):
            return None
        row = await conn.fetchrow(
            """
            SELECT receipt_id, org_id, actor_id, timestamp_utc, policy_version,
                   provider, model, sanitized_question, sanitized_outbound_content,
                   masked_categories, blocked_operations, permission_decisions,
                   approval_decisions, payload_sha256, payload_bytes,
                   dispatch_status, disclaimer
            FROM morphy_private.privacy_receipts
            WHERE receipt_id=$1 AND org_id=$2 AND actor_id=$3
            """,
            receipt_id,
            org_id,
            actor_id,
        )
        if not row:
            return None
        if not (
            hmac.compare_digest(str(row["org_id"]), str(org_id))
            and hmac.compare_digest(str(row["actor_id"]), str(actor_id))
        ):
            return None
        return privacy_receipt.SanitizedPrivacyReceipt.model_validate(
            {
                "receipt_id": row["receipt_id"],
                "timestamp_utc": row["timestamp_utc"],
                "policy_version": row["policy_version"],
                "org_id": row["org_id"],
                "provider": row["provider"],
                "model": row["model"],
                "sanitized_question": row["sanitized_question"],
                "sanitized_outbound_content": row["sanitized_outbound_content"],
                "masked_categories": tuple(_decode_json_list(row["masked_categories"])),
                "blocked_operations": tuple(_decode_json_list(row["blocked_operations"])),
                "permission_decisions": tuple(_decode_json_list(row["permission_decisions"])),
                "approval_decisions": tuple(_decode_json_list(row["approval_decisions"])),
                "payload_sha256": row["payload_sha256"],
                "payload_bytes": int(row["payload_bytes"]),
                "dispatch_status": row["dispatch_status"],
                "disclaimer": row["disclaimer"],
            }
        )

    async def fetch(
        self, receipt_id: UUID, *, org_id: UUID, actor_id: UUID
    ) -> privacy_receipt.SanitizedPrivacyReceipt | None:
        conn = await (self._connector or api.control)(self._config)
        try:
            async with conn.transaction():
                return await self.fetch_in_transaction(conn, receipt_id, org_id=org_id, actor_id=actor_id)
        finally:
            await conn.close()


class PostgresDispatchLedger:
    """Durable replay, grant-consumption, and revocation ledger inside PostgreSQL."""

    @staticmethod
    async def is_grant_or_policy_revoked(
        conn: Any, grant_id: UUID, policy_version: str
    ) -> bool:
        grant_revoked = await conn.fetchval(
            "SELECT EXISTS(SELECT 1 FROM morphy_private.privacy_revoked_grants WHERE grant_id=$1)",
            grant_id,
        )
        if grant_revoked:
            return True
        policy_revoked = await conn.fetchval(
            "SELECT EXISTS(SELECT 1 FROM morphy_private.privacy_revoked_policies WHERE policy_version=$1)",
            policy_version,
        )
        return bool(policy_revoked)

    @staticmethod
    async def revoke_grant(
        conn: Any,
        *,
        grant_id: UUID,
        org_id: UUID,
        revoked_by: UUID,
        reason_code: str = "revoked",
    ) -> None:
        await conn.execute(
            """
            INSERT INTO morphy_private.privacy_revoked_grants(grant_id, org_id, revoked_by, reason_code)
            VALUES($1, $2, $3, $4)
            ON CONFLICT (grant_id) DO NOTHING
            """,
            grant_id,
            org_id,
            revoked_by,
            reason_code[:64],
        )

    @staticmethod
    async def revoke_policy_version(
        conn: Any,
        *,
        policy_version: str,
        revoked_by: UUID,
        reason_code: str = "revoked",
    ) -> None:
        await conn.execute(
            """
            INSERT INTO morphy_private.privacy_revoked_policies(policy_version, revoked_by, reason_code)
            VALUES($1, $2, $3)
            ON CONFLICT (policy_version) DO NOTHING
            """,
            policy_version[:64],
            revoked_by,
            reason_code[:64],
        )

    @staticmethod
    async def reserve_nonce_and_grant(
        conn: Any,
        *,
        nonce: str,
        grant: privacy_dispatch.ReleaseGrant,
        org_id: UUID,
        actor_id: UUID,
    ) -> str | None:
        """Atomically reserve global SHA-256 nonce + single-use grant inside a tx."""
        nonce_hash = _hash_nonce(nonce)
        nonce_ok = await conn.fetchval(
            """
            INSERT INTO morphy_private.privacy_dispatch_nonces(nonce_sha256, org_id, actor_id, grant_id)
            VALUES($1, $2, $3, $4)
            ON CONFLICT (nonce_sha256) DO NOTHING
            RETURNING nonce_sha256
            """,
            nonce_hash,
            org_id,
            actor_id,
            grant.grant_id,
        )
        if nonce_ok is None:
            return "nonce_replayed"

        grant_ok = await conn.fetchval(
            """
            INSERT INTO morphy_private.privacy_consumed_grants(
                grant_id, org_id, actor_id, job_id, purpose, policy_version
            )
            VALUES($1, $2, $3, $4, $5, $6)
            ON CONFLICT (grant_id) DO NOTHING
            RETURNING grant_id
            """,
            grant.grant_id,
            org_id,
            actor_id,
            grant.job_id,
            grant.purpose,
            grant.policy_version,
        )
        if grant_ok is None:
            return "grant_already_consumed"
        return None


async def authorize_durable_dispatch(
    *,
    conn: Any,
    receipt_store: PostgresReceiptStore,
    grant: privacy_dispatch.ReleaseGrant,
    signing_secret: bytes,
    org_id: UUID,
    actor_id: UUID,
    job_id: UUID,
    purpose: str,
    nonce: str,
    current_policy_version: str,
    provider: str = "unspecified",
    model: str = "none",
    sanitized_question: str = "",
    outbound_payload: dict | None = None,
    sensitive_values: Sequence[str] = (),
    approval_decisions: Sequence[privacy_receipt.ApprovalDecision] = (),
    now: datetime | None = None,
    mark_dispatch_attempted: bool = False,
) -> privacy_dispatch.DispatchDecision:
    """Atomically authorize one outbound dispatch across replicas inside a DB transaction."""
    current_time = privacy_dispatch._to_utc(now or datetime.now(timezone.utc))
    outbound_text, outbound_cats = privacy_dispatch._extract_outbound_text(
        outbound_payload, sensitive_values=sensitive_values
    )

    async def _fail(
        reason: str,
        *,
        decision: str = "deny",
        status: str = "blocked",
        categories: Sequence[str] = (),
        include_expiry: bool = False,
    ) -> privacy_dispatch.DispatchDecision:
        receipt = privacy_dispatch._denied_receipt(
            org_id=org_id,
            provider=provider,
            model=model,
            policy_version=current_policy_version,
            scope="durable_dispatch",
            reason_code=reason,
            operation="atomic_dispatch",
            decision=decision,
            status=status,
            sanitized_question=sanitized_question,
            sanitized_outbound_content=outbound_text,
            masked_categories=categories,
            approval_decisions=approval_decisions,
            expires_at=grant.expires_at.isoformat() if include_expiry else None,
            sensitive_values=sensitive_values,
        )
        async with conn.transaction():
            await receipt_store.save_in_transaction(conn, receipt, actor_id=actor_id)
        return privacy_dispatch.DispatchDecision(
            allowed=False, reason_code=reason, receipt=receipt, prepared_body=None
        )

    if not isinstance(nonce, str) or not privacy_dispatch._NONCE_RE.fullmatch(nonce):
        return await _fail("invalid_nonce")

    async with conn.transaction():
        await conn.fetchval("SELECT id FROM public.organizations WHERE id=$1 FOR UPDATE", org_id)
        revoked = await PostgresDispatchLedger.is_grant_or_policy_revoked(
            conn, grant.grant_id, grant.policy_version
        )
        reason = privacy_dispatch._check_grant_binding(
            grant=grant,
            signing_secret=signing_secret,
            org_id=org_id,
            actor_id=actor_id,
            job_id=job_id,
            purpose=purpose,
            current_policy_version=current_policy_version,
            now=current_time,
            revoked_grant_ids=frozenset({grant.grant_id}) if revoked else frozenset(),
            revoked_policy_versions=frozenset(),
        )
        if reason is not None:
            decision_label = (
                "expired" if "expired" in reason
                else "revoked" if "revoked" in reason
                else "deny"
            )
            include_expiry = reason not in ("cross_workspace_mismatch", "actor_mismatch", "job_mismatch")
            receipt = privacy_dispatch._denied_receipt(
                org_id=org_id,
                provider=provider,
                model=model,
                policy_version=current_policy_version,
                scope="durable_dispatch",
                reason_code=reason,
                operation="atomic_dispatch",
                decision=decision_label,
                status="blocked",
                sanitized_question=sanitized_question,
                sanitized_outbound_content=outbound_text,
                approval_decisions=approval_decisions,
                expires_at=grant.expires_at.isoformat() if include_expiry else None,
                sensitive_values=sensitive_values,
            )
            await receipt_store.save_in_transaction(conn, receipt, actor_id=actor_id)
            return privacy_dispatch.DispatchDecision(
                allowed=False, reason_code=reason, receipt=receipt, prepared_body=None
            )

        q_cats = (
            privacy_receipt.detect_sensitive_categories(sanitized_question, sensitive_values=sensitive_values)
            if sanitized_question
            else ()
        )
        prepared_body: bytes | None = None
        payload_cats: tuple[str, ...] = outbound_cats
        if outbound_payload is not None:
            try:
                prepared = prepare_egress(outbound_payload, sensitive_values=tuple(sensitive_values))
                prepared_body = prepared.body
            except EgressBlocked as exc:
                payload_cats = tuple(sorted(set(payload_cats) | set(exc.receipt.categories)))
            except ValueError:
                await privacy_exposure_latch.consume_evaluation(conn, org_id, "withheld")
                receipt = privacy_dispatch._denied_receipt(
                    org_id=org_id,
                    provider=provider,
                    model=model,
                    policy_version=current_policy_version,
                    scope="durable_dispatch",
                    reason_code="invalid_outbound_envelope",
                    operation="atomic_dispatch",
                    decision="withheld",
                    status="withheld",
                    sanitized_question=sanitized_question,
                    sanitized_outbound_content=outbound_text,
                    approval_decisions=approval_decisions,
                    expires_at=grant.expires_at.isoformat(),
                    sensitive_values=sensitive_values,
                )
                await receipt_store.save_in_transaction(conn, receipt, actor_id=actor_id)
                return privacy_dispatch.DispatchDecision(
                    allowed=False, reason_code="invalid_outbound_envelope", receipt=receipt, prepared_body=None
                )
        else:
            prepared_body = privacy_receipt.canonical_preview_envelope()

        if q_cats or payload_cats:
            await privacy_exposure_latch.consume_evaluation(conn, org_id, "withheld")
            cats = tuple(sorted(set(q_cats) | set(payload_cats)))
            receipt = privacy_dispatch._denied_receipt(
                org_id=org_id,
                provider=provider,
                model=model,
                policy_version=current_policy_version,
                scope="durable_dispatch",
                reason_code="egress_content_blocked",
                operation="atomic_dispatch",
                decision="blocked",
                status="blocked",
                sanitized_question=sanitized_question,
                sanitized_outbound_content=outbound_text,
                masked_categories=cats,
                approval_decisions=approval_decisions,
                expires_at=grant.expires_at.isoformat(),
                sensitive_values=sensitive_values,
            )
            await receipt_store.save_in_transaction(conn, receipt, actor_id=actor_id)
            return privacy_dispatch.DispatchDecision(
                allowed=False, reason_code="egress_content_blocked", receipt=receipt, prepared_body=None
            )

        # Replay checks + latch consumption happen atomically inside the SAME DB tx.
        replay_err = await PostgresDispatchLedger.reserve_nonce_and_grant(
            conn, nonce=nonce, grant=grant, org_id=org_id, actor_id=actor_id
        )
        if replay_err is not None:
            receipt = privacy_dispatch._denied_receipt(
                org_id=org_id,
                provider=provider,
                model=model,
                policy_version=current_policy_version,
                scope="durable_dispatch",
                reason_code=replay_err,
                operation="atomic_dispatch",
                decision="deny",
                status="blocked",
                sanitized_question=sanitized_question,
                sanitized_outbound_content=outbound_text,
                approval_decisions=approval_decisions,
                expires_at=grant.expires_at.isoformat(),
                sensitive_values=sensitive_values,
            )
            await receipt_store.save_in_transaction(conn, receipt, actor_id=actor_id)
            return privacy_dispatch.DispatchDecision(
                allowed=False, reason_code=replay_err, receipt=receipt, prepared_body=None
            )

        latch_decision = await privacy_exposure_latch.consume_evaluation(conn, org_id, "dry_run_passed")
        if latch_decision != "dry_run_passed":
            receipt = privacy_dispatch._denied_receipt(
                org_id=org_id,
                provider=provider,
                model=model,
                policy_version=current_policy_version,
                scope="durable_dispatch",
                reason_code="exposure_latch_exhausted",
                operation="atomic_dispatch",
                decision="withheld",
                status="withheld",
                sanitized_question=sanitized_question,
                sanitized_outbound_content=outbound_text,
                approval_decisions=approval_decisions,
                expires_at=grant.expires_at.isoformat(),
                sensitive_values=sensitive_values,
            )
            await receipt_store.save_in_transaction(conn, receipt, actor_id=actor_id)
            return privacy_dispatch.DispatchDecision(
                allowed=False, reason_code="exposure_latch_exhausted", receipt=receipt, prepared_body=None
            )

        dispatch_status = "dispatch_attempted" if mark_dispatch_attempted else "prepared"
        receipt = privacy_receipt.build_privacy_receipt(
            org_id=org_id,
            provider=provider,
            model=model,
            dispatch_status=dispatch_status,  # type: ignore[arg-type]
            sanitized_question=sanitized_question,
            sanitized_outbound_content=outbound_text,
            permission_decisions=(
                privacy_receipt.PermissionDecision(
                    decision="allow",
                    policy_version=current_policy_version,
                    scope="durable_dispatch",
                    expires_at=grant.expires_at.isoformat(),
                ),
            ),
            approval_decisions=approval_decisions,
            outbound_bytes=prepared_body,
            policy_version=current_policy_version,
            sensitive_values=sensitive_values,
        )
        await receipt_store.save_in_transaction(conn, receipt, actor_id=actor_id)
        return privacy_dispatch.DispatchDecision(
            allowed=True, reason_code=None, receipt=receipt, prepared_body=prepared_body
        )
