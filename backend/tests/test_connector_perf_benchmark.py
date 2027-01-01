"""Automated regression test for connector performance benchmark harness."""

from __future__ import annotations

import asyncio

from tests.benchmarks.connector_perf import run_connector_benchmarks


def test_connector_benchmarks_measure_local_connectors_with_zero_callback_leaks():
    report = asyncio.run(run_connector_benchmarks(rows=500))
    assert report["synthetic_only"] is True
    by_name = {c["connector"]: c for c in report["connectors"]}

    sqlite_res = by_name["sqlite_csv"]
    assert sqlite_res["status"] == "measured"
    assert sqlite_res["cancellation"]["cancelled"] == sqlite_res["cancellation"]["attempted"]
    assert sqlite_res["cancellation"]["leaked_callbacks"] == 0
    assert sqlite_res["concurrency"]["throughput_qps"] > 0

    for name in ("parquet_via_sqlite", "duckdb"):
        if by_name[name]["status"] == "measured":
            assert by_name[name]["cancellation"]["cancelled"] == by_name[name]["cancellation"]["attempted"]
            assert by_name[name]["cancellation"]["leaked_callbacks"] == 0

    assert by_name["snowflake"]["status"] == "externally_blocked"
    assert by_name["bigquery"]["status"] == "externally_blocked"
