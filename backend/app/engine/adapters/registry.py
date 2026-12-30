"""Capability registry and factory for MORPHY database adapters."""

from __future__ import annotations

from .base import AdapterCapabilities, AdapterConfigError, DatabaseAdapter
from .mysql import MySqlFamilyAdapter
from .postgres import PostgresAdapter
from .sqlite_csv import SqliteCsvAdapter

_PLANNED_CAPABILITIES: dict[str, AdapterCapabilities] = {
    "duckdb": AdapterCapabilities(
        dialect="duckdb",
        sql_dialect="duckdb",
        supports_remote_uri=False,
        supports_file_import=False,
        supports_foreign_keys=True,
        supports_explain_plan=True,
        supports_cancellation=False,
        supports_pooling=False,
        supports_tls_verify_full=False,
        supports_binary_equality=False,
        unavailable_reason="pending_pr22_backend_port",
    ),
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
        unavailable_reason="not_implemented",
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
    dialect: str, *, allowed_hosts: frozenset[str] = frozenset()
) -> DatabaseAdapter:
    if dialect == "sqlite":
        return SqliteCsvAdapter()
    if dialect == "postgres":
        return PostgresAdapter(allowed_hosts)
    if dialect in {"mysql", "mariadb"}:
        return MySqlFamilyAdapter(dialect, allowed_hosts)
    raise AdapterConfigError(f"Unsupported or unavailable database dialect: {dialect}")


def list_capabilities(
    *, allowed_hosts: frozenset[str] = frozenset()
) -> list[AdapterCapabilities]:
    implemented = [
        PostgresAdapter(allowed_hosts).get_capabilities(),
        MySqlFamilyAdapter("mysql", allowed_hosts).get_capabilities(),
        MySqlFamilyAdapter("mariadb", allowed_hosts).get_capabilities(),
        SqliteCsvAdapter().get_capabilities(),
    ]
    return [*implemented, *_PLANNED_CAPABILITIES.values()]
