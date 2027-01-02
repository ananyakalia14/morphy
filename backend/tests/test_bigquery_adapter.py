"""Mocked unit tests for BigQueryAdapter (externally blocked live sandbox)."""

from __future__ import annotations

import asyncio
import sys
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.engine.adapters.base import (
    AdapterAuthError,
    AdapterCancelled,
    AdapterConfigError,
    AdapterLimitExceeded,
    AdapterNotConfigured,
    AdapterPlanError,
    AdapterTimeout,
    AdapterUnavailable,
    CredentialLease,
    DatabaseAdapter,
    ExecutionLimits,
    SimpleCancellationToken,
    create_compiled_plan,
)
from app.engine.adapters.bigquery import BigQueryAdapter, _parse_bigquery_uri, _validate_bigquery_ast


_URI = "bigquery://acme-analytics/sales_mart?location=US&max_bytes_billed=100000"


class _FakeJob:
    def __init__(self, *, total_bytes_processed=1024, rows=None, schema=None, error=None, on_iter=None):
        self.total_bytes_processed = total_bytes_processed
        self._rows = rows or []
        self.schema = schema or [
            SimpleNamespace(name="id", field_type="INTEGER"),
            SimpleNamespace(name="name", field_type="STRING"),
        ]
        self._error = error
        self._on_iter = on_iter
        self.job_id = "bq-job-123"
        self.cancelled = False

    def result(self, **kwargs):
        if self._error is not None:
            raise self._error
        schema = self.schema
        rows = self._rows
        on_iter = self._on_iter

        class _Iter:
            def __init__(self):
                self.schema = schema

            def __iter__(self):
                for r in rows:
                    if on_iter is not None:
                        on_iter()
                    yield r

        return _Iter()

    def cancel(self):
        self.cancelled = True


class _FakeBqClient:
    def __init__(self):
        self.calls = []
        self.dry_bytes = 1024
        self.run_rows = [(1, "alpha"), (2, "beta")]
        self.schema_rows = [("orders", "id", "INT64"), ("orders", "name", "STRING")]
        self.error = None
        self.on_iter = None
        self.last_job = None
        self.cancelled_job_ids = []
        self.closed = False

    def get_dataset(self, ref):
        assert ref == "acme-analytics.sales_mart"
        return SimpleNamespace(dataset_id="sales_mart")

    def query(self, sql, job_config=None, location=None):
        self.calls.append((sql, job_config, location))
        if self.error is not None and not getattr(job_config, "dry_run", False):
            raise self.error
        if "INFORMATION_SCHEMA.COLUMNS" in sql:
            job = _FakeJob(rows=self.schema_rows)
            self.last_job = job
            return job
        if getattr(job_config, "dry_run", False):
            return _FakeJob(total_bytes_processed=self.dry_bytes)
        job = _FakeJob(rows=self.run_rows, on_iter=self.on_iter)
        self.last_job = job
        return job

    def cancel_job(self, job_id, location=None):
        self.cancelled_job_ids.append((job_id, location))

    def close(self):
        self.closed = True


def test_bigquery_capabilities_protocol_and_lazy_import(monkeypatch):
    adapter = BigQueryAdapter(allowed_projects=frozenset({"acme-analytics"}))
    assert isinstance(adapter, DatabaseAdapter)
    caps = adapter.get_capabilities()
    assert caps.dialect == "bigquery"
    assert caps.supports_remote_uri is False
    assert caps.supports_cancellation is True
    assert caps.unavailable_reason == "externally_blocked_unverified_sandbox"

    monkeypatch.setitem(sys.modules, "google", None)
    monkeypatch.setitem(sys.modules, "google.cloud", None)
    monkeypatch.setitem(sys.modules, "google.cloud.bigquery", None)
    lease = CredentialLease(uuid4(), "bigquery", _URI, source_schema="sales_mart")
    with pytest.raises(AdapterNotConfigured):
        asyncio.run(adapter.connect(lease))


