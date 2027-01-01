"""Reproducible offline benchmark suite (zero external API calls, zero real data).

Run directly:
    python -m app.engine.benchmarks.suite --output benchmark-report.json

Benchmarks:
  1. Schema classification accuracy (metadata-only vs metadata+sample: TP/FP/FN/TN, P/R/F1)
  2. Large schema handling (200 tables x 10 columns = 2,000 columns)
  3. SQLite/CSV connector latency (connect + reflect + governed SELECT on 500 rows)
  4. Query generation contract validation latency (mocked SQL, zero LLM calls)
  5. Bounded federation hash join latency & peak memory (500 x 500 synthetic int64 join)
  6. MCP SDK in-memory tool call overhead (when optional mcp>=2 is installed)
"""

from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path
import platform
import statistics
import time
from typing import Any
from uuid import uuid4

from ..adapters import CredentialLease, ExecutionLimits, SqliteCsvAdapter, create_compiled_plan
from ..federation import SourceStream, execute_federation, parse_plan
from ..security import compile_query
from ..sensitivity import SensitivityCategory, classify_schema


def _pct(values: list[float], p: float) -> float:
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, int(round((p / 100.0) * (len(ordered) - 1)))))
    return round(ordered[idx], 3)


def bench_classification_accuracy() -> dict[str, Any]:
    from tests.fixtures.synthetic_domains.datasets import SYNTHETIC_DOMAINS, load_expected_outcomes

    expected = load_expected_outcomes()
    out: dict[str, Any] = {}
    for mode in ("metadata_only", "metadata_plus_sample"):
        tp = fp = fn = tn = exact_cat = total = 0
        fp_fields: list[str] = []
        fn_fields: list[str] = []
        t0 = time.perf_counter()
        for domain, tables in SYNTHETIC_DOMAINS.items():
            for tbl_name, spec in tables.items():
                samples = None if mode == "metadata_only" else {tbl_name: spec["samples"]}
                report = classify_schema({tbl_name: spec["schema"]}, samples=samples)
                for fc in report.fields:
                    total += 1
                    key = f"{tbl_name}.{fc.column}"
                    exp_cat = expected[domain][key]["category"]
                    exp_sens = exp_cat != SensitivityCategory.NONE.value
                    got_sens = fc.category != SensitivityCategory.NONE
                    if fc.category.value == exp_cat:
                        exact_cat += 1
                    if exp_sens and got_sens:
                        tp += 1
                    elif not exp_sens and got_sens:
                        fp += 1
                        fp_fields.append(f"{domain}/{key}")
                    elif exp_sens and not got_sens:
                        fn += 1
                        fn_fields.append(f"{domain}/{key}")
                    else:
                        tn += 1
        elapsed_ms = round((time.perf_counter() - t0) * 1000, 3)
        precision = round(tp / (tp + fp), 4) if (tp + fp) else 1.0
        recall = round(tp / (tp + fn), 4) if (tp + fn) else 1.0
        f1 = round(2 * precision * recall / (precision + recall), 4) if (precision + recall) else 0.0
        out[mode] = {
            "total_fields": total,
            "tp": tp,
            "fp": fp,
            "fn": fn,
            "tn": tn,
            "precision": precision,
            "recall": recall,
            "f1": f1,
            "exact_category_accuracy": round(exact_cat / total, 4) if total else 0.0,
            "false_positive_fields": fp_fields,
            "false_negative_fields": fn_fields,
            "elapsed_ms": elapsed_ms,
        }
    return out


def bench_large_schema(num_tables: int = 200, cols_per_table: int = 10) -> dict[str, Any]:
    col_names = [
        "id", "status", "created_at", "region", "quantity",
        "email_address", "phone_number", "annual_salary", "pan_number", "password_hash",
    ][:cols_per_table]
    schema = {f"tbl_{i:03d}": {c: "text" for c in col_names} for i in range(num_tables)}
    t0 = time.perf_counter()
    report = classify_schema(schema)
    elapsed_ms = round((time.perf_counter() - t0) * 1000, 2)
    return {
        "tables": num_tables,
        "total_columns": report.total_count,
        "sensitive_columns": report.sensitive_count,
        "elapsed_ms": elapsed_ms,
        "columns_per_second": round(report.total_count / max(elapsed_ms / 1000.0, 1e-6), 1),
    }


