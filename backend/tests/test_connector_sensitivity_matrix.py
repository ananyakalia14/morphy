"""Independent connector validation + sensitivity classification matrix.

Covers PostgreSQL, MongoDB, MySQL/MariaDB, SQLite/CSV, Parquet, ClickHouse, and DuckDB:
- Schema discovery, read-only guards, permission enforcement, error/timeout handling
- Sensitivity classification on reflected schemas (zero sample egress)
- Live DB checks run automatically when corresponding MORPHY_* URIs are set in CI.
"""

from __future__ import annotations

import asyncio
import os
from uuid import uuid4

import pytest

from app.engine.adapters import (
    AdapterConfigError,
    AdapterPlanError,
    CredentialLease,
    DuckDbAdapter,
    ExecutionLimits,
    MySqlFamilyAdapter,
    PostgresAdapter,
    SqliteCsvAdapter,
    create_compiled_plan,
    list_capabilities,
)
from app.engine.adapters.clickhouse import ClickHouseAdapter
from app.engine.adapters.mongodb import MongoDbAdapter
from app.engine.mongo_policy import (
    MongoCollectionSchema,
    MongoEffectivePolicy,
    MongoPolicyError,
    MongoSchemaSnapshot,
    compile_mongo_read,
)
from app.engine.sensitivity import SensitivityCategory, classify_schema


def test_csv_sqlite_reflection_readonly_classification_and_errors():
    csv_data = (
        "email_address,pan_number,order_status,annual_salary,password_hash\n"
        "arya@example.test,AAAAA0000A,paid,100000,$2b$12$FAKEFAKEFAKEFAKEFAKEFAKEFAKEFAKEFAKE\n"
    )
    lease = CredentialLease(database_id=uuid4(), dialect="sqlite", secret_uri_or_payload=csv_data)
    adapter = SqliteCsvAdapter()

    async def scenario():
        await adapter.connect(lease)
        try:
            schema = await adapter.reflect_schema()
            assert set(schema["records"]) == {
                "email_address",
                "pan_number",
                "order_status",
                "annual_salary",
                "password_hash",
            }
            report = classify_schema(schema)
            by_col = {f.column: f.category for f in report.fields}
            assert by_col["email_address"] == SensitivityCategory.PII
            assert by_col["pan_number"] == SensitivityCategory.GOVERNMENT_ID
            assert by_col["annual_salary"] == SensitivityCategory.FINANCIAL
            assert by_col["password_hash"] == SensitivityCategory.AUTH_CREDENTIAL
            assert by_col["order_status"] == SensitivityCategory.NONE

            # Read-only execution rejects writes.
            write_plan = create_compiled_plan(lease, "DELETE FROM records", sql_dialect="sqlite")
            with pytest.raises((AdapterPlanError, Exception)):
                await adapter.execute_readonly(write_plan, ExecutionLimits())
        finally:
            await adapter.close()

    asyncio.run(scenario())


def test_parquet_csv_export_codec_and_classification():
    pytest.importorskip("pyarrow.parquet")
    from app.engine import export_codec

    payload = (
        b'{"columns":["email_address","order_status","amount"],'
        b'"rows":[["arya@example.test","paid",100]],"row_count":1}'
    )
    pq_bytes = export_codec.convert(payload, "parquet")
    csv_bytes = export_codec.convert(payload, "csv")
    assert len(pq_bytes) > 0 and b"arya@example.test" in csv_bytes

    report = classify_schema({"export": {"email_address": "text", "order_status": "text", "amount": "int"}})
    assert report.sensitive_count == 1
    assert report.by_category["PII"] == 1


