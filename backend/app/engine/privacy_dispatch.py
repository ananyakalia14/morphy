"""Purpose-bound, expiring release grants and atomic dispatch authorization.

Fail-closed authorization layer integrating with the conservative workspace-wide
exposure latch (``privacy_exposure_latch.consume_evaluation``). Never weakens or
resets the latch, and always returns a ``SanitizedPrivacyReceipt``.
"""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json
import re
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, field_validator, model_validator

from .privacy_egress import EgressBlocked, prepare_egress
from .privacy_exposure_latch import consume_evaluation
from .privacy_receipt import (
    ApprovalDecision,
    BlockedOperation,
    PermissionDecision,
    ReceiptStore,
    SanitizedPrivacyReceipt,
    build_privacy_receipt,
    canonical_preview_envelope,
    detect_sensitive_categories,
)

GRANT_VERSION = "morphy-release-grant-v1"
MAX_GRANT_TTL_SECONDS = 3600
MIN_SECRET_BYTES = 16

_SAFE_PURPOSE_RE = re.compile(r"^[a-z0-9][a-z0-9_.:-]{2,63}$")
_SAFE_POLICY_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.:/-]{0,63}$")
_NONCE_RE = re.compile(r"^[A-Za-z0-9_-]{16,128}$")
_HMAC_RE = re.compile(r"^[0-9a-f]{64}$")


def _to_utc(dt: datetime) -> datetime:
    if not isinstance(dt, datetime) or dt.tzinfo is None or dt.utcoffset() is None:
        raise ValueError("Timestamp must be timezone-aware UTC.")
    return dt.astimezone(timezone.utc)


def _canonical_grant_bytes(
    *,
    grant_id: UUID,
    org_id: UUID,
    actor_id: UUID,
    job_id: UUID,
    purpose: str,
    allowed_positions: tuple[int, ...],
    issued_at: datetime,
    expires_at: datetime,
    policy_version: str,
) -> bytes:
    payload = [
        GRANT_VERSION,
        str(grant_id),
        str(org_id),
        str(actor_id),
        str(job_id),
        purpose,
        list(sorted(allowed_positions)),
        _to_utc(issued_at).isoformat(),
        _to_utc(expires_at).isoformat(),
        policy_version,
    ]
    return json.dumps(payload, ensure_ascii=True, separators=(",", ":"), allow_nan=False).encode("utf-8")


def _check_secret(secret: bytes) -> None:
    if not isinstance(secret, bytes) or len(secret) < MIN_SECRET_BYTES:
        raise ValueError("Release grant signing secret is missing or too short.")


