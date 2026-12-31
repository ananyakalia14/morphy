"""Offline P5-04 logical grammar. A parsed plan is NOT authorized to execute."""
from __future__ import annotations

from dataclasses import asdict, dataclass
import hashlib
import json
import re
from uuid import UUID


class InvalidFederationPlan(ValueError):
    """Redacted structural validation error."""


def _reject() -> None:
    raise InvalidFederationPlan("Invalid federation plan.")


def _shape(value, keys):
    if type(value) is not dict or value.keys() != set(keys.split()):
        _reject()


def _identifier(value):
    if type(value) is not str or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,62}", value):
        _reject()
    return value


def _uuid(value):
    if type(value) is not str or len(value) != 36:
        _reject()
    try:
        parsed = UUID(value)
    except ValueError:
        _reject()
    if str(parsed) != value or parsed.int == 0:
        _reject()
    return value


def _integer(value, maximum):
    if type(value) is not int or not 1 <= value <= maximum:
        _reject()
    return value


@dataclass(frozen=True, slots=True)
class SourceRef:
    database_id: str
    table: str


@dataclass(frozen=True, slots=True)
class JoinKey:
    left_column: str
    right_column: str
    key_type: str


@dataclass(frozen=True, slots=True)
class OutputColumn:
    side: str
    column: str
    alias: str


@dataclass(frozen=True, slots=True)
class FederationLimits:
    input_rows_per_source: int
    input_bytes_total: int
    output_rows: int
    output_bytes: int
    timeout_seconds: int


@dataclass(frozen=True, slots=True)
class FederationPlan:
    version: int
    left: SourceRef
    right: SourceRef
    join: JoinKey
    output: tuple[OutputColumn, ...]
    limits: FederationLimits

    def to_wire(self) -> dict:
        result = asdict(self)
        result["output"] = list(result["output"])
        return result

    def structural_digest(self) -> str:
        # Revalidate to catch direct construction of an invalid dataclass.
        raw = self.to_wire()
        parse_plan(raw)
        encoded = json.dumps(
            ["morphy-federation-logical-v1", raw], sort_keys=True,
            separators=(",", ":"), ensure_ascii=True, allow_nan=False,
        ).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()


def _source(value) -> SourceRef:
    _shape(value, "database_id table")
    return SourceRef(_uuid(value["database_id"]), _identifier(value["table"]))


def parse_plan(value: object) -> FederationPlan:
    """Validate shape only, no network, policy, credential or execution access.

    The future API must independently bound and strictly decode JSON, then
    perform all authorization gates documented in the federation contract.
    """
    _shape(value, "version left right join output limits")
    _integer(value["version"], 1)
    left, right = _source(value["left"]), _source(value["right"])
    if left.database_id == right.database_id:
        _reject()

    join = value["join"]
    _shape(join, "left_column right_column key_type")
    if type(join["key_type"]) is not str or join["key_type"] not in ("int64", "text"):
        _reject()
    key = JoinKey(_identifier(join["left_column"]), _identifier(join["right_column"]),
                  join["key_type"])

    raw_output = value["output"]
    if type(raw_output) is not list or not 1 <= len(raw_output) <= 16:
        _reject()
    outputs = []
    aliases = set()
    for item in raw_output:
        _shape(item, "side column alias")
        if type(item["side"]) is not str or item["side"] not in ("left", "right"):
            _reject()
        out = OutputColumn(item["side"], _identifier(item["column"]), _identifier(item["alias"]))
        if out.alias.lower() in aliases:
            _reject()
        aliases.add(out.alias.lower())
        outputs.append(out)

    limits = value["limits"]
    _shape(limits, "input_rows_per_source input_bytes_total output_rows output_bytes timeout_seconds")
    budgets = FederationLimits(
        _integer(limits["input_rows_per_source"], 999),
        _integer(limits["input_bytes_total"], 2_000_000),
        _integer(limits["output_rows"], 1000),
        _integer(limits["output_bytes"], 2_000_000),
        _integer(limits["timeout_seconds"], 30),
    )
    return FederationPlan(1, left, right, key, tuple(outputs), budgets)
