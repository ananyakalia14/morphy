"""Capability registry and factory for MORPHY database adapters."""

from __future__ import annotations

from .base import AdapterCapabilities, AdapterConfigError, DatabaseAdapter
from .duckdb import DuckDbAdapter
from .mysql import MySqlFamilyAdapter
from .postgres import PostgresAdapter
from .sqlite_csv import SqliteCsvAdapter

_PLANNED_CAPABILITIES: dict[str, AdapterCapabilities] = {
    "snowflake": AdapterCapabilities(
        dialect="snowflake",
        sql_dialect="snowflake",
        supports_remote_uri=True,
        supports_file_import=False,
        supports_foreign_keys=False,
        supports_explain_plan=True,
        supports_cancellation=False,
        supports_pooling=False,
        supports_tls_verify_full=True,
        supports_binary_equality=False,
        unavailable_reason="not_implemented",
    ),
    "bigquery": AdapterCapabilities(
        dialect="bigquery",
        sql_dialect="bigquery",
        supports_remote_uri=False,
        supports_file_import=False,
        supports_foreign_keys=False,
        supports_explain_plan=True,
        supports_cancellation=False,
        supports_pooling=False,
        supports_tls_verify_full=True,
        supports_binary_equality=False,
        unavailable_reason="not_implemented",
    ),
    "clickhouse": AdapterCapabilities(
        dialect="clickhouse",
        sql_dialect="clickhouse",
        supports_remote_uri=True,
        supports_file_import=False,
        supports_foreign_keys=False,
        supports_explain_plan=True,
        supports_cancellation=False,
        supports_pooling=False,
        supports_tls_verify_full=True,
        supports_binary_equality=False,
        unavailable_reason="requires_sql_api_policy_integration",
    ),
    "mongodb": AdapterCapabilities(
        dialect="mongodb",
        sql_dialect="mongodb",
        supports_remote_uri=True,
        supports_file_import=False,
        supports_foreign_keys=False,
        supports_explain_plan=False,
        supports_cancellation=False,
        supports_pooling=False,
        supports_tls_verify_full=True,
        supports_binary_equality=False,
        unavailable_reason="requires_typed_api_and_worker_integration",
    ),
}


def get_adapter(
    dialect: str, *, allowed_hosts: frozenset[str] = frozenset(), duckdb_root: str | None = None
) -> DatabaseAdapter:
    if dialect == "sqlite":
        return SqliteCsvAdapter()
    if dialect == "duckdb":
        return DuckDbAdapter(root_dir=duckdb_root)
    if dialect == "postgres":
        return PostgresAdapter(allowed_hosts)
    if dialect in {"mysql", "mariadb"}:
        return MySqlFamilyAdapter(dialect, allowed_hosts)
    raise AdapterConfigError(f"Unsupported or unavailable database dialect: {dialect}")


def list_capabilities(
    *, allowed_hosts: frozenset[str] = frozenset(), duckdb_root: str | None = None
) -> list[AdapterCapabilities]:
    implemented = [
        PostgresAdapter(allowed_hosts).get_capabilities(),
        MySqlFamilyAdapter("mysql", allowed_hosts).get_capabilities(),
        MySqlFamilyAdapter("mariadb", allowed_hosts).get_capabilities(),
        SqliteCsvAdapter().get_capabilities(),
        DuckDbAdapter(root_dir=duckdb_root).get_capabilities(),
    ]
    return [*implemented, *_PLANNED_CAPABILITIES.values()]
