"""Capability registry and factory for MORPHY database adapters."""

from __future__ import annotations

from dataclasses import replace
import os

from .base import AdapterCapabilities, AdapterConfigError, DatabaseAdapter
from .contracts import ConnectorReadinessEntry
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
        unavailable_reason="externally_blocked_unverified_sandbox",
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
        unavailable_reason="externally_blocked_unverified_sandbox",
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


def _staging_flag_active(dialect: str, staging_dialects: frozenset[str]) -> bool:
    if dialect not in staging_dialects or os.getenv("VERCEL"):
        return False
    if dialect == "clickhouse":
        return os.getenv("MORPHY_CLICKHOUSE_STAGING") == "1"
    if dialect == "mongodb":
        return os.getenv("MORPHY_MONGODB_STAGING") == "1"
    return False


def get_adapter(
    dialect: str,
    *,
    allowed_hosts: frozenset[str] = frozenset(),
    duckdb_root: str | None = None,
    staging_dialects: frozenset[str] = frozenset(),
) -> DatabaseAdapter:
    if dialect == "sqlite":
        return SqliteCsvAdapter()
    if dialect == "duckdb":
        return DuckDbAdapter(root_dir=duckdb_root)
    if dialect == "postgres":
        return PostgresAdapter(allowed_hosts)
    if dialect in {"mysql", "mariadb"}:
        return MySqlFamilyAdapter(dialect, allowed_hosts)
    if dialect == "clickhouse" and _staging_flag_active("clickhouse", staging_dialects):
        from .clickhouse import ClickHouseAdapter

        return ClickHouseAdapter(allowed_hosts)
    if dialect == "mongodb" and _staging_flag_active("mongodb", staging_dialects):
        from .mongodb import MongoDbAdapter

        return MongoDbAdapter(allowed_hosts)
    raise AdapterConfigError(f"Unsupported or unavailable database dialect: {dialect}")


def list_capabilities(
    *,
    allowed_hosts: frozenset[str] = frozenset(),
    duckdb_root: str | None = None,
    staging_dialects: frozenset[str] = frozenset(),
) -> list[AdapterCapabilities]:
    implemented = [
        PostgresAdapter(allowed_hosts).get_capabilities(),
        MySqlFamilyAdapter("mysql", allowed_hosts).get_capabilities(),
        MySqlFamilyAdapter("mariadb", allowed_hosts).get_capabilities(),
        SqliteCsvAdapter().get_capabilities(),
        DuckDbAdapter(root_dir=duckdb_root).get_capabilities(),
    ]
    planned: list[AdapterCapabilities] = []
    for dialect, fallback in _PLANNED_CAPABILITIES.items():
        if dialect == "clickhouse" and _staging_flag_active("clickhouse", staging_dialects):
            from .clickhouse import ClickHouseAdapter

            planned.append(ClickHouseAdapter(allowed_hosts).get_capabilities())
        elif dialect == "mongodb" and _staging_flag_active("mongodb", staging_dialects):
            from .mongodb import MongoDbAdapter

            planned.append(
                replace(MongoDbAdapter(allowed_hosts).get_capabilities(), unavailable_reason=None)
            )
        else:
            planned.append(fallback)
    return [*implemented, *planned]


