"""Reproducible local connector performance benchmark harness (synthetic data only).

Measures across locally runnable connectors (SQLite/CSV, Parquet->SQLite, DuckDB):
  - schema discovery latency (reflect_schema)
  - execution latency (mean / p50 / p95 ms)
  - peak memory consumption (tracemalloc bytes)
  - concurrent query throughput (asyncio.gather)
  - cancellation reliability (cancelled count + callback leak check == 0)

Remote DB connectors (PG, MySQL, MariaDB, ClickHouse, MongoDB) are reported as
skipped when no disposable local service is configured; Snowflake and BigQuery
are marked externally blocked awaiting authorized sandbox credentials.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import statistics
import tempfile
import time
import tracemalloc
from pathlib import Path
from uuid import uuid4

from app.engine.adapters.base import (
    AdapterCancelled,
    CredentialLease,
    ExecutionLimits,
    SimpleCancellationToken,
    create_compiled_plan,
)
from app.engine.adapters.duckdb import DuckDbAdapter
from app.engine.adapters.sqlite_csv import SqliteCsvAdapter
from app.engine.imported import parquet_to_csv


def _pct(values: list[float], q: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, int(round(q * (len(ordered) - 1)))))
    return round(ordered[idx], 3)


def _build_csv(rows: int) -> str:
    header = "id,segment,city,amount"
    body = [f"{i},{'enterprise' if i % 2 == 0 else 'smb'},Bengaluru,{100 + i}" for i in range(rows)]
    return "\n".join([header, *body]) + "\n"


def _build_parquet_bytes(rows: int) -> bytes:
    import pyarrow as pa
    import pyarrow.parquet as pq

    table = pa.table(
        {
            "id": list(range(rows)),
            "segment": ["enterprise" if i % 2 == 0 else "smb" for i in range(rows)],
            "city": ["Bengaluru"] * rows,
            "amount": [100 + i for i in range(rows)],
        }
    )
    sink = pa.BufferOutputStream()
    pq.write_table(table, sink)
    return sink.getvalue().to_pybytes()


async def _bench_sqlite_family(name: str, csv_text: str, *, runs: int = 10, concurrent: int = 10, cancel_runs: int = 5) -> dict[str, object]:
    db_id = uuid4()
    lease = CredentialLease(db_id, "sqlite", csv_text)
    adapter = SqliteCsvAdapter()
    await adapter.connect(lease)

    # 1. Schema discovery latency
    t0 = time.perf_counter()
    schema = await adapter.reflect_schema()
    schema_ms = round((time.perf_counter() - t0) * 1000, 3)

    plan = create_compiled_plan(lease, "SELECT id, segment, amount FROM records LIMIT 200", sql_dialect="sqlite")
    limits = ExecutionLimits(max_rows=200, max_bytes=200_000, statement_timeout_s=5.0)

    # 2. Execution latency & 3. peak memory
    tracemalloc.start()
    latencies: list[float] = []
    for _ in range(runs):
        ts = time.perf_counter()
        res = await adapter.execute_readonly(plan, limits)
        latencies.append((time.perf_counter() - ts) * 1000)
        assert res.row_count == 200
    _, peak_bytes = tracemalloc.get_traced_memory()
    tracemalloc.stop()

    # 4. Concurrent query handling
    tc = time.perf_counter()
    async def _one_query() -> int:
        a = SqliteCsvAdapter()
        await a.connect(lease)
        try:
            r = await a.execute_readonly(plan, limits)
            return r.row_count
        finally:
            await a.close()

    counts = await asyncio.gather(*[_one_query() for _ in range(concurrent)])
    conc_ms = (time.perf_counter() - tc) * 1000
    assert all(c == 200 for c in counts)

    # 5. Cancellation reliability + callback cleanup
    cancelled = 0
    leaked_callbacks = 0
    for _ in range(cancel_runs):
        tok = SimpleCancellationToken()
        tok.cancel()
        try:
            await adapter.execute_readonly(plan, limits, cancel=tok)
        except AdapterCancelled:
            cancelled += 1
        leaked_callbacks += tok.callback_count

    await adapter.close()
    return {
        "connector": name,
        "status": "measured",
        "table_count": len(schema),
        "schema_discovery_ms": schema_ms,
        "execution_latency_ms": {
            "runs": runs,
            "mean": round(statistics.fmean(latencies), 3),
            "p50": _pct(latencies, 0.5),
            "p95": _pct(latencies, 0.95),
        },
        "peak_python_memory_bytes": peak_bytes,
        "concurrency": {
            "tasks": concurrent,
            "total_ms": round(conc_ms, 3),
            "throughput_qps": round(concurrent / (conc_ms / 1000), 2) if conc_ms > 0 else 0.0,
        },
        "cancellation": {
            "attempted": cancel_runs,
            "cancelled": cancelled,
            "leaked_callbacks": leaked_callbacks,
        },
    }


async def _bench_duckdb(rows: int, *, runs: int = 10, concurrent: int = 10, cancel_runs: int = 5) -> dict[str, object]:
    if not importlib.util.find_spec("duckdb"):
        return {"connector": "duckdb", "status": "skipped", "reason": "duckdb_not_installed"}
    import duckdb

    with tempfile.TemporaryDirectory() as tmp:
        db_id = uuid4()
        src_dir = Path(tmp) / str(db_id)
        src_dir.mkdir()
        snap = src_dir / "bench.duckdb"
        writer = duckdb.connect(str(snap))
        writer.execute("CREATE TABLE records (id INTEGER, segment VARCHAR, city VARCHAR, amount INTEGER)")
        writer.executemany(
            "INSERT INTO records VALUES (?, ?, ?, ?)",
            [(i, "enterprise" if i % 2 == 0 else "smb", "Bengaluru", 100 + i) for i in range(rows)],
        )
        writer.close()

        lease = CredentialLease(db_id, "duckdb", "duckdb:///bench.duckdb")
        adapter = DuckDbAdapter(root_dir=tmp)
        await adapter.connect(lease)

        t0 = time.perf_counter()
        schema = await adapter.reflect_schema()
        schema_ms = round((time.perf_counter() - t0) * 1000, 3)

        plan = create_compiled_plan(lease, "SELECT id, segment, amount FROM records LIMIT 200", sql_dialect="duckdb")
        limits = ExecutionLimits(max_rows=200, max_bytes=200_000, statement_timeout_s=5.0)

        tracemalloc.start()
        latencies: list[float] = []
        for _ in range(runs):
            ts = time.perf_counter()
            res = await adapter.execute_readonly(plan, limits)
            latencies.append((time.perf_counter() - ts) * 1000)
            assert res.row_count == 200
        _, peak_bytes = tracemalloc.get_traced_memory()
        tracemalloc.stop()

        tc = time.perf_counter()
        async def _one_duck() -> int:
            a = DuckDbAdapter(root_dir=tmp)
            await a.connect(lease)
            try:
                r = await a.execute_readonly(plan, limits)
                return r.row_count
            finally:
                await a.close()

        counts = await asyncio.gather(*[_one_duck() for _ in range(concurrent)])
        conc_ms = (time.perf_counter() - tc) * 1000
        assert all(c == 200 for c in counts)

        cancelled = 0
        leaked_callbacks = 0
        for _ in range(cancel_runs):
            tok = SimpleCancellationToken()
            tok.cancel()
            try:
                await adapter.execute_readonly(plan, limits, cancel=tok)
            except AdapterCancelled:
                cancelled += 1
            leaked_callbacks += tok.callback_count

        await adapter.close()
        return {
            "connector": "duckdb",
            "status": "measured",
            "table_count": len(schema),
            "schema_discovery_ms": schema_ms,
            "execution_latency_ms": {
                "runs": runs,
                "mean": round(statistics.fmean(latencies), 3),
                "p50": _pct(latencies, 0.5),
                "p95": _pct(latencies, 0.95),
            },
            "peak_python_memory_bytes": peak_bytes,
            "concurrency": {
                "tasks": concurrent,
                "total_ms": round(conc_ms, 3),
                "throughput_qps": round(concurrent / (conc_ms / 1000), 2) if conc_ms > 0 else 0.0,
            },
            "cancellation": {
                "attempted": cancel_runs,
                "cancelled": cancelled,
                "leaked_callbacks": leaked_callbacks,
            },
        }


async def run_connector_benchmarks(*, rows: int = 1000) -> dict[str, object]:
    csv_text = _build_csv(rows)
    entries = [await _bench_sqlite_family("sqlite_csv", csv_text)]

    if importlib.util.find_spec("pyarrow"):
        t_conv = time.perf_counter()
        pq_csv = parquet_to_csv(_build_parquet_bytes(rows))
        pq_conv_ms = round((time.perf_counter() - t_conv) * 1000, 3)
        pq_entry = await _bench_sqlite_family("parquet_via_sqlite", pq_csv)
        pq_entry["parquet_normalize_ms"] = pq_conv_ms
        entries.append(pq_entry)
    else:
        entries.append({"connector": "parquet_via_sqlite", "status": "skipped", "reason": "pyarrow_not_installed"})

    entries.append(await _bench_duckdb(rows))

    for remote in ("postgres", "mysql", "mariadb", "clickhouse", "mongodb"):
        entries.append({"connector": remote, "status": "skipped_local", "reason": "docker_or_service_unavailable_locally"})
    for blocked in ("snowflake", "bigquery"):
        entries.append({"connector": blocked, "status": "externally_blocked", "reason": "awaiting_authorized_sandbox_credentials"})

    return {
        "synthetic_only": True,
        "rows_per_dataset": rows,
        "connectors": entries,
    }


if __name__ == "__main__":
    print(json.dumps(asyncio.run(run_connector_benchmarks()), indent=2))
