"""Local egress inspection. No model calls, storage or authorization decisions.

Heuristics are defense in depth, not proof of anonymity. Never silently replace
a filter value (that can change query meaning). A match blocks the entire call.
"""
from dataclasses import dataclass, field
from hashlib import sha256
import json
import re
import unicodedata
from uuid import uuid4

POLICY_VERSION = "egress-alpha-1"
_PATTERNS = {
    "email": re.compile(r"(?i)\b[\w.+%-]+@[\w.-]+\.[a-z]{2,}\b"),
    "phone_or_identifier": re.compile(r"(?<!\w)(?:\+?[0-9][ \t().-]*){9,}[0-9](?!\w)"),
    "pan_like": re.compile(r"(?i)\b[a-z]{5}[0-9]{4}[a-z]\b"),
    "secret": re.compile(r"(?i)(?:\b(?:sk[-_]|gsk_|gh[pousr]_)[a-z0-9_-]{8,}|\bbearer\s+[a-z0-9._~-]{10,}|-----BEGIN [A-Z ]*PRIVATE KEY-----|\b(?:password|api[_ -]?key|secret)\s*[:=]\s*['\"]?[^\s,'\"]{4,})"),
}


def _normalized(text):
    # NFKC exposes full-width variants; remove zero-width format controls.
    return "".join(c for c in unicodedata.normalize("NFKC", text)
                   if unicodedata.category(c) != "Cf")


@dataclass(frozen=True)
class EgressReceipt:
    receipt_id: str
    policy_version: str
    status: str
    categories: tuple[str, ...]
    payload_sha256: str | None = None
    payload_bytes: int = 0


@dataclass(frozen=True)
class PreparedEgress:
    body: bytes = field(repr=False)
    receipt: EgressReceipt


class EgressBlocked(ValueError):
    def __init__(self, receipt):
        self.receipt = receipt
        super().__init__("Outbound inference blocked by local privacy policy.")


def inspect_text(text, *, sensitive_values=()):
    """Return reason codes only; optional known values never enter the receipt."""
    normalized = _normalized(text)
    codes = {name for name, pattern in _PATTERNS.items() if pattern.search(normalized)}
    folded = normalized.casefold()
    for value in sensitive_values:
        if not isinstance(value, str) or not _normalized(value).strip():
            raise ValueError("Invalid sensitivity policy.")
        if _normalized(value).casefold() in folded:
            codes.add("known_sensitive_value")
    return tuple(sorted(codes))


def prepare_egress(payload, *, sensitive_values=()):
    """Inspect exact JSON message content, then serialize once for transport.

    The caller must pass body unchanged. This is the controlled benchmark
    envelope, not a generic JSON sanitizer. No body is created on a block.
    """
    receipt_id = str(uuid4())
    if type(payload) is not dict or set(payload) != {
        "model", "messages", "stream", "temperature", "max_tokens"
    }:
        raise ValueError("Invalid inference envelope.")
    messages = payload["messages"]
    if (type(messages) is not list or not 1 <= len(messages) <= 4
        or not all(type(m) is dict and set(m) == {"role", "content"}
                   and m["role"] in ("system", "user")
                   and isinstance(m["content"], str) for m in messages)):
        raise ValueError("Invalid inference messages.")
    values = tuple(sensitive_values)
    # Known-value policy is also checked across message boundaries.
    categories = inspect_text("\n".join(m["content"] for m in messages),
                              sensitive_values=values)
    if categories:
        raise EgressBlocked(EgressReceipt(receipt_id, POLICY_VERSION, "blocked", categories))
    body = json.dumps(payload, ensure_ascii=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    return PreparedEgress(body, EgressReceipt(receipt_id, POLICY_VERSION, "prepared", (),
                                             sha256(body).hexdigest(), len(body)))
