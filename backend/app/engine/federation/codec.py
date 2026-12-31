"""Strict bounded scalar codec and byte/memory accounting for P5-05 federation."""

from __future__ import annotations

import json
import math
import sys
from typing import Any, Sequence

INT64_MIN = -(2**63)
INT64_MAX = 2**63 - 1
HARD_MEMORY_BYTES = 32 * 1024 * 1024  # 32 MiB per attempt
_CONTAINER_OVERHEAD = 64

_INT64_TYPE_NAMES = frozenset({"int64", "bigint", "int8"})
_TEXT_TYPE_NAMES = frozenset({"text", "varchar", "character varying", "string"})


class FederationError(Exception):
    """Base redacted error for offline bounded federation execution."""

    code: str = "FEDERATION_ERROR"


class FederationInputError(FederationError):
    code = "FEDERATION_INPUT_INVALID"


class FederationTypeError(FederationError):
    code = "FEDERATION_TYPE_ERROR"


class FederationLimitExceeded(FederationError):
    code = "FEDERATION_LIMIT_EXCEEDED"


class FederationTimeout(FederationError):
    code = "FEDERATION_TIMEOUT"


class FederationCancelled(FederationError):
    code = "FEDERATION_CANCELLED"


def verify_declared_key_type(declared_type: str, key_type: str) -> None:
    """Confirm the source-reflected join key type strictly matches the plan key_type."""
    if type(declared_type) is not str:
        raise FederationTypeError("Source join key type declaration must be a string.")
    normalized = declared_type.strip().lower()
    if key_type == "int64":
        if normalized not in _INT64_TYPE_NAMES:
            raise FederationTypeError("Reflected join key type does not match int64.")
        return
    if key_type == "text":
        if normalized not in _TEXT_TYPE_NAMES:
            raise FederationTypeError("Reflected join key type does not match text.")
        return
    raise FederationTypeError("Unsupported federation join key type.")


def validate_scalar_cell(value: Any) -> None:
    """Validate a single input/output cell (no NaN/Inf, surrogates, nested or binary values)."""
    if value is None:
        return
    vtype = type(value)
    if vtype is bool:
        return
    if vtype is int:
        if not (INT64_MIN <= value <= INT64_MAX):
            raise FederationTypeError("Integer cell outside signed int64 bounds.")
        return
    if vtype is float:
        if not math.isfinite(value):
            raise FederationTypeError("Non-finite float cell rejected.")
        return
    if vtype is str:
        try:
            value.encode("utf-8", errors="strict")
        except UnicodeEncodeError:
            raise FederationTypeError("String cell contains invalid UTF-8 surrogate.") from None
        return
    raise FederationTypeError("Unsupported cell value type in federation stream.")


def extract_join_key(value: Any, key_type: str) -> int | bytes | None:
    """Validate and normalize a join key without coercion, trimming, or locale folding.

    Returns None for SQL NULL (which never matches any key, including another NULL).
    """
    if value is None:
        return None
    if key_type == "int64":
        if type(value) is not int:
            raise FederationTypeError("Join key value is not a strict signed int64.")
        if not (INT64_MIN <= value <= INT64_MAX):
            raise FederationTypeError("Join key integer exceeds signed int64 range.")
        return value
    if key_type == "text":
        if type(value) is not str:
            raise FederationTypeError("Join key value is not a strict UTF-8 string.")
        try:
            return value.encode("utf-8", errors="strict")
        except UnicodeEncodeError:
            raise FederationTypeError("Join key string contains invalid UTF-8.") from None
    raise FederationTypeError("Unsupported federation join key type.")


def encoded_json_bytes(value: Any) -> int:
    """Exact UTF-8 byte length of compact ASCII JSON encoding."""
    return len(
        json.dumps(value, separators=(",", ":"), ensure_ascii=True, allow_nan=False).encode("utf-8")
    )


def encoded_header_bytes(columns: Sequence[str], column_types: Sequence[str]) -> int:
    return encoded_json_bytes(
        {
            "columns": list(columns),
            "column_types": list(column_types),
            "rows": [],
            "row_count": 0,
            "truncated": False,
        }
    )


def estimate_row_memory_bytes(row: Sequence[Any]) -> int:
    """Conservative decoded memory estimate for a row tuple and its scalar values."""
    total = sys.getsizeof(tuple(row)) + _CONTAINER_OVERHEAD
    for value in row:
        total += sys.getsizeof(value)
    return total


def estimate_key_memory_bytes(key: int | bytes) -> int:
    """Conservative decoded memory estimate for a hash table key entry."""
    return sys.getsizeof(key) + _CONTAINER_OVERHEAD