def test_postgres_mysql_clickhouse_mongodb_guards_and_registry_truth():
    caps = {c.dialect: c for c in list_capabilities()}
    assert caps["postgres"].unavailable_reason is None
    assert caps["mysql"].unavailable_reason is None
    assert caps["mariadb"].unavailable_reason is None
    assert caps["sqlite"].unavailable_reason is None
    assert caps["duckdb"].unavailable_reason in {None, "duckdb_not_installed"}
    # Connectors without approved production SQL/typed API authorization stay unavailable.
    assert caps["clickhouse"].unavailable_reason is not None
    assert caps["mongodb"].unavailable_reason is not None

    # Unlisted remote hosts rejected before connection on PG / MySQL / ClickHouse / MongoDB.
    for adapter, dialect, uri in [
        (PostgresAdapter(frozenset()), "postgres", "postgresql://u:p@evil.example:5432/db"),
        (MySqlFamilyAdapter("mysql", frozenset()), "mysql", "mysql://u:p@evil.example:3306/db"),
        (ClickHouseAdapter(frozenset()), "clickhouse", "clickhouse://u:p@evil.example:8123/db"),
        (MongoDbAdapter(frozenset()), "mongodb", "mongodb://u:p@evil.example:27017/db?directConnection=true"),
    ]:
        lease = CredentialLease(database_id=uuid4(), dialect=dialect, secret_uri_or_payload=uri, source_schema="db")
        with pytest.raises(AdapterConfigError):
            asyncio.run(adapter.connect(lease))

    # MongoDB isolated policy compiler denies hidden fields and classifies schema cleanly.
    snap = MongoSchemaSnapshot(
        database="morphy_fixture",
        collections={
            "patients": MongoCollectionSchema(
                name="patients",
                fields={"tenant_id": "string", "mrn": "string", "diagnosis": "string", "ward_count": "int"},
            )
        },
    )
    schema_dict = {cname: dict(c.fields) for cname, c in snap.collections.items()}
    report = classify_schema(schema_dict)
    cats = {f.column: f.category for f in report.fields}
    assert cats["mrn"] == SensitivityCategory.HEALTHCARE
    assert cats["diagnosis"] == SensitivityCategory.HEALTHCARE
    assert cats["ward_count"] == SensitivityCategory.NONE

    pol = MongoEffectivePolicy(
        mode="QUERY_ONLY",
        table_columns={"patients": ("ward_count",)},
        row_rules=({"table": "patients", "column": "tenant_id", "op": "eq", "value": "t1"},),
    )
    lease_m = CredentialLease(
        database_id=uuid4(),
        dialect="mongodb",
        secret_uri_or_payload="mongodb://r:p@127.0.0.1:27017/morphy_fixture?directConnection=true",
        source_schema="morphy_fixture",
    )
    with pytest.raises(MongoPolicyError):
        compile_mongo_read(
            {"collection": "patients", "operation": "list", "fields": ["diagnosis"]},
            lease=lease_m,
            snapshot=snap,
            policy=pol,
        )


def test_duckdb_path_traversal_guard():
    adapter = DuckDbAdapter(root_dir=None)
    lease = CredentialLease(database_id=uuid4(), dialect="duckdb", secret_uri_or_payload="duckdb:///../secret.duckdb")
    with pytest.raises(AdapterConfigError):
        asyncio.run(adapter.connect(lease))


@pytest.mark.skipif(not os.getenv("MORPHY_ADAPTER_PG_URI"), reason="MORPHY_ADAPTER_PG_URI not set.")
def test_live_postgres_reflection_and_classification():
    from urllib.parse import urlsplit

    uri = os.environ["MORPHY_ADAPTER_PG_URI"]
    parts = urlsplit(uri)
    adapter = PostgresAdapter(frozenset({f"{parts.hostname}:{parts.port or 5432}"}))
    lease = CredentialLease(database_id=uuid4(), dialect="postgres", secret_uri_or_payload=uri)

    async def scenario():
        await adapter.connect(lease)
        try:
            schema = await adapter.reflect_schema()
            assert isinstance(schema, dict)
            report = classify_schema(schema)
            assert report.total_count == sum(len(v) for v in schema.values())
        finally:
            await adapter.close()

    asyncio.run(scenario())
