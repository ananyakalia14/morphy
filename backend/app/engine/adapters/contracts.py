"""Typed integration contracts for ClickHouse and MongoDB production gating.

These contracts formalize the exact request, policy-binding, and execution
boundaries required before flipping either dialect from unavailable to active
in backend/app/engine/adapters/registry.py. They grant no authorization and
execute no queries on their own.
"""

from __future__ import annotations

from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, field_validator

from .base import HARD_MAX_BYTES, HARD_MAX_ROWS, HARD_MAX_TIMEOUT_S

MAX_CLICKHOUSE_SQL_CHARS = 8000
MAX_MONGO_FILTER_DEPTH = 4
ALLOWED_MONGO_OPERATIONS = frozenset({"list", "count", "group_count"})


class ClickHousePolicyBinding(BaseModel):
    """Server-minted policy binding required before ClickHouse API integration."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    org_id: UUID
    database_id: UUID
    database_name: str = Field(pattern=r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
    policy_version: str = Field(min_length=1, max_length=128)
    schema_version: str = Field(min_length=1, max_length=128)
    credential_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    readonly_role_verified: StrictBool
    allow_system_schemas: Literal[False] = False
    allow_settings_override: Literal[False] = False
    allow_external_table_functions: Literal[False] = False


class ClickHouseIntegrationContract(BaseModel):
    """Typed ClickHouse execution request bound to a compiled read-only plan."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    binding: ClickHousePolicyBinding
    plan_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    compiled_sql: str = Field(min_length=1, max_length=MAX_CLICKHOUSE_SQL_CHARS)
    max_rows: StrictInt = Field(ge=1, le=HARD_MAX_ROWS)
    max_bytes: StrictInt = Field(ge=1, le=HARD_MAX_BYTES)
    statement_timeout_s: float = Field(gt=0, le=HARD_MAX_TIMEOUT_S)
    requires_tls_verify_full_remote: Literal[True] = True

    @field_validator("compiled_sql")
    @classmethod
    def _reject_blank_or_semicolon_chain(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("compiled_sql cannot be blank")
        if ";" in stripped.rstrip(";"):
            raise ValueError("multi-statement ClickHouse SQL is forbidden")
        return stripped


class MongoTypedJobPayload(BaseModel):
    """Typed MongoDB job payload — raw SQL and arbitrary pipelines are forbidden."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    job_kind: Literal["mongo_read_v1"] = "mongo_read_v1"
    org_id: UUID
    database_id: UUID
    database_name: str = Field(pattern=r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
    collection: str = Field(pattern=r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
    operation: Literal["list", "count", "group_count"]
    projection_fields: tuple[str, ...] = Field(default=(), max_length=64)
    group_by_field: str | None = Field(default=None, pattern=r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
    filters: dict[str, Any] = Field(default_factory=dict)
    max_rows: StrictInt = Field(ge=1, le=HARD_MAX_ROWS)
    max_bytes: StrictInt = Field(ge=1, le=HARD_MAX_BYTES)
    statement_timeout_s: float = Field(gt=0, le=HARD_MAX_TIMEOUT_S)

    @field_validator("filters")
    @classmethod
    def _reject_dollar_operators_in_filter_keys(cls, value: dict[str, Any]) -> dict[str, Any]:
        def _check(obj: Any, depth: int) -> None:
            if depth > MAX_MONGO_FILTER_DEPTH:
                raise ValueError("MongoDB filter nesting exceeds policy limit")
            if isinstance(obj, dict):
                for key, item in obj.items():
                    if not isinstance(key, str) or key.startswith("$") or "." in key or "\x00" in key:
                        raise ValueError("Raw MongoDB operators and dotted/null keys are forbidden")
                    _check(item, depth + 1)
            elif isinstance(obj, list):
                for item in obj:
                    _check(item, depth + 1)

        _check(value, 0)
        return value


class MongoIntegrationContract(BaseModel):
    """Worker/API envelope required before enabling MongoDB in registry.py."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    payload: MongoTypedJobPayload
    plan_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    policy_version: str = Field(min_length=1, max_length=128)
    schema_snapshot_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    allow_raw_sql: Literal[False] = False
    allow_disk_use: Literal[False] = False
    require_readonly_role: Literal[True] = True
    require_runtime_bson_type_guards: Literal[True] = True
    loopback_only_v1: Literal[True] = True


class ConnectorReadinessEntry(BaseModel):
    """Structured readiness entry for MORPHY's connector compatibility matrix."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    dialect: str
    status: Literal["fully_tested", "partially_implemented", "externally_blocked"]
    registry_available: StrictBool
    unavailable_reason: str | None = None
    supports_readonly: StrictBool
    supports_schema_reflection: StrictBool
    supports_cancellation: StrictBool
    supports_server_side_timeout: StrictBool
    blockers: tuple[str, ...] = ()