def connector_readiness_catalog(
    *,
    allowed_hosts: frozenset[str] = frozenset(),
    duckdb_root: str | None = None,
) -> tuple[ConnectorReadinessEntry, ...]:
    """Return an honest readiness catalog covering all 11 MORPHY connectors."""
    pg_cap = PostgresAdapter(allowed_hosts).get_capabilities()
    my_cap = MySqlFamilyAdapter("mysql", allowed_hosts).get_capabilities()
    ma_cap = MySqlFamilyAdapter("mariadb", allowed_hosts).get_capabilities()
    sq_cap = SqliteCsvAdapter().get_capabilities()
    du_cap = DuckDbAdapter(root_dir=duckdb_root).get_capabilities()
    try:
        import pyarrow.parquet  # noqa: F401

        parquet_missing = False
    except ImportError:
        parquet_missing = True

    return (
        ConnectorReadinessEntry(
            dialect="postgres",
            status="fully_tested",
            registry_available=pg_cap.unavailable_reason is None,
            unavailable_reason=pg_cap.unavailable_reason,
            supports_readonly=True,
            supports_schema_reflection=True,
            supports_cancellation=True,
            supports_server_side_timeout=True,
            blockers=(),
        ),
        ConnectorReadinessEntry(
            dialect="mysql",
            status="fully_tested",
            registry_available=my_cap.unavailable_reason is None,
            unavailable_reason=my_cap.unavailable_reason,
            supports_readonly=True,
            supports_schema_reflection=True,
            supports_cancellation=True,
            supports_server_side_timeout=True,
            blockers=(),
        ),
        ConnectorReadinessEntry(
            dialect="mariadb",
            status="fully_tested",
            registry_available=ma_cap.unavailable_reason is None,
            unavailable_reason=ma_cap.unavailable_reason,
            supports_readonly=True,
            supports_schema_reflection=True,
            supports_cancellation=True,
            supports_server_side_timeout=True,
            blockers=(),
        ),
        ConnectorReadinessEntry(
            dialect="sqlite",
            status="fully_tested",
            registry_available=sq_cap.unavailable_reason is None,
            unavailable_reason=sq_cap.unavailable_reason,
            supports_readonly=True,
            supports_schema_reflection=True,
            supports_cancellation=True,
            supports_server_side_timeout=True,
            blockers=(),
        ),
        ConnectorReadinessEntry(
            dialect="csv",
            status="fully_tested",
            registry_available=sq_cap.unavailable_reason is None,
            unavailable_reason=sq_cap.unavailable_reason,
            supports_readonly=True,
            supports_schema_reflection=True,
            supports_cancellation=True,
            supports_server_side_timeout=True,
            blockers=(),
        ),
        ConnectorReadinessEntry(
            dialect="parquet",
            status="partially_implemented",
            registry_available=False,
            unavailable_reason=(
                "pyarrow_not_installed" if parquet_missing else "converted_via_sqlite_csv_v1"
            ),
            supports_readonly=True,
            supports_schema_reflection=True,
            supports_cancellation=True,
            supports_server_side_timeout=True,
            blockers=("converts_to_sqlite_csv_v1", "optional_pyarrow_dependency"),
        ),
        ConnectorReadinessEntry(
            dialect="duckdb",
            status="partially_implemented",
            registry_available=du_cap.unavailable_reason is None,
            unavailable_reason=du_cap.unavailable_reason,
            supports_readonly=True,
            supports_schema_reflection=True,
            supports_cancellation=True,
            supports_server_side_timeout=True,
            blockers=("local_snapshot_only", "optional_duckdb_dependency"),
        ),
        ConnectorReadinessEntry(
            dialect="clickhouse",
            status="partially_implemented",
            registry_available=False,
            unavailable_reason="requires_sql_api_policy_integration",
            supports_readonly=True,
            supports_schema_reflection=True,
            supports_cancellation=True,
            supports_server_side_timeout=True,
            blockers=(
                "staging_flag_off_by_default",
                "requires_production_api_mount_and_live_verification",
            ),
        ),
        ConnectorReadinessEntry(
            dialect="mongodb",
            status="partially_implemented",
            registry_available=False,
            unavailable_reason="requires_typed_api_and_worker_integration",
            supports_readonly=True,
            supports_schema_reflection=False,
            supports_cancellation=False,
            supports_server_side_timeout=True,
            blockers=(
                "staging_flag_off_by_default",
                "loopback_only_v1",
                "requires_query_jobs_migration_for_mongo_read_v1",
            ),
        ),
        ConnectorReadinessEntry(
            dialect="snowflake",
            status="externally_blocked",
            registry_available=False,
            unavailable_reason="externally_blocked_unverified_sandbox",
            supports_readonly=True,
            supports_schema_reflection=True,
            supports_cancellation=True,
            supports_server_side_timeout=True,
            blockers=(
                "no_live_snowflake_sandbox",
                "optional_snowflake_connector_dependency",
            ),
        ),
        ConnectorReadinessEntry(
            dialect="bigquery",
            status="externally_blocked",
            registry_available=False,
            unavailable_reason="externally_blocked_unverified_sandbox",
            supports_readonly=True,
            supports_schema_reflection=True,
            supports_cancellation=True,
            supports_server_side_timeout=True,
            blockers=(
                "no_live_bigquery_sandbox",
                "optional_google_cloud_bigquery_dependency",
            ),
        ),
    )
