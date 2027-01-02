"""ClickHouse read-only policy compiler and server-minted binding verification.

Enforces MORPHY's fail-closed invariants before ClickHouse staging execution:
- Single read-only SELECT / SetOperation AST only.
- Blocks system / information_schema tables, external table functions, SETTINGS
  overrides, FORMAT clauses, INTO OUTFILE, hints, parameters, recursive CTEs,
  DDL/DML/Command nodes, and any function outside security.FUNCTIONS.
- Rewrites every physical table reference into a governed subquery projecting
  only policy-permitted columns with mandatory equality row_rules ANDed in.
- Binds compiled SQL, policy digest, schema digest, credential hash, and
  readonly-role verification into ClickHouseIntegrationContract / CompiledPlan.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any, Mapping
from uuid import UUID

import sqlglot
from sqlglot import expressions as exp
from sqlglot.errors import SqlglotError
from sqlglot.optimizer.qualify import qualify

from ..security import FUNCTIONS, physical_tables
from .base import (
    HARD_MAX_BYTES,
    HARD_MAX_ROWS,
    HARD_MAX_TIMEOUT_S,
    AdapterPlanError,
    CompiledPlan,
    CredentialLease,
    create_compiled_plan,
    verify_plan_binding,
)
from .clickhouse import (
    _DB_NAME_RE,
    _FORBIDDEN_FUNCTIONS,
    _FORBIDDEN_SCHEMAS,
    _validate_readonly_ast,
)
from .contracts import (
    MAX_CLICKHOUSE_SQL_CHARS,
    ClickHouseIntegrationContract,
    ClickHousePolicyBinding,
)

ALLOWED_POLICY_MODES = frozenset({"QUERY_ONLY", "SCHEMA_EDIT"})


class ClickHousePolicyError(AdapterPlanError):
    """Redacted policy or AST rejection for ClickHouse staging queries."""

    code = "CLICKHOUSE_POLICY_DENIED"
    http_status = 422


def _canonical_bytes(value: Any) -> bytes:
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        allow_nan=False,
    ).encode("utf-8")


def _sha256_canonical(value: Any) -> str:
    return hashlib.sha256(_canonical_bytes(value)).hexdigest()


def hash_credential(uri_or_payload: str) -> str:
    """Return an opaque SHA-256 hex digest of a credential without exposing it."""
    if not isinstance(uri_or_payload, str) or not uri_or_payload:
        raise ClickHousePolicyError("Credential payload is missing or invalid.")
    return hashlib.sha256(uri_or_payload.encode("utf-8")).hexdigest()


def policy_digest(policy: Mapping[str, Any]) -> str:
    """Canonical SHA-256 digest matching job_auth.policy_digest normalization."""
    mode = policy.get("mode")
    table_columns = policy.get("table_columns") or {}
    row_rules = policy.get("row_rules") or []
    normalized = {
        "mode": mode,
        "table_columns": {
            str(table): sorted(set(str(c) for c in cols))
            for table, cols in table_columns.items()
        },
        "row_rules": sorted(row_rules, key=_canonical_bytes),
    }
    return _sha256_canonical(normalized)


def schema_digest(schema: Mapping[str, Mapping[str, str]]) -> str:
    """Canonical SHA-256 digest of reflected ClickHouse schema metadata."""
    normalized = {
        str(table): {str(col): str(dtype) for col, dtype in sorted(cols.items())}
        for table, cols in sorted(schema.items())
    }
    return _sha256_canonical(normalized)


def _validate_database_name(database_name: str) -> str:
    if not isinstance(database_name, str) or not _DB_NAME_RE.fullmatch(database_name):
        raise ClickHousePolicyError("Invalid ClickHouse database name.")
    if database_name.lower() in _FORBIDDEN_SCHEMAS:
        raise ClickHousePolicyError("Access to system ClickHouse databases is forbidden.")
    return database_name


def _validate_policy_tree(sql: str) -> exp.Expression:
    if not isinstance(sql, str):
        raise ClickHousePolicyError("ClickHouse SQL must be a string.")
    stripped = sql.strip()
    if not stripped:
        raise ClickHousePolicyError("ClickHouse SQL cannot be blank.")
    if len(stripped) > MAX_CLICKHOUSE_SQL_CHARS:
        raise ClickHousePolicyError(
            f"ClickHouse SQL exceeds {MAX_CLICKHOUSE_SQL_CHARS} characters."
        )
    if "\x00" in stripped:
        raise ClickHousePolicyError("ClickHouse SQL must not contain NUL bytes.")
    if ";" in stripped.rstrip(";"):
        raise ClickHousePolicyError("Multi-statement ClickHouse SQL is forbidden.")

    try:
        statements = [
            stmt for stmt in sqlglot.parse(stripped, read="clickhouse") if stmt is not None
        ]
    except SqlglotError:
        raise ClickHousePolicyError("ClickHouse SQL failed syntax validation.") from None
    if len(statements) != 1 or not isinstance(
        statements[0], (exp.Select, exp.SetOperation)
    ):
        raise ClickHousePolicyError("Submit exactly one read-only SELECT statement.")

    tree = statements[0]
    for node in tree.walk():
        if node.args.get("settings"):
            raise ClickHousePolicyError("SETTINGS overrides are forbidden on ClickHouse.")
        if node.args.get("format"):
            raise ClickHousePolicyError("FORMAT clauses are forbidden in user ClickHouse SQL.")

    if any(with_.args.get("recursive") for with_ in tree.find_all(exp.With)):
        raise ClickHousePolicyError("Recursive CTEs are forbidden on ClickHouse.")

    forbidden_nodes = (
        exp.DDL,
        exp.DML,
        exp.Command,
        exp.Into,
        exp.Lock,
        exp.Dot,
        exp.Lateral,
        exp.TableSample,
        exp.Hint,
        exp.Parameter,
        exp.SessionParameter,
        exp.PropertyEQ,
        exp.Placeholder,
    )
    if any(tree.find_all(*forbidden_nodes)):
        raise ClickHousePolicyError("Query contains unsupported or unsafe ClickHouse syntax.")

    for func in tree.find_all(exp.Func):
        if isinstance(func, (exp.And, exp.Or, exp.Exists)):
            continue
        names = {
            func.sql_name().lower(),
            (getattr(func, "name", "") or "").lower(),
        }
        if names & _FORBIDDEN_FUNCTIONS:
            raise ClickHousePolicyError("Forbidden ClickHouse function in query.")
        primary = (
            func.name if isinstance(func, exp.Anonymous) else func.sql_name()
        ).lower()
        if primary not in FUNCTIONS:
            raise ClickHousePolicyError(f"Unsupported ClickHouse function: {primary}.")

    return tree


def compile_clickhouse_query(
    sql: str,
    schema: Mapping[str, Mapping[str, str]],
    policy: Mapping[str, Any],
    *,
    database_name: str,
    max_rows: int = HARD_MAX_ROWS,
) -> str:
    """Compile and policy-wrap a single ClickHouse SELECT into governed SQL."""
    db_name = _validate_database_name(database_name)
    if policy.get("mode") not in ALLOWED_POLICY_MODES:
        raise ClickHousePolicyError("Your current role cannot execute ClickHouse queries.")
    if isinstance(max_rows, bool) or not isinstance(max_rows, int) or not (1 <= max_rows <= HARD_MAX_ROWS):
        raise ClickHousePolicyError(f"max_rows must be between 1 and {HARD_MAX_ROWS}.")

    allowed: dict[str, dict[str, str]] = {}
    for table, columns in (policy.get("table_columns") or {}).items():
        if table in schema and table.lower() not in _FORBIDDEN_SCHEMAS:
            cols = {c: schema[table][c] for c in columns if c in schema[table]}
            if cols:
                allowed[table] = cols
    if not allowed:
        raise ClickHousePolicyError("No ClickHouse tables are authorized for this actor.")

    tree = _validate_policy_tree(sql)
    try:
        sources = physical_tables(tree)
    except ValueError as error:
        raise ClickHousePolicyError(str(error)) from None
    if not sources or len(sources) > 12:
        raise ClickHousePolicyError("Select from one to twelve authorized tables.")
    for table in sources:
        if table.db or table.catalog or table.name not in allowed:
            raise ClickHousePolicyError("The query references a table outside your policy.")

    try:
        tree = qualify(
            tree,
            dialect="clickhouse",
            schema=allowed,
            validate_qualify_columns=True,
        )
    except Exception:
        raise ClickHousePolicyError(
            "Query references an unauthorized or unknown ClickHouse column."
        ) from None

    for table in physical_tables(tree):
        name, alias = table.name, table.alias_or_name
        if name not in allowed:
            raise ClickHousePolicyError("The query references a table outside your policy.")
        source = exp.select(*[exp.column(c, quoted=True) for c in allowed[name]]).from_(
            exp.Table(
                this=exp.to_identifier(name, quoted=True),
                db=exp.to_identifier(db_name, quoted=True),
            )
        )
        for rule in policy.get("row_rules") or []:
            if rule.get("table") != name:
                continue
            column, value = rule.get("column"), rule.get("value")
            if rule.get("op") != "eq" or column not in schema[name] or value is None:
                raise ClickHousePolicyError("A ClickHouse row policy rule is invalid.")
            if isinstance(value, bool):
                literal: exp.Expression = exp.Boolean(this=value)
            elif isinstance(value, (int, float)):
                literal = exp.Literal.number(value)
            elif isinstance(value, str):
                literal = exp.Literal.string(value)
            else:
                raise ClickHousePolicyError("A ClickHouse row policy value is invalid.")
            source = source.where(exp.column(column, quoted=True).eq(literal))
        table.replace(source.subquery(exp.to_identifier(alias, quoted=True)))

    compiled = (
        exp.select("*")
        .from_(tree.subquery("governed"))
        .limit(max_rows)
        .sql(dialect="clickhouse", pretty=False, comments=False)
    )
    _validate_readonly_ast(compiled)
    return compiled


def build_clickhouse_contract(
    *,
    org_id: UUID,
    lease: CredentialLease,
    database_name: str,
    compiled_sql: str,
    schema: Mapping[str, Mapping[str, str]],
    policy: Mapping[str, Any],
    readonly_role_verified: bool,
    max_rows: int = HARD_MAX_ROWS,
    max_bytes: int = HARD_MAX_BYTES,
    statement_timeout_s: float = 10.0,
) -> tuple[ClickHouseIntegrationContract, CompiledPlan]:
    """Mint a server-owned ClickHouseIntegrationContract and bound CompiledPlan."""
    if lease.dialect != "clickhouse":
        raise ClickHousePolicyError("Credential lease dialect must be clickhouse.")
    db_name = _validate_database_name(database_name)
    if lease.source_schema is not None and lease.source_schema != db_name:
        raise ClickHousePolicyError("Lease source_schema does not match database_name.")
    if readonly_role_verified is not True:
        raise ClickHousePolicyError(
            "ClickHouse read-only role verification is required before execution."
        )
    if not (0 < statement_timeout_s <= HARD_MAX_TIMEOUT_S):
        raise ClickHousePolicyError("statement_timeout_s is outside permitted bounds.")
    _validate_readonly_ast(compiled_sql)

    p_ver = policy_digest(policy)
    s_ver = schema_digest(schema)
    plan = create_compiled_plan(
        lease,
        compiled_sql,
        sql_dialect="clickhouse",
        policy_version=p_ver,
        schema_version=s_ver,
    )
    binding = ClickHousePolicyBinding(
        org_id=org_id,
        database_id=lease.database_id,
        database_name=db_name,
        policy_version=p_ver,
        schema_version=s_ver,
        credential_hash=hash_credential(lease.secret_uri_or_payload),
        readonly_role_verified=True,
    )
    contract = ClickHouseIntegrationContract(
        binding=binding,
        plan_hash=plan.plan_hash,
        compiled_sql=compiled_sql,
        max_rows=max_rows,
        max_bytes=max_bytes,
        statement_timeout_s=statement_timeout_s,
    )
    return contract, plan


def verify_clickhouse_contract(
    contract: ClickHouseIntegrationContract,
    *,
    org_id: UUID,
    lease: CredentialLease,
    database_name: str,
    schema: Mapping[str, Mapping[str, str]],
    policy: Mapping[str, Any],
    readonly_role_verified: bool,
) -> CompiledPlan:
    """Re-verify every binding field on a ClickHouseIntegrationContract fail-closed."""
    binding = contract.binding
    if binding.org_id != org_id:
        raise ClickHousePolicyError("ClickHouse contract org_id mismatch.")
    if binding.database_id != lease.database_id:
        raise ClickHousePolicyError("ClickHouse contract database_id mismatch.")
    if binding.database_name != database_name:
        raise ClickHousePolicyError("ClickHouse contract database_name mismatch.")
    if not binding.readonly_role_verified or readonly_role_verified is not True:
        raise ClickHousePolicyError("ClickHouse read-only role is not verified.")
    if binding.credential_hash != hash_credential(lease.secret_uri_or_payload):
        raise ClickHousePolicyError("ClickHouse credential binding is stale.")
    p_ver = policy_digest(policy)
    s_ver = schema_digest(schema)
    if binding.policy_version != p_ver:
        raise ClickHousePolicyError("ClickHouse policy version is stale.")
    if binding.schema_version != s_ver:
        raise ClickHousePolicyError("ClickHouse schema version is stale.")
    _validate_readonly_ast(contract.compiled_sql)
    plan = create_compiled_plan(
        lease,
        contract.compiled_sql,
        sql_dialect="clickhouse",
        policy_version=p_ver,
        schema_version=s_ver,
    )
    if plan.plan_hash != contract.plan_hash:
        raise ClickHousePolicyError("ClickHouse plan hash mismatch.")
    verify_plan_binding(plan, lease, expected_sql_dialect="clickhouse")
    return plan
