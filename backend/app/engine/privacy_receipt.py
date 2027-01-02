"""Immutable, strictly redacted privacy receipts for staging/local verification.

Heuristics are defense in depth, not formal differential privacy or proof of
complete PII detection. Every receipt rejects raw secrets and known sensitive
values in metadata fields and guarantees sanitized text fields contain no
detectable sensitive material before the receipt object can be constructed.
"""
from __future__ import annotations

from collections import OrderedDict
from datetime import datetime, timezone
from hashlib import sha256
import hmac
import json
import re
import threading
from typing import Literal, Protocol, Sequence, runtime_checkable
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, StrictInt, field_validator, model_validator

from .privacy_egress import POLICY_VERSION as DEFAULT_POLICY_VERSION
from .privacy_egress import _CONFUSABLES, _normalized, inspect_text

RECEIPT_DISCLAIMER = (
    "Heuristic masking and pattern inspection provide defense in depth only; "
    "they are not formal differential privacy and do not prove complete PII detection."
)

DispatchStatus = Literal[
    "prepared",
    "blocked",
    "dispatch_attempted",
    "http_response_received",
    "withheld",
]

PermissionOutcome = Literal[
    "allow",
    "deny",
    "withheld",
    "dry_run_passed",
    "blocked",
    "expired",
    "revoked",
    "preview",
]

_SAFE_CODE_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.:/-]{0,127}$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_ISO_UTC_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|\+00:00)$")
_REDACTED_MARKER_RE = re.compile(r"^\[REDACTED:[a-z0-9_]+(?:,[a-z0-9_]+)*\]$")

# Supplemental secret checks beyond privacy_egress._PATTERNS to catch shorter
# tokens, bare Bearer values, PEM footers, and key-value secret assignments.
_RECEIPT_SECRET_RE = re.compile(
    r"(?i)(?:"
    r"\bsk[-_][a-z0-9_-]{4,}"
    r"|\b(?:gsk_|gh[pousr]_|xox[baprs]-)[a-z0-9_-]{4,}"
    r"|\bAKIA[A-Z0-9]{16}\b"
    r"|\bbearer\s+[^\s]{4,}"
    r"|-----(?:BEGIN|END)\s+[A-Z0-9 ]*PRIVATE KEY-----"
    r"|\b(?:password|passwd|api[_ -]?key|access[_ -]?token|private[_ -]?key|secret)\s*[:=]\s*['\"]?[^\s,'\"]{2,}"
    r")"
)

_MAX_TEXT_LEN = 8000
_MAX_QUESTION_LEN = 2000
_MAX_LIST_ITEMS = 64
_MAX_IDENTIFIER_LEN = 128


class ReceiptSecurityError(ValueError):
    """Raised without echoing caller input when receipt redaction or validation fails."""

    def __init__(self, message: str = "Privacy receipt rejected unsafe or invalid content."):
        super().__init__(message)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _validate_utc_iso(value: str) -> str:
    if not isinstance(value, str) or not _ISO_UTC_RE.fullmatch(value):
        raise ReceiptSecurityError("Timestamp must be ISO-8601 UTC.")
    normalized = value[:-1] + "+00:00" if value.endswith("Z") else value
    parsed = datetime.fromisoformat(normalized)
    if parsed.tzinfo is None or parsed.utcoffset() != timezone.utc.utcoffset(parsed):
        raise ReceiptSecurityError("Timestamp must be timezone-aware UTC.")
    return normalized


def detect_sensitive_categories(text: str, *, sensitive_values: Sequence[str] = ()) -> tuple[str, ...]:
    if not isinstance(text, str):
        raise ReceiptSecurityError("Receipt text field must be a string.")
    codes = set(inspect_text(text, sensitive_values=tuple(sensitive_values)))
    normalized = _normalized(text)
    confusable = normalized.translate(_CONFUSABLES)
    if _RECEIPT_SECRET_RE.search(normalized) or _RECEIPT_SECRET_RE.search(confusable):
        codes.add("secret")
    return tuple(sorted(codes))


_detect_sensitive_categories = detect_sensitive_categories


def _assert_safe_metadata(value: str, *, field_name: str, sensitive_values: Sequence[str] = (),
                          allow_spaces: bool = False) -> str:
    if not isinstance(value, str) or not 1 <= len(value) <= _MAX_IDENTIFIER_LEN:
        raise ReceiptSecurityError(f"Invalid {field_name} field.")
    if any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise ReceiptSecurityError(f"Invalid control character in {field_name}.")
    if not allow_spaces and not _SAFE_CODE_RE.fullmatch(value):
        raise ReceiptSecurityError(f"Invalid format in {field_name}.")
    if _detect_sensitive_categories(value, sensitive_values=sensitive_values):
        raise ReceiptSecurityError(f"Sensitive material rejected in {field_name}.")
    return value


