"""Read-only BigQuery adapter implementing the unified DatabaseAdapter contract.

Uses a lazy import of google.cloud.bigquery (install backend/requirements-bigquery.txt)
so core MORPHY builds stay lightweight. Enforces:
- No service account key JSON embedded in URIs, logs, or repr (ADC / factory only).
- Single read-only SELECT / SetOperation AST validation blocking DML/DDL,
  EXPORT DATA, LOAD DATA, scripting (DECLARE/BEGIN/END/CALL), EXTERNAL_QUERY,
  ML/AI/NET remote functions, multi-statements, and INFORMATION_SCHEMA access.
- Strict project + dataset scoping on every referenced table.
- Mandatory dry-run query job enforcing maximum_bytes_billed before execution.
- Server-side job_timeout_ms + asyncio timeout, job.cancel() cancellation,
  bounded rows/UTF-8 bytes, normalized Adapter*Errors, and 4,096 column cap.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import math
import re
import time
from typing import Any, Callable
from urllib.parse import parse_qs, unquote, urlsplit

import sqlglot
from sqlglot import expressions as exp
from sqlglot.errors import SqlglotError

from ..security import FUNCTIONS
from .base import (
    AdapterAuthError,
    AdapterCancelled,
    AdapterCapabilities,
    AdapterConfigError,
    AdapterLimitExceeded,
    AdapterNotConfigured,
    AdapterPlanError,
    AdapterTimeout,
    AdapterUnavailable,
    CancellationToken,
    CompiledPlan,
    ConnectionTestResult,
    CredentialLease,
    ExecutionLimits,
    ForeignKeyEdge,
    QueryResult,
    utf8_row_bytes,
    verify_plan_binding,
)

DEFAULT_MAX_BYTES_BILLED = 100_000_000  # 100 MB
HARD_MAX_BYTES_BILLED = 10_000_000_000  # 10 GB

_PROJECT_RE = re.compile(r"^[a-z][a-z0-9-]{2,61}[a-z0-9]$")
_DATASET_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,1023}$")
_LOCATION_RE = re.compile(r"^[A-Za-z0-9-]{2,32}$")
_ALLOWED_URI_PARAMS = frozenset({"location", "max_bytes_billed"})
_SECRET_TOKENS = (
    "private_key",
    "client_email",
    "service_account",
    "credentials",
    "access_token",
    "api_key",
    "secret",
    "password",
)
_FORBIDDEN_FUNCTIONS = frozenset(
    {
        "external_query",
        "safe_external_query",
        "remote_function",
        "session_user",
        "current_user",
        "eval",
    }
)
_FORBIDDEN_FUNC_PREFIXES = ("ml.", "ai.", "net.", "keys.", "aead.", "external_")


@dataclass(frozen=True)
class _BigQueryTarget:
    project_id: str
    dataset_id: str
    location: str | None
    max_bytes_billed: int

    def __repr__(self) -> str:
        return (
            f"_BigQueryTarget(project_id={self.project_id!r}, "
            f"dataset_id={self.dataset_id!r}, location={self.location!r}, "
            f"max_bytes_billed={self.max_bytes_billed!r})"
        )


def _parse_bigquery_uri(
    uri: str,
    allowed_projects: frozenset[str] = frozenset(),
    *,
    default_max_bytes_billed: int = DEFAULT_MAX_BYTES_BILLED,
) -> _BigQueryTarget:
    if not isinstance(uri, str) or not uri or any(ord(ch) < 32 for ch in uri):
        raise AdapterConfigError("Invalid BigQuery target URI.")
    lowered = uri.lower()
    if "{" in uri or "}" in uri or any(token in lowered for token in _SECRET_TOKENS):
        raise AdapterConfigError(
            "Service account JSON keys and credentials must not be embedded in BigQuery URIs."
        )
    parts = urlsplit(uri)
    if parts.scheme != "bigquery":
        raise AdapterConfigError("BigQuery URI must use bigquery://<project>/<dataset> scheme.")
    if parts.fragment:
        raise AdapterConfigError("BigQuery URI must not contain a fragment.")
    if parts.username or parts.password or "@" in parts.netloc:
        raise AdapterConfigError("BigQuery URI must not contain embedded user credentials.")
    if not parts.hostname:
        raise AdapterConfigError("BigQuery URI must specify a GCP project_id.")
    project_id = parts.hostname.lower()
    if not _PROJECT_RE.fullmatch(project_id):
        raise AdapterConfigError("Invalid BigQuery project_id.")
    if allowed_projects:
        normalized_projects = {p.strip().lower() for p in allowed_projects if p.strip()}
        if project_id not in normalized_projects:
            raise AdapterConfigError("BigQuery project is not in the configured allowlist.")

    path_parts = [unquote(seg) for seg in parts.path.split("/") if seg]
    if len(path_parts) != 1:
        raise AdapterConfigError("BigQuery URI must specify a single dataset path segment.")
    dataset_id = path_parts[0]
    if not _DATASET_RE.fullmatch(dataset_id) or dataset_id.lower() == "information_schema":
        raise AdapterConfigError("Invalid BigQuery dataset_id.")

    params = parse_qs(parts.query, keep_blank_values=True)
    for key, values in params.items():
        if key not in _ALLOWED_URI_PARAMS:
            raise AdapterConfigError(f"Unsupported BigQuery URI parameter: {key}.")
        if len(values) != 1:
            raise AdapterConfigError(f"Duplicate BigQuery URI parameter: {key}.")

    location = params.get("location", [None])[0]
    if location is not None and not _LOCATION_RE.fullmatch(location):
        raise AdapterConfigError("Invalid BigQuery location.")

    max_bytes_billed = default_max_bytes_billed
    if "max_bytes_billed" in params:
        raw_cap = params["max_bytes_billed"][0]
        if not raw_cap.isdigit():
            raise AdapterConfigError("max_bytes_billed must be a positive integer.")
        max_bytes_billed = int(raw_cap)
    if not (1 <= max_bytes_billed <= HARD_MAX_BYTES_BILLED):
        raise AdapterConfigError(
            f"max_bytes_billed must be between 1 and {HARD_MAX_BYTES_BILLED}."
        )

    return _BigQueryTarget(
        project_id=project_id,
        dataset_id=dataset_id,
        location=location,
        max_bytes_billed=max_bytes_billed,
    )


def _forbidden_ast_types() -> tuple[type[Any], ...]:
    names = (
        "DDL",
        "DML",
        "Export",
        "LoadData",
        "Declare",
        "Command",
        "EndStatement",
        "Into",
        "Lock",
        "Lateral",
        "TableSample",
        "Parameter",
        "SessionParameter",
        "Placeholder",
        "PropertyEQ",
        "Hint",
    )
    return tuple(getattr(exp, name) for name in names if hasattr(exp, name))


_FORBIDDEN_AST_NODES = _forbidden_ast_types()


def _validate_bigquery_ast(sql: str, *, project_id: str, dataset_id: str) -> None:
    if not isinstance(sql, str) or not sql.strip():
        raise AdapterPlanError("Compiled BigQuery SQL plan is empty.")
    if "\x00" in sql:
        raise AdapterPlanError("BigQuery SQL plan must not contain NUL bytes.")
    stripped = sql.strip()
    if ";" in stripped.rstrip(";"):
        raise AdapterPlanError("Multi-statement BigQuery SQL is forbidden.")
    try:
        statements = [stmt for stmt in sqlglot.parse(stripped, read="bigquery") if stmt is not None]
    except SqlglotError:
        raise AdapterPlanError("BigQuery SQL plan failed syntax validation.") from None
    if len(statements) != 1:
        raise AdapterPlanError("Only a single read-only SELECT statement is allowed on BigQuery.")
    tree = statements[0]
    if not isinstance(tree, (exp.Select, exp.SetOperation)):
        raise AdapterPlanError("Only read-only SELECT queries are allowed on BigQuery.")
    if any(with_.args.get("recursive") for with_ in tree.find_all(exp.With)):
        raise AdapterPlanError("Recursive CTEs are forbidden on BigQuery.")
    if any(tree.find_all(*_FORBIDDEN_AST_NODES)):
        raise AdapterPlanError("BigQuery query contains forbidden DDL, DML, export, or script syntax.")

    cte_names = {
        cte.alias_or_name.lower() for cte in tree.find_all(exp.CTE) if cte.alias_or_name
    }
    expected_project = project_id.lower()
    expected_dataset = dataset_id.lower()

    for table in tree.find_all(exp.Table):
        t_name = (table.name or "").lower()
        t_db = (table.db or "").lower()
        t_cat = (table.catalog or "").lower()
        if not t_db and not t_cat and t_name in cte_names:
            continue
        if t_cat and not t_db:
            raise AdapterPlanError("BigQuery table reference with project must include dataset.")
        if t_cat and t_cat != expected_project:
            raise AdapterPlanError("Cross-project BigQuery table access is forbidden.")
        if t_db and t_db != expected_dataset:
            raise AdapterPlanError("Cross-dataset BigQuery table access is forbidden.")
        if t_name == "information_schema" or t_db == "information_schema" or t_name.startswith("__"):
            raise AdapterPlanError("Access to BigQuery metadata/system tables is forbidden.")
        if "information_schema" in table.sql(dialect="bigquery").lower():
            raise AdapterPlanError("Access to BigQuery INFORMATION_SCHEMA is forbidden.")

    for func in tree.find_all(exp.Func):
        if isinstance(func, (exp.And, exp.Or, exp.Exists)):
            continue
        sql_text = func.sql(dialect="bigquery").lower()
        names = {
            (func.sql_name() or "").lower(),
            (getattr(func, "name", "") or "").lower(),
        }
        if names & _FORBIDDEN_FUNCTIONS:
            raise AdapterPlanError("Forbidden BigQuery function in query plan.")
        if any(
            n.startswith(_FORBIDDEN_FUNC_PREFIXES)
            for n in names
            if n
        ) or sql_text.startswith(_FORBIDDEN_FUNC_PREFIXES):
            raise AdapterPlanError("Forbidden BigQuery remote/ML function in query plan.")


def _map_bigquery_error(
    error: BaseException,
) -> AdapterAuthError | AdapterPlanError | AdapterLimitExceeded | AdapterTimeout | AdapterCancelled | AdapterUnavailable:
    name = type(error).__name__
    code = getattr(error, "code", None)
    if code in {401, 403} or "Forbidden" in name or "Unauthorized" in name:
        return AdapterAuthError("BigQuery rejected authentication or read permission.")
    if "BytesBilled" in name or "Quota" in name or code == 413:
        return AdapterLimitExceeded("BigQuery query exceeded byte or quota limit.")
    if code in {408, 504} or "Timeout" in name or "DeadlineExceeded" in name:
        return AdapterTimeout("BigQuery query exceeded timeout.")
    if "Cancel" in name:
        return AdapterCancelled("BigQuery query was cancelled.")
    if code in {400, 404, 422} or "BadRequest" in name:
        return AdapterPlanError("BigQuery rejected the compiled query plan.")
    return AdapterUnavailable("BigQuery source is temporarily unavailable.")


class BigQueryAdapter:
    """Read-only BigQuery adapter with dry-run byte cap, project/dataset scoping, and cancel."""

    def __init__(
        self,
        allowed_projects: frozenset[str] = frozenset(),
        *,
        max_bytes_billed: int = DEFAULT_MAX_BYTES_BILLED,
        client_factory: Callable[[_BigQueryTarget], Any] | None = None,
    ) -> None:
        if isinstance(max_bytes_billed, bool) or not isinstance(max_bytes_billed, int) or not (
            1 <= max_bytes_billed <= HARD_MAX_BYTES_BILLED
        ):
            raise AdapterConfigError(
                f"max_bytes_billed must be between 1 and {HARD_MAX_BYTES_BILLED}."
            )
        self._allowed_projects = frozenset(p.strip().lower() for p in allowed_projects if p.strip())
        self._default_max_bytes_billed = max_bytes_billed
        self._client_factory = client_factory
        self._lease: CredentialLease | None = None
        self._target: _BigQueryTarget | None = None
        self._client: Any = None
        self._bq_module: Any = None
        self._active_job: Any = None
        self._active_job_id: str | None = None

    def get_capabilities(self) -> AdapterCapabilities:
        return AdapterCapabilities(
            dialect="bigquery",
            sql_dialect="bigquery",
            supports_remote_uri=False,
            supports_file_import=False,
            supports_foreign_keys=False,
            supports_explain_plan=True,
            supports_cancellation=True,
            supports_pooling=False,
            supports_tls_verify_full=True,
            supports_binary_equality=False,
            approved_functions=frozenset(FUNCTIONS),
            unavailable_reason="externally_blocked_unverified_sandbox",
        )

    def _load_bq_module(self) -> Any:
        if self._bq_module is not None:
            return self._bq_module
        try:
            from google.cloud import bigquery  # type: ignore[import-not-found]
        except ImportError:
            raise AdapterNotConfigured(
                "Install backend/requirements-bigquery.txt to enable BigQuery connections."
            ) from None
        self._bq_module = bigquery
        return bigquery

    def _open_client(self, target: _BigQueryTarget) -> Any:
        if self._client_factory is not None:
            return self._client_factory(target)
        bigquery = self._load_bq_module()
        return bigquery.Client(project=target.project_id, location=target.location)

    def _make_job_config(
        self,
        target: _BigQueryTarget,
        *,
        dry_run: bool,
        max_bytes_billed: int,
        timeout_ms: int | None = None,
        query_parameters: list[Any] | None = None,
    ) -> Any:
        if self._client_factory is not None and self._bq_module is None:
            # Lightweight fallback object for unit-test mocks without google-cloud-bigquery installed.
            from types import SimpleNamespace

            return SimpleNamespace(
                dry_run=dry_run,
                use_query_cache=False,
                maximum_bytes_billed=max_bytes_billed,
                default_dataset=f"{target.project_id}.{target.dataset_id}",
                job_timeout_ms=timeout_ms,
                query_parameters=query_parameters or [],
            )
        bigquery = self._load_bq_module()
        kwargs: dict[str, Any] = {
            "dry_run": dry_run,
            "use_query_cache": False,
            "maximum_bytes_billed": max_bytes_billed,
            "default_dataset": f"{target.project_id}.{target.dataset_id}",
        }
        if timeout_ms is not None:
            kwargs["job_timeout_ms"] = timeout_ms
        if query_parameters:
            kwargs["query_parameters"] = query_parameters
        return bigquery.QueryJobConfig(**kwargs)

    def _require_session(self) -> tuple[CredentialLease, _BigQueryTarget, Any]:
        if self._lease is None or self._target is None or self._client is None:
            raise AdapterConfigError("Connect the BigQuery adapter first.")
        return self._lease, self._target, self._client

    async def connect(self, lease: CredentialLease) -> None:
        if lease.dialect != "bigquery":
            raise AdapterConfigError("BigQueryAdapter only accepts bigquery leases.")
        target = _parse_bigquery_uri(
            lease.secret_uri_or_payload,
            self._allowed_projects,
            default_max_bytes_billed=self._default_max_bytes_billed,
        )
        if lease.source_schema is not None and lease.source_schema != target.dataset_id:
            raise AdapterConfigError("Credential lease source_schema does not match BigQuery dataset.")
        client = None
        try:
            client = await asyncio.to_thread(self._open_client, target)
            await asyncio.to_thread(
                client.get_dataset, f"{target.project_id}.{target.dataset_id}"
            )
        except (
            AdapterNotConfigured,
            AdapterConfigError,
            AdapterAuthError,
            AdapterPlanError,
            AdapterLimitExceeded,
            AdapterTimeout,
            AdapterCancelled,
            AdapterUnavailable,
        ):
            self._close_client_quietly(client)
            raise
        except Exception as error:
            self._close_client_quietly(client)
            raise _map_bigquery_error(error) from None
        await self.close()
        self._lease = lease
        self._target = target
        self._client = client

    @staticmethod
    def _close_client_quietly(client: Any) -> None:
        if client is not None and hasattr(client, "close"):
            try:
                client.close()
            except Exception:
                pass

    async def test_connection(self, lease: CredentialLease) -> ConnectionTestResult:
        started = time.perf_counter()
        try:
            await self.connect(lease)
            schema = await self.reflect_schema()
            return ConnectionTestResult(
                ok=True,
                latency_ms=round((time.perf_counter() - started) * 1000, 2),
                table_count=len(schema),
            )
        except (
            AdapterNotConfigured,
            AdapterConfigError,
            AdapterAuthError,
            AdapterPlanError,
            AdapterLimitExceeded,
            AdapterTimeout,
            AdapterCancelled,
            AdapterUnavailable,
        ) as error:
            return ConnectionTestResult(
                ok=False,
                latency_ms=round((time.perf_counter() - started) * 1000, 2),
                error_code=error.code,
                safe_hint=str(error),
            )
        finally:
            await self.close()

    def _reflect_schema_sync(self, client: Any, target: _BigQueryTarget) -> dict[str, dict[str, str]]:
        sql = (
            f"SELECT table_name, column_name, data_type "
            f"FROM `{target.project_id}`.`{target.dataset_id}`.INFORMATION_SCHEMA.COLUMNS "
            f"ORDER BY table_name, ordinal_position "
            f"LIMIT 4097"
        )
        cfg = self._make_job_config(
            target,
            dry_run=False,
            max_bytes_billed=target.max_bytes_billed,
            timeout_ms=10_000,
        )
        job = client.query(sql, job_config=cfg, location=target.location)
        rows = job.result(max_results=4097, timeout=10.0)
        schema: dict[str, dict[str, str]] = {}
        col_count = 0
        for row in rows:
            col_count += 1
            if col_count > 4096:
                raise AdapterConfigError(
                    "Use a BigQuery dataset with at most 4,096 reflected columns."
                )
            schema.setdefault(str(row[0]), {})[str(row[1])] = str(row[2])
        return schema

    async def reflect_schema(self) -> dict[str, dict[str, str]]:
        _, target, client = self._require_session()
        try:
            return await asyncio.to_thread(self._reflect_schema_sync, client, target)
        except AdapterConfigError:
            raise
        except Exception as error:
            raise _map_bigquery_error(error) from None

    async def discover_foreign_keys(self) -> list[ForeignKeyEdge]:
        self._require_session()
        return []

    async def validate_plan(self, plan: CompiledPlan) -> None:
        lease, target, _ = self._require_session()
        verify_plan_binding(plan, lease, expected_sql_dialect="bigquery")
        _validate_bigquery_ast(
            plan.sql, project_id=target.project_id, dataset_id=target.dataset_id
        )

    def _cancel_job_quietly(self, job: Any, client: Any, target: _BigQueryTarget, query_id: str | None) -> None:
        if job is not None and hasattr(job, "cancel"):
            try:
                job.cancel()
                return
            except Exception:
                pass
        if query_id and client is not None and hasattr(client, "cancel_job"):
            try:
                client.cancel_job(query_id, location=target.location)
            except Exception:
                pass

    def _execute_sync(
        self,
        client: Any,
        target: _BigQueryTarget,
        plan: CompiledPlan,
        limits: ExecutionLimits,
        cancel: CancellationToken | None,
    ) -> QueryResult:
        started = time.perf_counter()
        sql_text = plan.sql.rstrip().rstrip(";")
        effective_cap = target.max_bytes_billed
        timeout_ms = max(1, int(math.ceil(limits.statement_timeout_s * 1000)))

        # Mandatory dry-run byte estimation gate before executing real query.
        dry_cfg = self._make_job_config(
            target,
            dry_run=True,
            max_bytes_billed=effective_cap,
            timeout_ms=timeout_ms,
        )
        dry_job = client.query(sql_text, job_config=dry_cfg, location=target.location)
        est_bytes = getattr(dry_job, "total_bytes_processed", None)
        if isinstance(est_bytes, bool) or not isinstance(est_bytes, int) or est_bytes < 0:
            raise AdapterPlanError("BigQuery dry-run did not return a valid byte estimate.")
        if est_bytes > effective_cap:
            raise AdapterLimitExceeded(
                "BigQuery query estimated bytes exceed maximum_bytes_billed cap."
            )
        if cancel is not None and cancel.is_cancelled():
            raise AdapterCancelled("BigQuery query cancelled before execution.")

        run_cfg = self._make_job_config(
            target,
            dry_run=False,
            max_bytes_billed=effective_cap,
            timeout_ms=timeout_ms,
        )
        job = client.query(sql_text, job_config=run_cfg, location=target.location)
        self._active_job = job
        job_id = getattr(job, "job_id", None)
        self._active_job_id = str(job_id) if job_id else None

        rows: list[list[Any]] = []
        bytes_read = 0
        truncated = False
        columns: list[str] = []
        column_types: list[str] = []
        deadline = time.monotonic() + limits.statement_timeout_s

        try:
            row_iter = job.result(
                page_size=limits.batch_size,
                max_results=limits.max_rows + 1,
                timeout=limits.statement_timeout_s,
            )
            schema_fields = getattr(row_iter, "schema", None) or getattr(job, "schema", None) or ()
            columns = [str(f.name) for f in schema_fields]
            column_types = [str(getattr(f, "field_type", "UNKNOWN")) for f in schema_fields]

            for raw_row in row_iter:
                if cancel is not None and cancel.is_cancelled():
                    self._cancel_job_quietly(job, client, target, self._active_job_id)
                    raise AdapterCancelled("BigQuery query cancelled.")
                if time.monotonic() > deadline:
                    self._cancel_job_quietly(job, client, target, self._active_job_id)
                    raise AdapterTimeout("BigQuery query exceeded statement_timeout_s.")
                if len(rows) >= limits.max_rows:
                    truncated = True
                    break
                values = list(raw_row.values()) if hasattr(raw_row, "values") else list(raw_row)
                row_size = utf8_row_bytes(values)
                if bytes_read + row_size > limits.max_bytes:
                    raise AdapterLimitExceeded(
                        "BigQuery result exceeded configured max_bytes limit."
                    )
                bytes_read += row_size
                rows.append(values)
        finally:
            self._active_job = None
            self._active_job_id = None

        return QueryResult(
            columns=columns,
            column_types=column_types,
            rows=rows,
            row_count=len(rows),
            truncated=truncated,
            elapsed_ms=round((time.perf_counter() - started) * 1000, 2),
            bytes_read=bytes_read,
            sql=plan.sql,
        )

    async def execute_readonly(
        self,
        plan: CompiledPlan,
        limits: ExecutionLimits,
        cancel: CancellationToken | None = None,
    ) -> QueryResult:
        lease, target, client = self._require_session()
        limits.validate()
        verify_plan_binding(plan, lease, expected_sql_dialect="bigquery")
        _validate_bigquery_ast(
            plan.sql, project_id=target.project_id, dataset_id=target.dataset_id
        )
        if cancel is not None and cancel.is_cancelled():
            raise AdapterCancelled("Query cancelled before execution.")

        unsubscribe = None
        if cancel is not None:
            def _on_cancel() -> None:
                self._cancel_job_quietly(self._active_job, client, target, self._active_job_id)

            unsubscribe = cancel.on_cancel(_on_cancel)

        try:
            async with asyncio.timeout(limits.statement_timeout_s):
                return await asyncio.to_thread(
                    self._execute_sync, client, target, plan, limits, cancel
                )
        except TimeoutError:
            self._cancel_job_quietly(self._active_job, client, target, self._active_job_id)
            raise AdapterTimeout("BigQuery query exceeded statement_timeout_s.") from None
        except (
            AdapterAuthError,
            AdapterCancelled,
            AdapterLimitExceeded,
            AdapterPlanError,
            AdapterTimeout,
            AdapterUnavailable,
        ):
            raise
        except Exception as error:
            if cancel is not None and cancel.is_cancelled():
                raise AdapterCancelled("BigQuery query cancelled.") from None
            raise _map_bigquery_error(error) from None
        finally:
            if unsubscribe is not None:
                unsubscribe()

    async def cancel_query(self, query_id: str | None = None) -> None:
        if self._client is None or self._target is None:
            return
        qid = query_id or self._active_job_id
        if self._active_job is None and not qid:
            return
        await asyncio.to_thread(
            self._cancel_job_quietly, self._active_job, self._client, self._target, qid
        )

    async def close(self) -> None:
        client = self._client
        self._client = None
        self._lease = None
        self._target = None
        self._active_job = None
        self._active_job_id = None
        if client is not None:
            await asyncio.to_thread(self._close_client_quietly, client)
