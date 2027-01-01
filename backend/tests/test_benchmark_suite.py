"""Smoke and contract verification tests for the offline benchmark suite."""

from __future__ import annotations

from app.engine.benchmarks import run_all_benchmarks


def test_benchmark_suite_runs_offline_with_exact_metrics():
    report = run_all_benchmarks()
    assert set(report.keys()) >= {
        "runtime",
        "classification_accuracy",
        "large_schema",
        "sqlite_csv_connector",
        "concurrent_connector_reads",
        "query_compile_overhead",
        "federation_hash_join",
        "worker_cancel_overhead",
        "mcp_in_memory_overhead",
    }
    acc = report["classification_accuracy"]
    assert acc["metadata_plus_sample"]["f1"] == 1.0
    assert acc["metadata_plus_sample"]["fp"] == 0
    assert acc["metadata_plus_sample"]["fn"] == 0
    # Metadata-only should still catch all metadata-identifiable fields;
    # the 2 opaque sample-only fields (x_field_1, x_field_2) are the expected FN diff.
    assert acc["metadata_only"]["fn"] == 2
    assert acc["metadata_only"]["fp"] == 0

    assert report["large_schema"]["total_columns"] == 2000
    assert report["sqlite_csv_connector"]["mean_ms"] >= 0
    assert report["query_compile_overhead"]["provider"] == "mocked_static_sql"
    assert report["federation_hash_join"]["joined_rows"] == 500
