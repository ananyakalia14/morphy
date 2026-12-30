"""Strict response and repair contract for untrusted local SQL drafts."""

import json
import re


MAX_SQL_CHARS = 12000
MAX_RESPONSE_CHARS = 32000


class DraftClarification(ValueError):
    """The model cannot answer without clarification; never execute or retry."""


def _unique_object(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError("Duplicate draft field")
        obj[key] = value
    return obj


def _reject_constant(value):
    raise ValueError("Invalid JSON constant")


def parse_draft(answer):
    if not isinstance(answer, str) or not answer or len(answer) > MAX_RESPONSE_CHARS:
        raise ValueError("Invalid draft response")
    obj = json.loads(answer, object_pairs_hook=_unique_object, parse_constant=_reject_constant)
    if not isinstance(obj, dict):
        raise ValueError("Expected a draft object")
    if obj in ({"kind": "clarification"}, {"kind": "unsupported"}):
        raise DraftClarification("Narrow the question or select an authorized metric.")
    if set(obj) not in ({"sql"}, {"kind", "sql"}) or obj.get("kind", "sql") != "sql":
        raise ValueError("Unexpected draft fields")
    sql = obj["sql"]
    if not isinstance(sql, str) or not sql.strip() or len(sql) > MAX_SQL_CHARS:
        raise ValueError("Invalid query length")
    return sql


def safe_type(value):
    """Map metadata to known model-visible types; never forward raw type text."""
    if not isinstance(value, str):
        return "TEXT"
    key = value.strip().lower()
    key = re.sub(r"\s*\(\s*\d+\s*(?:,\s*\d+\s*)?\)$", "", key)
    groups = {
        "INT": {"int", "integer", "smallint", "bigint", "int2", "int4", "int8", "tinyint", "mediumint", "serial", "bigserial"},
        "DECIMAL": {"numeric", "decimal", "real", "float", "double", "double precision", "float4", "float8", "money"},
        "BOOLEAN": {"bool", "boolean"},
        "DATE": {"date"},
        "TIMESTAMP": {"timestamp", "timestamp without time zone", "timestamp with time zone", "datetime", "timestamptz"},
        "TIME": {"time", "time without time zone", "time with time zone"},
    }
    return next((typ for typ, aliases in groups.items() if key in aliases), "TEXT")


def diagnostic_code(error):
    # Never echo raw database, parser or model error text into a repair turn.
    match = re.fullmatch(r"PostgreSQL validation: ([0-9A-Z]{5})", str(error))
    if match:
        return "POSTGRES_" + match.group(1)
    from .csv_queries import NumericMetricRequiresConversion
    if isinstance(error, NumericMetricRequiresConversion):
        return "NumericMetricRequiresConversion"
    from sqlglot.errors import SqlglotError
    if isinstance(error, SqlglotError):
        return "SQL_VALIDATION"
    return "INVALID_DRAFT"