def bench_concurrent_connector_reads(concurrency: int = 20, rows: int = 200) -> dict[str, Any]:
    lines = ["id,region,amount"] + [
        f"{i},{'APAC' if i % 2 == 0 else 'EMEA'},{i * 2.0:.1f}" for i in range(rows)
    ]
    csv_text = "\n".join(lines) + "\n"
    policy = {
        "mode": "QUERY_ONLY",
        "table_columns": {"records": ["id", "region", "amount"]},
        "row_rules": [{"table": "records", "column": "region", "op": "eq", "value": "APAC"}],
    }

    async def one() -> int:
        adapter = SqliteCsvAdapter()
        lease = CredentialLease(database_id=uuid4(), dialect="sqlite", secret_uri_or_payload=csv_text)
        await adapter.connect(lease)
        try:
            schema = await adapter.reflect_schema()
            sql = compile_query("SELECT id, amount FROM records", schema, policy, dialect="sqlite")
            plan = create_compiled_plan(lease, sql, sql_dialect="sqlite")
            res = await adapter.execute_readonly(plan, ExecutionLimits(max_rows=500, max_bytes=200_000))
            return res.row_count
        finally:
            await adapter.close()

    t0 = time.perf_counter()

    async def run_batch() -> list[int]:
        return await asyncio.gather(*(one() for _ in range(concurrency)))

    counts = asyncio.run(run_batch())
    elapsed_ms = round((time.perf_counter() - t0) * 1000, 2)
    assert all(c == rows // 2 for c in counts)
    return {
        "concurrency": concurrency,
        "rows_per_source": rows,
        "elapsed_ms": elapsed_ms,
        "requests_per_second": round(concurrency / max(elapsed_ms / 1000.0, 1e-6), 1),
    }


def bench_worker_cancel_overhead(iterations: int = 500) -> dict[str, Any]:
    """Offline micro-benchmark for WorkerCancellationToken subscribe/cancel/cleanup."""
    from ..jobs.worker import WorkerCancellationToken

    fired = 0
    t0 = time.perf_counter()
    for _ in range(iterations):
        tok = WorkerCancellationToken()
        unsub = tok.on_cancel(lambda: None)
        unsub()
        tok.on_cancel(lambda: None)
        tok.cancel()
        if tok.is_cancelled():
            fired += 1
    elapsed_ms = round((time.perf_counter() - t0) * 1000, 3)
    return {
        "mode": "offline_simulated",
        "iterations": iterations,
        "cancelled_verified": fired,
        "elapsed_ms": elapsed_ms,
        "ops_per_second": round(iterations / max(elapsed_ms / 1000.0, 1e-6), 1),
    }


def bench_sqlite_csv_connector(rows: int = 500, iterations: int = 5) -> dict[str, Any]:
    lines = ["id,region,amount,status"]
    for i in range(rows):
        lines.append(f"{i},{'APAC' if i % 2 == 0 else 'EMEA'},{i * 1.5:.2f},paid")
    csv_text = "\n".join(lines) + "\n"
    policy = {
        "mode": "QUERY_ONLY",
        "table_columns": {"records": ["id", "region", "amount", "status"]},
        "row_rules": [{"table": "records", "column": "region", "op": "eq", "value": "APAC"}],
    }
    latencies: list[float] = []

    async def run_once() -> None:
        adapter = SqliteCsvAdapter()
        lease = CredentialLease(database_id=uuid4(), dialect="sqlite", secret_uri_or_payload=csv_text)
        t0 = time.perf_counter()
        await adapter.connect(lease)
        try:
            schema = await adapter.reflect_schema()
            sql = compile_query("SELECT id, amount FROM records", schema, policy, dialect="sqlite")
            plan = create_compiled_plan(lease, sql, sql_dialect="sqlite")
            res = await adapter.execute_readonly(plan, ExecutionLimits(max_rows=500, max_bytes=200_000))
            assert res.row_count == rows // 2
        finally:
            await adapter.close()
        latencies.append((time.perf_counter() - t0) * 1000)

    for _ in range(iterations):
        asyncio.run(run_once())
    return {
        "rows_in_fixture": rows,
        "iterations": iterations,
        "mean_ms": round(statistics.mean(latencies), 3),
        "p50_ms": _pct(latencies, 50),
        "p95_ms": _pct(latencies, 95),
    }


def bench_query_compile_overhead(iterations: int = 25) -> dict[str, Any]:
    schema = {
        "orders": {"id": "bigint", "region": "text", "amount": "numeric", "status": "text"},
        "customers": {"id": "bigint", "name": "text", "email": "text"},
    }
    policy = {
        "mode": "QUERY_ONLY",
        "table_columns": {"orders": ["id", "region", "amount", "status"], "customers": ["id", "name"]},
        "row_rules": [{"table": "orders", "column": "region", "op": "eq", "value": "APAC"}],
    }
    sql = "SELECT o.id, o.amount, c.name FROM orders o JOIN customers c ON o.id = c.id WHERE o.status = 'paid'"
    latencies: list[float] = []
    for _ in range(iterations):
        t0 = time.perf_counter()
        compile_query(sql, schema, policy, dialect="postgres")
        latencies.append((time.perf_counter() - t0) * 1000)
    return {
        "provider": "mocked_static_sql",
        "iterations": iterations,
        "mean_ms": round(statistics.mean(latencies), 3),
        "p50_ms": _pct(latencies, 50),
        "p95_ms": _pct(latencies, 95),
    }


def bench_federation_join(rows_per_side: int = 500) -> dict[str, Any]:
    left_id = "00000000-0000-4000-8000-000000000001"
    right_id = "00000000-0000-4000-8000-000000000002"
    plan = parse_plan(
        {
            "version": 1,
            "left": {"database_id": left_id, "table": "orders"},
            "right": {"database_id": right_id, "table": "customers"},
            "join": {"left_column": "customer_id", "right_column": "id", "key_type": "int64"},
            "output": [
                {"side": "left", "column": "amount", "alias": "amount"},
                {"side": "right", "column": "name", "alias": "name"},
            ],
            "limits": {
                "input_rows_per_source": rows_per_side,
                "input_bytes_total": 1_000_000,
                "output_rows": rows_per_side,
                "output_bytes": 1_000_000,
                "timeout_seconds": 15,
            },
        }
    )
    left = SourceStream(
        left_id, "orders", ("customer_id", "amount"), ("int64", "int64"),
        [(i, i * 10) for i in range(rows_per_side)],
    )
    right = SourceStream(
        right_id, "customers", ("id", "name"), ("int64", "text"),
        [(i, f"cust_{i}") for i in range(rows_per_side)],
    )
    res = asyncio.run(execute_federation(plan, left, right))
    return {
        "rows_per_side": rows_per_side,
        "joined_rows": res.row_count,
        "input_bytes_total": res.input_bytes_total,
        "output_bytes": res.output_bytes,
        "peak_memory_bytes": res.peak_memory_bytes,
        "elapsed_ms": res.elapsed_ms,
    }


def bench_mcp_in_memory_overhead(iterations: int = 10) -> dict[str, Any]:
    try:
        from mcp import Client
        from ...mcp_server import build_server
    except ImportError:
        return {"skipped": True, "reason": "optional mcp package not installed"}

    class _FakeEngine:
        async def get_schema(self, source_id: str) -> dict[str, Any]:
            return {"dialect": "sqlite", "tables": {"records": {"amount": "text"}}}

        async def generate_query(self, source_id: str, question: str) -> dict[str, Any]:
            return {"sql": "SELECT amount FROM records", "requires_execution": True}

    latencies: list[float] = []
    source_id = str(uuid4())

    async def scenario() -> None:
        async with Client(build_server(_FakeEngine())) as client:
            for _ in range(iterations):
                t0 = time.perf_counter()
                res = await client.call_tool("get_schema", {"source_id": source_id})
                assert not res.is_error
                latencies.append((time.perf_counter() - t0) * 1000)

    asyncio.run(scenario())
    return {
        "skipped": False,
        "iterations": iterations,
        "mean_ms": round(statistics.mean(latencies), 3),
        "p50_ms": _pct(latencies, 50),
        "p95_ms": _pct(latencies, 95),
    }


def run_all_benchmarks() -> dict[str, Any]:
    return {
        "runtime": {
            "python": platform.python_version(),
            "platform": platform.platform(),
        },
        "classification_accuracy": bench_classification_accuracy(),
        "large_schema": bench_large_schema(),
        "sqlite_csv_connector": bench_sqlite_csv_connector(),
        "concurrent_connector_reads": bench_concurrent_connector_reads(),
        "query_compile_overhead": bench_query_compile_overhead(),
        "federation_hash_join": bench_federation_join(),
        "worker_cancel_overhead": bench_worker_cancel_overhead(),
        "mcp_in_memory_overhead": bench_mcp_in_memory_overhead(),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=None, help="Optional JSON output path.")
    args = parser.parse_args()
    report = run_all_benchmarks()
    text = json.dumps(report, indent=2)
    if args.output is not None:
        args.output.write_text(text + "\n", encoding="utf-8")
    else:
        print(text)


if __name__ == "__main__":
    main()