def test_bigquery_uri_rejects_embedded_json_and_enforces_project_allowlist():
    target = _parse_bigquery_uri(_URI, frozenset({"acme-analytics"}))
    assert target.project_id == "acme-analytics"
    assert target.dataset_id == "sales_mart"
    assert target.max_bytes_billed == 100000
    assert "private_key" not in repr(target)

    bad_uris = [
        'bigquery://acme-analytics/sales_mart?credentials={"type":"service_account"}',
        "bigquery://acme-analytics/sales_mart?private_key=abc",
        "bigquery://acme-analytics/sales_mart?client_email=a@b.iam.gserviceaccount.com",
        "bigquery://sa:secret@acme-analytics/sales_mart",
        "https://acme-analytics/sales_mart",
        "bigquery://other-project/sales_mart",
        "bigquery://acme-analytics/information_schema",
        "bigquery://acme-analytics/sales_mart/extra",
        "bigquery://acme-analytics/sales_mart?max_bytes_billed=0",
        "bigquery://acme-analytics/sales_mart?max_bytes_billed=999999999999",
        "bigquery://acme-analytics/sales_mart?unknown=1",
        "bigquery://acme-analytics/sales_mart#frag",
    ]
    for uri in bad_uris:
        with pytest.raises(AdapterConfigError):
            _parse_bigquery_uri(uri, frozenset({"acme-analytics"}))


@pytest.mark.parametrize(
    "bad_sql",
    [
        "",
        "SELECT 1; SELECT 2",
        "INSERT INTO orders VALUES (1, 'x')",
        "DELETE FROM orders WHERE id = 1",
        "DROP TABLE orders",
        "EXPORT DATA OPTIONS(uri='gs://b/*.csv') AS SELECT 1",
        "DECLARE x INT64 DEFAULT 1; SELECT x",
        "BEGIN SELECT 1; END",
        "SELECT * FROM EXTERNAL_QUERY('conn', 'SELECT 1')",
        "SELECT * FROM ML.PREDICT(MODEL m, (SELECT 1))",
        "SELECT * FROM `other-proj`.`sales_mart`.`orders`",
        "SELECT * FROM `acme-analytics`.`other_ds`.`orders`",
        "SELECT * FROM other_ds.orders",
        "SELECT * FROM sales_mart.INFORMATION_SCHEMA.TABLES",
        "SELECT * FROM __TABLES__",
        "WITH RECURSIVE r AS (SELECT 1 AS n UNION ALL SELECT n+1 FROM r) SELECT n FROM r",
    ],
)
def test_bigquery_ast_blocks_unsafe_and_cross_scope_queries(bad_sql):
    with pytest.raises(AdapterPlanError):
        _validate_bigquery_ast(bad_sql, project_id="acme-analytics", dataset_id="sales_mart")


def test_bigquery_ast_allows_scoped_tables_and_ctes():
    _validate_bigquery_ast(
        "WITH c AS (SELECT id FROM `acme-analytics`.`sales_mart`.`orders`) SELECT id FROM c",
        project_id="acme-analytics",
        dataset_id="sales_mart",
    )
    _validate_bigquery_ast(
        "SELECT id FROM sales_mart.orders",
        project_id="acme-analytics",
        dataset_id="sales_mart",
    )