class ReleaseGrant(BaseModel):
    """Purpose-bound, expiring, HMAC-authenticated release permission."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    grant_id: UUID
    org_id: UUID
    actor_id: UUID
    job_id: UUID
    purpose: str
    allowed_positions: tuple[StrictInt, ...] = ()
    issued_at: datetime
    expires_at: datetime
    policy_version: str
    binding_hmac: str = Field(repr=False)
    revoked: StrictBool = False

    @field_validator("purpose")
    @classmethod
    def _validate_purpose(cls, value: str) -> str:
        if not isinstance(value, str) or not _SAFE_PURPOSE_RE.fullmatch(value):
            raise ValueError("Invalid grant purpose.")
        return value

    @field_validator("policy_version")
    @classmethod
    def _validate_policy_version(cls, value: str) -> str:
        if not isinstance(value, str) or not _SAFE_POLICY_RE.fullmatch(value):
            raise ValueError("Invalid policy version.")
        return value

    @field_validator("allowed_positions")
    @classmethod
    def _validate_positions(cls, value: tuple[int, ...]) -> tuple[int, ...]:
        if len(value) > 64 or any(type(p) is not int or p < 0 or p > 1024 for p in value):
            raise ValueError("Invalid allowed_positions.")
        if len(set(value)) != len(value):
            raise ValueError("Duplicate positions are not allowed.")
        return tuple(sorted(value))

    @field_validator("issued_at", "expires_at")
    @classmethod
    def _validate_utc(cls, value: datetime) -> datetime:
        return _to_utc(value)

    @field_validator("binding_hmac")
    @classmethod
    def _validate_hmac(cls, value: str) -> str:
        if not isinstance(value, str) or not _HMAC_RE.fullmatch(value):
            raise ValueError("Invalid binding_hmac format.")
        return value

    @model_validator(mode="after")
    def _validate_window(self) -> "ReleaseGrant":
        if self.expires_at <= self.issued_at:
            raise ValueError("expires_at must be strictly after issued_at.")
        if (self.expires_at - self.issued_at).total_seconds() > MAX_GRANT_TTL_SECONDS:
            raise ValueError("Grant TTL exceeds maximum allowed window.")
        return self


def compute_grant_hmac(secret: bytes, grant: ReleaseGrant) -> str:
    """Compute canonical HMAC-SHA256 binding all immutable grant fields."""
    _check_secret(secret)
    message = _canonical_grant_bytes(
        grant_id=grant.grant_id,
        org_id=grant.org_id,
        actor_id=grant.actor_id,
        job_id=grant.job_id,
        purpose=grant.purpose,
        allowed_positions=grant.allowed_positions,
        issued_at=grant.issued_at,
        expires_at=grant.expires_at,
        policy_version=grant.policy_version,
    )
    return hmac.new(secret, message, hashlib.sha256).hexdigest()


def issue_release_grant(
    secret: bytes,
    *,
    org_id: UUID,
    actor_id: UUID,
    job_id: UUID,
    purpose: str,
    allowed_positions: tuple[int, ...],
    policy_version: str,
    issued_at: datetime | None = None,
    ttl_seconds: int = 300,
    grant_id: UUID | None = None,
) -> ReleaseGrant:
    """Issue a signed, expiring, purpose-bound release grant."""
    _check_secret(secret)
    if type(ttl_seconds) is not int or not 1 <= ttl_seconds <= MAX_GRANT_TTL_SECONDS:
        raise ValueError("ttl_seconds must be between 1 and MAX_GRANT_TTL_SECONDS.")
    gid = grant_id or uuid4()
    start = _to_utc(issued_at or datetime.now(timezone.utc))
    end = start + timedelta(seconds=ttl_seconds)
    mac = hmac.new(
        secret,
        _canonical_grant_bytes(
            grant_id=gid,
            org_id=org_id,
            actor_id=actor_id,
            job_id=job_id,
            purpose=purpose,
            allowed_positions=tuple(allowed_positions),
            issued_at=start,
            expires_at=end,
            policy_version=policy_version,
        ),
        hashlib.sha256,
    ).hexdigest()
    return ReleaseGrant(
        grant_id=gid,
        org_id=org_id,
        actor_id=actor_id,
        job_id=job_id,
        purpose=purpose,
        allowed_positions=tuple(allowed_positions),
        issued_at=start,
        expires_at=end,
        policy_version=policy_version,
        binding_hmac=mac,
        revoked=False,
    )


class InMemoryLatchConn:
    """In-memory async connection matching ``privacy_exposure_latch.consume_evaluation``.

    Strictly one-shot per ``org_id`` with no reset or expiry API.
    """

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._consumed: set[UUID] = set()

    async def fetchval(self, sql: str, org_id: UUID) -> UUID | None:
        if "ON CONFLICT(org_id) DO NOTHING RETURNING org_id" not in sql:
            raise ValueError("Unexpected exposure latch SQL.")
        async with self._lock:
            if org_id in self._consumed:
                return None
            self._consumed.add(org_id)
            return org_id


@dataclass(frozen=True)
class DispatchDecision:
    allowed: bool
    reason_code: str | None
    receipt: SanitizedPrivacyReceipt
    prepared_body: bytes | None = field(default=None, repr=False)


class DispatchState:
    """Atomic in-process replay, grant-consumption, and revocation registry."""

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._used_nonces: set[str] = set()
        self._consumed_grants: set[UUID] = set()
        self._revoked_grants: set[UUID] = set()
        self._revoked_policies: set[str] = set()

    async def revoke_grant(self, grant_id: UUID) -> None:
        async with self._lock:
            self._revoked_grants.add(grant_id)

    async def revoke_policy_version(self, policy_version: str) -> None:
        async with self._lock:
            self._revoked_policies.add(policy_version)


def _check_grant_binding(
    *,
    grant: ReleaseGrant,
    signing_secret: bytes,
    org_id: UUID,
    actor_id: UUID,
    job_id: UUID,
    purpose: str,
    current_policy_version: str,
    now: datetime,
    revoked_grant_ids: frozenset[UUID],
    revoked_policy_versions: frozenset[str],
) -> str | None:
    """Return a coarse reason code on failure, or ``None`` when binding is valid."""
    try:
        _check_secret(signing_secret)
        now_utc = _to_utc(now)
    except ValueError:
        return "invalid_security_context"

    # Cross-tenant / actor / job binding checks first (constant-time comparisons).
    if not hmac.compare_digest(str(grant.org_id), str(org_id)):
        return "cross_workspace_mismatch"
    if not hmac.compare_digest(str(grant.actor_id), str(actor_id)):
        return "actor_mismatch"
    if not hmac.compare_digest(str(grant.job_id), str(job_id)):
        return "job_mismatch"

    # HMAC verification before trusting any grant claim.
    expected_mac = compute_grant_hmac(signing_secret, grant)
    if not hmac.compare_digest(grant.binding_hmac, expected_mac):
        return "invalid_binding_hmac"

    if grant.revoked or grant.grant_id in revoked_grant_ids:
        return "grant_revoked"
    if grant.policy_version in revoked_policy_versions:
        return "policy_version_revoked"
    if not hmac.compare_digest(grant.policy_version.encode("utf-8"), current_policy_version.encode("utf-8")):
        return "policy_version_mismatch"
    if not hmac.compare_digest(grant.purpose.encode("utf-8"), purpose.encode("utf-8")):
        return "purpose_mismatch"
    if not (grant.issued_at <= now_utc < grant.expires_at):
        return "grant_expired_or_not_yet_valid"
    if (grant.expires_at - grant.issued_at).total_seconds() > MAX_GRANT_TTL_SECONDS:
        return "grant_ttl_exceeded"
    return None


def _extract_outbound_text(payload: dict | bytes | str | None, *, sensitive_values: Sequence[str] = ()) -> tuple[str, tuple[str, ...]]:
    if payload is None:
        return "", ()
    if isinstance(payload, dict):
        messages = payload.get("messages")
        if isinstance(messages, list):
            text = "\n".join(
                m["content"] for m in messages if isinstance(m, dict) and isinstance(m.get("content"), str)
            )
        else:
            text = json.dumps(payload, ensure_ascii=True, separators=(",", ":"))
    elif isinstance(payload, bytes):
        text = payload.decode("utf-8", errors="replace")
    elif isinstance(payload, str):
        text = payload
    else:
        raise ValueError("Unsupported outbound payload type.")
    cats = detect_sensitive_categories(text, sensitive_values=sensitive_values)
    if cats:
        return f"[REDACTED:{','.join(cats)}]", cats
    if len(text) > 8000:
        return "[OMITTED:exceeds_receipt_limit]", ()
    return text, ()


def _denied_receipt(
    *,
    org_id: UUID,
    provider: str,
    model: str,
    policy_version: str,
    scope: str,
    reason_code: str,
    operation: str,
    decision: str = "deny",
    status: str = "blocked",
    sanitized_question: str = "",
    sanitized_outbound_content: str = "",
    masked_categories: Sequence[str] = (),
    approval_decisions: Sequence[ApprovalDecision] = (),
    expires_at: str | None = None,
    sensitive_values: Sequence[str] = (),
) -> SanitizedPrivacyReceipt:
    return build_privacy_receipt(
        org_id=org_id,
        provider=provider,
        model=model,
        dispatch_status=status,  # type: ignore[arg-type]
        sanitized_question=sanitized_question,
        sanitized_outbound_content=sanitized_outbound_content,
        masked_categories=masked_categories,
        blocked_operations=(BlockedOperation(operation=operation, reason_code=reason_code),),
        permission_decisions=(
            PermissionDecision(
                decision=decision,  # type: ignore[arg-type]
                policy_version=policy_version,
                scope=scope,
                expires_at=expires_at,
            ),
        ),
        approval_decisions=approval_decisions,
        policy_version=policy_version,
        sensitive_values=sensitive_values,
    )


async def preview_release_grant(
    *,
    grant: ReleaseGrant,
    signing_secret: bytes,
    org_id: UUID,
    actor_id: UUID,
    job_id: UUID,
    purpose: str,
    current_policy_version: str,
    provider: str = "dry-run",
    model: str = "none",
    sanitized_question: str = "",
    sanitized_outbound_content: str = "",
    sensitive_values: Sequence[str] = (),
    revoked_grant_ids: frozenset[UUID] = frozenset(),
    revoked_policy_versions: frozenset[str] = frozenset(),
    approval_decisions: Sequence[ApprovalDecision] = (),
    now: datetime | None = None,
    receipt_store: ReceiptStore | None = None,
) -> DispatchDecision:
    """Dry-run validation of a ReleaseGrant without consuming nonces or latch.

    NEVER enables raw customer-data egress or invokes any network transport.
    """
    current_time = _to_utc(now or datetime.now(timezone.utc))
    reason = _check_grant_binding(
        grant=grant,
        signing_secret=signing_secret,
        org_id=org_id,
        actor_id=actor_id,
        job_id=job_id,
        purpose=purpose,
        current_policy_version=current_policy_version,
        now=current_time,
        revoked_grant_ids=revoked_grant_ids,
        revoked_policy_versions=revoked_policy_versions,
    )
    if reason is not None:
        decision_label = (
            "expired" if "expired" in reason
            else "revoked" if "revoked" in reason
            else "deny"
        )
        # Never leak grant expiry/purpose/policy metadata across workspaces.
        safe_expiry = None if reason in ("cross_workspace_mismatch", "actor_mismatch", "job_mismatch") else grant.expires_at.isoformat()
        receipt = _denied_receipt(
            org_id=org_id,
            provider=provider,
            model=model,
            policy_version=current_policy_version,
            scope="dry_run_preview",
            reason_code=reason,
            operation="dispatch_preview",
            decision=decision_label,
            status="withheld",
            sanitized_question=sanitized_question,
            sanitized_outbound_content=sanitized_outbound_content,
            approval_decisions=approval_decisions,
            expires_at=safe_expiry,
            sensitive_values=sensitive_values,
        )
        if receipt_store is not None:
            await receipt_store.save(receipt, actor_id=actor_id)
        return DispatchDecision(allowed=False, reason_code=reason, receipt=receipt, prepared_body=None)

    q_cats = detect_sensitive_categories(sanitized_question, sensitive_values=sensitive_values) if sanitized_question else ()
    o_cats = detect_sensitive_categories(sanitized_outbound_content, sensitive_values=sensitive_values) if sanitized_outbound_content else ()
    if q_cats or o_cats:
        cats = tuple(sorted(set(q_cats) | set(o_cats)))
        receipt = _denied_receipt(
            org_id=org_id,
            provider=provider,
            model=model,
            policy_version=current_policy_version,
            scope="dry_run_preview",
            reason_code="egress_content_blocked",
            operation="dispatch_preview",
            decision="blocked",
            status="blocked",
            sanitized_question=sanitized_question,
            sanitized_outbound_content=sanitized_outbound_content,
            masked_categories=cats,
            approval_decisions=approval_decisions,
            expires_at=grant.expires_at.isoformat(),
            sensitive_values=sensitive_values,
        )
        if receipt_store is not None:
            await receipt_store.save(receipt, actor_id=actor_id)
        return DispatchDecision(allowed=False, reason_code="egress_content_blocked", receipt=receipt, prepared_body=None)

    preview_bytes = canonical_preview_envelope()
    receipt = build_privacy_receipt(
        org_id=org_id,
        provider=provider,
        model=model,
        dispatch_status="prepared",
        sanitized_question=sanitized_question,
        sanitized_outbound_content=sanitized_outbound_content,
        permission_decisions=(
            PermissionDecision(
                decision="preview",
                policy_version=current_policy_version,
                scope="dry_run_preview",
                expires_at=grant.expires_at.isoformat(),
            ),
        ),
        approval_decisions=approval_decisions,
        outbound_bytes=preview_bytes,
        policy_version=current_policy_version,
        sensitive_values=sensitive_values,
    )
    if receipt_store is not None:
        await receipt_store.save(receipt, actor_id=actor_id)
    return DispatchDecision(allowed=True, reason_code=None, receipt=receipt, prepared_body=preview_bytes)


async def authorize_atomic_dispatch(
    *,
    state: DispatchState,
    latch_conn,
    grant: ReleaseGrant,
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
    revoked_grant_ids: frozenset[UUID] = frozenset(),
    revoked_policy_versions: frozenset[str] = frozenset(),
    approval_decisions: Sequence[ApprovalDecision] = (),
    policy_version_loader: Callable[[], Awaitable[str]] | None = None,
    revocation_checker: Callable[[UUID, str], Awaitable[bool]] | None = None,
    now: datetime | None = None,
    receipt_store: ReceiptStore | None = None,
    mark_dispatch_attempted: bool = False,
) -> DispatchDecision:
    """Atomically authorize a single outbound dispatch or fail closed.

    Enforces:
    - exact org/actor/job binding and canonical HMAC-SHA256 verification
    - purpose match, non-expired UTC window, and non-revoked grant/policy
    - policy-version match, re-checked after optional async reload (TOCTOU guard)
    - global single-use nonce and single-use grant consumption
    - conservative workspace-wide exposure latch via ``consume_evaluation``
    - local egress inspection via ``privacy_egress.prepare_egress``
    - atomic single-winner concurrency under ``state._lock``
    """
    current_time = _to_utc(now or datetime.now(timezone.utc))
    outbound_text, outbound_cats = _extract_outbound_text(outbound_payload, sensitive_values=sensitive_values)

    async def _fail(reason: str, *, decision: str = "deny", status: str = "blocked",
                    categories: Sequence[str] = (), include_expiry: bool = False) -> DispatchDecision:
        receipt = _denied_receipt(
            org_id=org_id,
            provider=provider,
            model=model,
            policy_version=current_policy_version,
            scope="atomic_dispatch",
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
        if receipt_store is not None:
            await receipt_store.save(receipt, actor_id=actor_id)
        return DispatchDecision(allowed=False, reason_code=reason, receipt=receipt, prepared_body=None)

    if not isinstance(nonce, str) or not _NONCE_RE.fullmatch(nonce):
        return await _fail("invalid_nonce")

    async with state._lock:
        combined_revoked_grants = revoked_grant_ids | state._revoked_grants
        combined_revoked_policies = revoked_policy_versions | state._revoked_policies

        reason = _check_grant_binding(
            grant=grant,
            signing_secret=signing_secret,
            org_id=org_id,
            actor_id=actor_id,
            job_id=job_id,
            purpose=purpose,
            current_policy_version=current_policy_version,
            now=current_time,
            revoked_grant_ids=combined_revoked_grants,
            revoked_policy_versions=combined_revoked_policies,
        )
        if reason is not None:
            decision_label = (
                "expired" if "expired" in reason
                else "revoked" if "revoked" in reason
                else "deny"
            )
            include_expiry = reason not in ("cross_workspace_mismatch", "actor_mismatch", "job_mismatch")
            return await _fail(reason, decision=decision_label, status="blocked", include_expiry=include_expiry)

        # Replay checks: nonces are tracked globally across queries and workspaces.
        if nonce in state._used_nonces:
            return await _fail("nonce_replayed", include_expiry=True)
        if grant.grant_id in state._consumed_grants:
            return await _fail("grant_already_consumed", include_expiry=True)

        # Optional TOCTOU re-validation against live policy version / revocation state.
        effective_policy = current_policy_version
        if policy_version_loader is not None:
            loaded_policy = await policy_version_loader()
            if not isinstance(loaded_policy, str) or not hmac.compare_digest(loaded_policy.encode("utf-8"), grant.policy_version.encode("utf-8")):
                return await _fail("policy_version_changed_during_dispatch", include_expiry=True)
            effective_policy = loaded_policy
        if revocation_checker is not None:
            if await revocation_checker(grant.grant_id, effective_policy):
                state._revoked_grants.add(grant.grant_id)
                return await _fail("grant_revoked_during_dispatch", decision="revoked", include_expiry=True)
        if (grant.grant_id in state._revoked_grants
                or effective_policy in state._revoked_policies):
            return await _fail("grant_or_policy_revoked", decision="revoked", include_expiry=True)

        # Inspect outbound payload and question before touching the latch.
        q_cats = detect_sensitive_categories(sanitized_question, sensitive_values=sensitive_values) if sanitized_question else ()
        prepared_body: bytes | None = None
        payload_cats: tuple[str, ...] = outbound_cats
        if outbound_payload is not None:
            try:
                prepared = prepare_egress(outbound_payload, sensitive_values=tuple(sensitive_values))
                prepared_body = prepared.body
            except EgressBlocked as exc:
                payload_cats = tuple(sorted(set(payload_cats) | set(exc.receipt.categories)))
            except ValueError:
                await consume_evaluation(latch_conn, org_id, "withheld")
                return await _fail("invalid_outbound_envelope", status="withheld", decision="withheld", include_expiry=True)
        else:
            prepared_body = canonical_preview_envelope()

        if q_cats or payload_cats:
            # Conservative latch is consumed even when evaluation is withheld.
            await consume_evaluation(latch_conn, org_id, "withheld")
            return await _fail(
                "egress_content_blocked",
                decision="blocked",
                status="blocked",
                categories=tuple(sorted(set(q_cats) | set(payload_cats))),
                include_expiry=True,
            )

        # Final atomic latch evaluation. Never bypassed or weakened.
        latch_decision = await consume_evaluation(latch_conn, org_id, "dry_run_passed")
        if latch_decision != "dry_run_passed":
            return await _fail(
                "exposure_latch_exhausted",
                decision="withheld",
                status="withheld",
                include_expiry=True,
            )

        # Mark nonce and grant consumed atomically before releasing the lock.
        state._used_nonces.add(nonce)
        state._consumed_grants.add(grant.grant_id)

        dispatch_status = "dispatch_attempted" if mark_dispatch_attempted else "prepared"
        receipt = build_privacy_receipt(
            org_id=org_id,
            provider=provider,
            model=model,
            dispatch_status=dispatch_status,  # type: ignore[arg-type]
            sanitized_question=sanitized_question,
            sanitized_outbound_content=outbound_text,
            permission_decisions=(
                PermissionDecision(
                    decision="allow",
                    policy_version=effective_policy,
                    scope="atomic_dispatch",
                    expires_at=grant.expires_at.isoformat(),
                ),
            ),
            approval_decisions=approval_decisions,
            outbound_bytes=prepared_body,
            policy_version=effective_policy,
            sensitive_values=sensitive_values,
        )
        if receipt_store is not None:
            await receipt_store.save(receipt, actor_id=actor_id)
        return DispatchDecision(allowed=True, reason_code=None, receipt=receipt, prepared_body=prepared_body)
