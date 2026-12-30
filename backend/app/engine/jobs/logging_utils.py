"""Structured JSON logging with defense-in-depth secret/DSN/token redaction."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import logging
import re

_URI_SECRET_RE = re.compile(
    r"\b(?:postgres(?:ql)?|mysql|mariadb|clickhouses?|rediss?|mongodb(?:\+srv)?):\/\/[^\s'\"<>]+",
    re.IGNORECASE,
)
_BEARER_RE = re.compile(r"\b(Bearer\s+)[A-Za-z0-9._\-+/=]+", re.IGNORECASE)
_KV_SECRET_RE = re.compile(
    r"((?:password|passwd|secret|api[_-]?key|token|encryption[_-]?key|result[_-]?key)\s*[=:]\s*)[^\s,;'\"]+",
    re.IGNORECASE,
)
_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}\b")


def redact_text(message: str) -> str:
    """Redact connection URIs, bearer tokens, JWTs, and key-value secrets."""
    out = _URI_SECRET_RE.sub("[REDACTED_URI]", message)
    out = _BEARER_RE.sub(r"\1[REDACTED]", out)
    out = _JWT_RE.sub("[REDACTED_JWT]", out)
    out = _KV_SECRET_RE.sub(r"\1[REDACTED]", out)
    return out


class JsonRedactingFormatter(logging.Formatter):
    """Single-line JSON log formatter safe for container stdout aggregation."""

    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "ts": datetime.fromtimestamp(record.created, tz=timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": redact_text(record.getMessage()),
        }
        if record.exc_info and record.exc_info[0] is not None:
            # Never emit full tracebacks containing local secrets or SQL strings.
            payload["exception_type"] = record.exc_info[0].__name__
        return json.dumps(payload, separators=(",", ":"), ensure_ascii=True)


def configure_worker_logging(level: str = "INFO") -> None:
    root = logging.getLogger()
    handler = logging.StreamHandler()
    handler.setFormatter(JsonRedactingFormatter())
    root.handlers.clear()
    root.addHandler(handler)
    root.setLevel(getattr(logging, level.upper(), logging.INFO))