def test_bigquery_dry_run_caps_cancel_timeout_and_redaction():
    client = _FakeBqClient()
    adapter = BigQueryAdapter(
        allowed_projects=frozenset({"acme-analytics"}),
        client_factory=lambda _target: client,
    )
    lease = CredentialLease(uuid4(), "bigquery", _URI, source_schema="sales_mart")
    plan = create_compiled_plan(lease, "SELECT id, name FROM orders", sql_dialect="bigquery")

    async def scenario():
        await adapter.connect(lease)
        schema = await adapter.reflect_schema()
        assert schema == {"orders": {"id": "INT64", "name": "STRING"}}
        assert await adapter.discover_foreign_keys() == []

        # Schema > 4096 columns rejected
        client.schema_rows = [("t", f"c{i}", "STRING") for i in range(4097)]
        with pytest.raises(AdapterConfigError, match="4,096"):
            await adapter.reflect_schema()
        client.schema_rows = [("orders", "id", "INT64")]

        # Dry-run runs first and blocks excessive byte estimate
        client.calls.clear()
        client.dry_bytes = 500_000
        with pytest.raises(AdapterLimitExceeded):
            await adapter.execute_readonly(plan, ExecutionLimits())
        assert len(client.calls) == 1
        assert client.calls[0][1].dry_run is True
        assert client.calls[0][1].maximum_bytes_billed == 100000

        # Invalid dry-run byte estimate fails closed
        client.dry_bytes = None
        with pytest.raises(AdapterPlanError):
            await adapter.execute_readonly(plan, ExecutionLimits())

        # Normal run performs dry-run + real run with maximum_bytes_billed & job_timeout_ms
        client.calls.clear()
        client.dry_bytes = 2048
        res = await adapter.execute_readonly(
            plan, ExecutionLimits(max_rows=10, max_bytes=1000, statement_timeout_s=4.0)
        )
        assert res.columns == ["id", "name"]
        assert res.rows == [[1, "alpha"], [2, "beta"]]
        assert len(client.calls) == 2
        assert client.calls[0][1].dry_run is True
        assert client.calls[1][1].dry_run is False
        assert client.calls[1][1].job_timeout_ms == 4000

        # Row truncation
        client.run_rows = [(1, "a"), (2, "b"), (3, "c")]
        trunc = await adapter.execute_readonly(plan, ExecutionLimits(max_rows=2, max_bytes=1000))
        assert trunc.row_count == 2
        assert trunc.truncated is True

        # Multibyte UTF-8 byte cap
        client.run_rows = [(1, "日本語テスト")]
        with pytest.raises(AdapterLimitExceeded):
            await adapter.execute_readonly(plan, ExecutionLimits(max_rows=10, max_bytes=10))

        # Cancellation via token invokes job.cancel() and removes callback
        token = SimpleCancellationToken()
        client.run_rows = [(1, "a"), (2, "b")]
        client.on_iter = token.cancel
        with pytest.raises(AdapterCancelled):
            await adapter.execute_readonly(plan, ExecutionLimits(), cancel=token)
        assert token.callback_count == 0
        assert client.last_job.cancelled is True
        client.on_iter = None

        # Explicit cancel_query by job id calls client.cancel_job
        await adapter.cancel_query("external-job-id")
        assert ("external-job-id", "US") in client.cancelled_job_ids

        # Normalized redacted errors
        class _Forbidden(Exception):
            code = 403

        client.error = _Forbidden("sensitive-gcp-detail")
        with pytest.raises(AdapterAuthError) as exc:
            await adapter.execute_readonly(plan, ExecutionLimits())
        assert "sensitive-gcp-detail" not in str(exc.value)

        class _Timeout(Exception):
            code = 504

        client.error = _Timeout("sensitive-timeout")
        with pytest.raises(AdapterTimeout) as exc:
            await adapter.execute_readonly(plan, ExecutionLimits())
        assert "sensitive-timeout" not in str(exc.value)

        client.error = RuntimeError("sensitive-crash")
        with pytest.raises(AdapterUnavailable) as exc:
            await adapter.execute_readonly(plan, ExecutionLimits())
        assert "sensitive-crash" not in str(exc.value)

        await adapter.close()
        assert client.closed is True

    asyncio.run(scenario())


def test_bigquery_test_connection_redacts_secret():
    adapter = BigQueryAdapter(allowed_projects=frozenset({"acme-analytics"}))
    bad = CredentialLease(
        uuid4(),
        "bigquery",
        "bigquery://acme-analytics/sales_mart?private_key=very-secret-key",
    )
    result = asyncio.run(adapter.test_connection(bad))
    assert result.ok is False
    assert result.error_code == "SOURCE_CONFIG_INVALID"
    assert "very-secret-key" not in (result.safe_hint or "")
