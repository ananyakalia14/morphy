"""Unified read-only database adapter protocol and core implementations."""

from .base import (
    AdapterAuthError,
    AdapterCancelled,
    AdapterCapabilities,
    AdapterConfigError,
    AdapterError,
    AdapterLimitExceeded,
    AdapterNotConfigured,
    AdapterPlanError,
    AdapterTimeout,
    AdapterUnavailable,
    CancellationToken,
    CompiledPlan,
    ConnectionTestResult,
    CredentialLease,
    DatabaseAdapter,
    ExecutionLimits,
    ForeignKeyEdge,
    QueryResult,
    SimpleCancellationToken,
    make_plan_hash,
    utf8_row_bytes,
)
from .mysql import MySqlFamilyAdapter
from .postgres import PostgresAdapter
from .registry import get_adapter, list_capabilities
from .sqlite_csv import SqliteCsvAdapter

__all__ = [
    "AdapterAuthError",
    "AdapterCancelled",
    "AdapterCapabilities",
    "AdapterConfigError",
    "AdapterError",
    "AdapterLimitExceeded",
    "AdapterNotConfigured",
    "AdapterPlanError",
    "AdapterTimeout",
    "AdapterUnavailable",
    "CancellationToken",
    "CompiledPlan",
    "ConnectionTestResult",
    "CredentialLease",
    "DatabaseAdapter",
    "ExecutionLimits",
    "ForeignKeyEdge",
    "MySqlFamilyAdapter",
    "PostgresAdapter",
    "QueryResult",
    "SimpleCancellationToken",
    "SqliteCsvAdapter",
    "get_adapter",
    "list_capabilities",
    "make_plan_hash",
    "utf8_row_bytes",
]
