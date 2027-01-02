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

POLICY_VERSION = "egress-alpha-3"
_PATTERNS = {
    "email": re.compile(r"(?i)\b[\w.+%-]+@[\w.-]+\.[a-z]{2,}\b"),
    "phone_or_identifier": re.compile(r"(?<!\w)(?:\+?[0-9][ \t().-]*){9,}[0-9](?!\w)"),
    "ssn_like": re.compile(r"(?<!\w)[0-9]{3}[- ]?[0-9]{2}[- ]?[0-9]{4}(?!\w)"),
    "ifsc_like": re.compile(r"(?i)\b[a-z]{4}0[a-z0-9]{6}\b"),
    "upi_handle": re.compile(r"(?i)(?<!\w)[\w.+%-]+@[a-z][a-z0-9]{1,30}\b"),
    "gstin_like": re.compile(r"(?i)\b[0-9]{2}[a-z]{5}[0-9]{4}[a-z][1-9a-z]z[0-9a-z]\b"),
    "pan_like": re.compile(r"(?i)\b[a-z]{5}[0-9]{4}[a-z]\b"),
    "secret": re.compile(r"(?i)(?:\b(?:sk[-_]|gsk_|gh[pousr]_|xox[baprs]-)[a-z0-9_-]{8,}|\bAKIA[A-Z0-9]{16}\b|\bbearer\s+[a-z0-9._~-]{10,}|-----BEGIN [A-Z ]*PRIVATE KEY-----|\b(?:password|api[_ -]?key|secret)\s*[:=]\s*['\"]?[^\s,'\"]{4,})"),
}


# Selected Cyrillic/Greek and small-cap A lookalikes, for detection, never rewriting
# transmitted content. This is not a general Unicode confusable detector.
_CONFUSABLES=str.maketrans("АВЕКМНОРСТХУаеорсхуΑΒΕΖΗΙΚΜΝΟΡΤΥΧ",
                          "ABEKMHOPCTXYaeopcxyABEZHIKMNOPTYX")
_CONFUSABLES[ord("ᴀ")]=ord("A")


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
    confusable=normalized.translate(_CONFUSABLES)
    codes = {name for name, pattern in _PATTERNS.items()
             if pattern.search(normalized) or pattern.search(confusable)}
    haystacks = (normalized.casefold(), confusable.casefold())
    for value in sensitive_values:
        if not isinstance(value, str):
            raise ValueError("Invalid sensitivity policy.")
        known = _normalized(value)
        if not known.strip():
            raise ValueError("Invalid sensitivity policy.")
        needles = (known.casefold(), known.translate(_CONFUSABLES).casefold())
        if any(needle in haystack for needle in needles for haystack in haystacks):
            codes.add("known_sensitive_value")
    return tuple(sorted(codes))


def prepare_egress(payload, *, sensitive_values=()):
    """Inspect exact JSON message content, then serialize once for transport.

    The caller must pass body unchanged. This is the controlled benchmark
    envelope, not a generic JSON sanitizer. No body is created on a block.
    """
    receipt_id = str(uuid4())
    base_fields = {"model", "messages", "stream", "temperature", "max_tokens"}
    if type(payload) is not dict:
        raise ValueError("Invalid inference envelope.")
    # Fixed, reviewed Workers AI JSON mode only: never accept arbitrary schemas
    # or untethered response fields that might escape the egress inspection.
    if set(payload) == base_fields | {"response_format"}:
        if (payload.get("model") not in ("@cf/google/gemma-4-26b-a4b-it", "@cf/zai-org/glm-4.7-flash")
            or payload.get("response_format") != {"type": "json_object"}):
            raise ValueError("Invalid inference envelope.")
    elif set(payload) != base_fields:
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