def _sanitize_text(text: str, *, max_length: int, sensitive_values: Sequence[str] = ()) -> tuple[str, tuple[str, ...]]:
    if not isinstance(text, str) or len(text) > max_length:
        raise ReceiptSecurityError("Receipt text exceeds bounds or has invalid type.")
    if not text:
        return "", ()
    categories = _detect_sensitive_categories(text, sensitive_values=sensitive_values)
    if categories:
        # Whole-field replacement prevents partial secret fragments or confusable
        # remnants from surviving in the receipt.
        redacted = f"[REDACTED:{','.join(categories)}]"
        if _detect_sensitive_categories(redacted, sensitive_values=sensitive_values):
            return "[REDACTED:sensitive]", categories
        return redacted, categories
    return text, ()


class BlockedOperation(BaseModel):
    """Redacted record of a blocked operation; never contains raw values."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    operation: str
    reason_code: str

    @field_validator("operation", "reason_code")
    @classmethod
    def _validate_codes(cls, value: str, info) -> str:
        return _assert_safe_metadata(value, field_name=info.field_name)


class PermissionDecision(BaseModel):
    """Policy permission decision without raw payloads or credentials."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    decision: PermissionOutcome
    policy_version: str
    scope: str
    expires_at: str | None = None

    @field_validator("policy_version", "scope")
    @classmethod
    def _validate_identifiers(cls, value: str, info) -> str:
        return _assert_safe_metadata(value, field_name=info.field_name)

    @field_validator("expires_at")
    @classmethod
    def _validate_expiry(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _validate_utc_iso(value)


class ApprovalDecision(BaseModel):
    """Reviewer approval metadata only; never reviewer keys or raw payloads."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    approval_id: str
    status: str
    reviewer_role: str
    attested_at: str

    @field_validator("approval_id", "status", "reviewer_role")
    @classmethod
    def _validate_identifiers(cls, value: str, info) -> str:
        return _assert_safe_metadata(value, field_name=info.field_name)

    @field_validator("attested_at")
    @classmethod
    def _validate_attested_at(cls, value: str) -> str:
        return _validate_utc_iso(value)


class SanitizedPrivacyReceipt(BaseModel):
    """Immutable, tenant-scoped, strictly redacted privacy receipt."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    receipt_id: UUID
    timestamp_utc: str
    policy_version: str
    org_id: UUID
    provider: str
    model: str
    sanitized_question: str
    sanitized_outbound_content: str
    masked_categories: tuple[str, ...] = ()
    blocked_operations: tuple[BlockedOperation, ...] = ()
    permission_decisions: tuple[PermissionDecision, ...] = ()
    approval_decisions: tuple[ApprovalDecision, ...] = ()
    payload_sha256: str | None = None
    payload_bytes: StrictInt = Field(default=0, ge=0)
    dispatch_status: DispatchStatus
    disclaimer: str = RECEIPT_DISCLAIMER

    @field_validator("timestamp_utc")
    @classmethod
    def _check_timestamp(cls, value: str) -> str:
        return _validate_utc_iso(value)

    @field_validator("policy_version", "provider", "model")
    @classmethod
    def _check_metadata(cls, value: str, info) -> str:
        return _assert_safe_metadata(value, field_name=info.field_name)

    @field_validator("sanitized_question")
    @classmethod
    def _check_question(cls, value: str) -> str:
        if not isinstance(value, str) or len(value) > _MAX_QUESTION_LEN:
            raise ReceiptSecurityError("Invalid sanitized_question.")
        if _detect_sensitive_categories(value):
            raise ReceiptSecurityError("Unredacted sensitive content rejected in sanitized_question.")
        return value

    @field_validator("sanitized_outbound_content")
    @classmethod
    def _check_outbound(cls, value: str) -> str:
        if not isinstance(value, str) or len(value) > _MAX_TEXT_LEN:
            raise ReceiptSecurityError("Invalid sanitized_outbound_content.")
        if _detect_sensitive_categories(value):
            raise ReceiptSecurityError("Unredacted sensitive content rejected in sanitized_outbound_content.")
        return value

    @field_validator("masked_categories")
    @classmethod
    def _check_categories(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if len(value) > _MAX_LIST_ITEMS:
            raise ReceiptSecurityError("Too many masked_categories.")
        cleaned = {_assert_safe_metadata(item, field_name="masked_category") for item in value}
        return tuple(sorted(cleaned))

    @field_validator("blocked_operations", "permission_decisions", "approval_decisions")
    @classmethod
    def _check_bounded_lists(cls, value: tuple) -> tuple:
        if len(value) > _MAX_LIST_ITEMS:
            raise ReceiptSecurityError("Receipt decision list exceeds maximum length.")
        return value

    @field_validator("payload_sha256")
    @classmethod
    def _check_sha256(cls, value: str | None) -> str | None:
        if value is not None and not _SHA256_RE.fullmatch(value):
            raise ReceiptSecurityError("payload_sha256 must be 64 lowercase hex characters.")
        return value

    @field_validator("disclaimer")
    @classmethod
    def _check_disclaimer(cls, value: str) -> str:
        if not isinstance(value, str) or not value.strip() or len(value) > 512:
            raise ReceiptSecurityError("Invalid disclaimer.")
        if _detect_sensitive_categories(value):
            raise ReceiptSecurityError("Sensitive material rejected in disclaimer.")
        return value

    @model_validator(mode="after")
    def _check_status_and_digest_invariant(self) -> "SanitizedPrivacyReceipt":
        if self.dispatch_status in ("blocked", "withheld"):
            if self.payload_sha256 is not None or self.payload_bytes != 0:
                raise ReceiptSecurityError(
                    "Blocked or withheld receipts must not carry payload digest or size."
                )
        elif self.payload_sha256 is None:
            raise ReceiptSecurityError(
                "Prepared or dispatched receipts must include payload_sha256."
            )
        return self


def build_privacy_receipt(
    *,
    org_id: UUID,
    provider: str,
    model: str,
    dispatch_status: DispatchStatus,
    sanitized_question: str = "",
    sanitized_outbound_content: str = "",
    masked_categories: Sequence[str] = (),
    blocked_operations: Sequence[BlockedOperation | dict] = (),
    permission_decisions: Sequence[PermissionDecision | dict] = (),
    approval_decisions: Sequence[ApprovalDecision | dict] = (),
    outbound_bytes: bytes | None = None,
    payload_sha256: str | None = None,
    payload_bytes: int = 0,
    policy_version: str = DEFAULT_POLICY_VERSION,
    sensitive_values: Sequence[str] = (),
    receipt_id: UUID | None = None,
    timestamp_utc: str | None = None,
    disclaimer: str = RECEIPT_DISCLAIMER,
) -> SanitizedPrivacyReceipt:
    """Build an immutable, redacted receipt from inputs.

    Any sensitive value or secret in question/outbound content is replaced
    with ``[REDACTED:<categories>]`` and added to ``masked_categories``.
    Sensitive values or secrets in metadata fields are rejected outright.
    """
    values = tuple(sensitive_values)
    for val in values:
        if not isinstance(val, str) or not val.strip():
            raise ReceiptSecurityError("Invalid sensitivity policy.")

    _assert_safe_metadata(policy_version, field_name="policy_version", sensitive_values=values)
    _assert_safe_metadata(provider, field_name="provider", sensitive_values=values)
    _assert_safe_metadata(model, field_name="model", sensitive_values=values)

    clean_question, q_cats = _sanitize_text(
        sanitized_question, max_length=_MAX_QUESTION_LEN, sensitive_values=values
    )
    clean_outbound, o_cats = _sanitize_text(
        sanitized_outbound_content, max_length=_MAX_TEXT_LEN, sensitive_values=values
    )

    all_categories = set(masked_categories) | set(q_cats) | set(o_cats)
    for cat in all_categories:
        _assert_safe_metadata(cat, field_name="masked_category", sensitive_values=values)

    parsed_blocked = tuple(
        item if isinstance(item, BlockedOperation) else BlockedOperation.model_validate(item)
        for item in blocked_operations
    )
    for item in parsed_blocked:
        _assert_safe_metadata(item.operation, field_name="operation", sensitive_values=values)
        _assert_safe_metadata(item.reason_code, field_name="reason_code", sensitive_values=values)

    parsed_permissions = tuple(
        item if isinstance(item, PermissionDecision) else PermissionDecision.model_validate(item)
        for item in permission_decisions
    )
    for item in parsed_permissions:
        _assert_safe_metadata(item.policy_version, field_name="policy_version", sensitive_values=values)
        _assert_safe_metadata(item.scope, field_name="scope", sensitive_values=values)

    parsed_approvals = tuple(
        item if isinstance(item, ApprovalDecision) else ApprovalDecision.model_validate(item)
        for item in approval_decisions
    )
    for item in parsed_approvals:
        _assert_safe_metadata(item.approval_id, field_name="approval_id", sensitive_values=values)
        _assert_safe_metadata(item.status, field_name="status", sensitive_values=values)
        _assert_safe_metadata(item.reviewer_role, field_name="reviewer_role", sensitive_values=values)

    effective_status = dispatch_status
    if (q_cats or o_cats) and effective_status == "prepared":
        effective_status = "blocked"

    if effective_status in ("blocked", "withheld"):
        digest = None
        byte_count = 0
    elif outbound_bytes is not None:
        if not isinstance(outbound_bytes, bytes):
            raise ReceiptSecurityError("outbound_bytes must be bytes.")
        digest = sha256(outbound_bytes).hexdigest()
        byte_count = len(outbound_bytes)
    else:
        digest = payload_sha256
        byte_count = payload_bytes

    if _detect_sensitive_categories(disclaimer, sensitive_values=values):
        raise ReceiptSecurityError("Sensitive material rejected in disclaimer.")

    # Post-redaction assertion guarantees no caller-supplied known value survived.
    if clean_question and not _REDACTED_MARKER_RE.fullmatch(clean_question):
        if _detect_sensitive_categories(clean_question, sensitive_values=values):
            raise ReceiptSecurityError("Residual sensitive value blocked in receipt.")
    if clean_outbound and not _REDACTED_MARKER_RE.fullmatch(clean_outbound):
        if _detect_sensitive_categories(clean_outbound, sensitive_values=values):
            raise ReceiptSecurityError("Residual sensitive value blocked in receipt.")

    return SanitizedPrivacyReceipt(
        receipt_id=receipt_id or uuid4(),
        timestamp_utc=timestamp_utc or _utc_now_iso(),
        policy_version=policy_version,
        org_id=org_id,
        provider=provider,
        model=model,
        sanitized_question=clean_question,
        sanitized_outbound_content=clean_outbound,
        masked_categories=tuple(sorted(all_categories)),
        blocked_operations=parsed_blocked,
        permission_decisions=parsed_permissions,
        approval_decisions=parsed_approvals,
        payload_sha256=digest,
        payload_bytes=byte_count,
        dispatch_status=effective_status,
        disclaimer=disclaimer,
    )


def canonical_preview_envelope() -> bytes:
    """Canonical non-sensitive envelope bytes used for dry-run preview digests."""
    return json.dumps(
        {"dry_run": True, "egress_enabled": False, "mode": "preview"},
        ensure_ascii=True,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")


@runtime_checkable
class ReceiptStore(Protocol):
    """Storage protocol compatible with durable tenant-scoped DB persistence."""

    async def save(self, receipt: SanitizedPrivacyReceipt, *, actor_id: UUID) -> None: ...

    async def fetch(
        self, receipt_id: UUID, *, org_id: UUID, actor_id: UUID
    ) -> SanitizedPrivacyReceipt | None: ...


class InMemoryReceiptStore:
    """Bounded, thread-safe in-memory ReceiptStore for local/staging testing.

    Receipts are immutable once stored and strictly scoped by ``(org_id, actor_id)``.
    Cross-tenant or cross-actor lookups return ``None`` with no existence oracle.
    """

    def __init__(self, *, max_entries: int = 1024):
        if type(max_entries) is not int or not 1 <= max_entries <= 100_000:
            raise ValueError("max_entries must be between 1 and 100000.")
        self._max_entries = max_entries
        self._lock = threading.RLock()
        self._entries: OrderedDict[UUID, tuple[UUID, UUID, SanitizedPrivacyReceipt]] = OrderedDict()

    async def save(self, receipt: SanitizedPrivacyReceipt, *, actor_id: UUID) -> None:
        if not isinstance(receipt, SanitizedPrivacyReceipt) or not isinstance(actor_id, UUID):
            raise ReceiptSecurityError("Invalid receipt store input.")
        with self._lock:
            if receipt.receipt_id in self._entries:
                raise ReceiptSecurityError("Receipt already exists and is immutable.")
            while len(self._entries) >= self._max_entries:
                self._entries.popitem(last=False)
            self._entries[receipt.receipt_id] = (receipt.org_id, actor_id, receipt)

    async def fetch(
        self, receipt_id: UUID, *, org_id: UUID, actor_id: UUID
    ) -> SanitizedPrivacyReceipt | None:
        if not (isinstance(receipt_id, UUID) and isinstance(org_id, UUID) and isinstance(actor_id, UUID)):
            return None
        with self._lock:
            entry = self._entries.get(receipt_id)
        if entry is None:
            return None
        stored_org, stored_actor, receipt = entry
        org_ok = hmac.compare_digest(str(stored_org), str(org_id))
        actor_ok = hmac.compare_digest(str(stored_actor), str(actor_id))
        if not (org_ok and actor_ok):
            return None
        return receipt
