"""Tests for federation connector-pair capability matrix."""

import pytest

from app.engine.federation.capabilities import (
    assert_pair_allowed,
    build_pair_matrix,
    describe_pair,
    list_verified_pairs,
)


def test_postgres_sqlite_pair_verified_staging_only() -> None:
    pair = describe_pair("postgres", "sqlite")
    assert pair.status == "verified_staging_bridge"
    assert pair.enabled_by_default is False
    assert pair.requires_human_approval is True
    assert pair.supports_inner_join is True
    assert pair.supports_left_join is False
    assert pair.supports_cross_join is False
    # Order-independent canonical lookup
    assert describe_pair("SQLite", "POSTGRES") == pair
    assert assert_pair_allowed("postgres", "sqlite").status == "verified_staging_bridge"


def test_unverified_pairs_fail_closed() -> None:
    with pytest.raises(ValueError, match="experimental_unverified_pair"):
        assert_pair_allowed("duckdb", "postgres")
    with pytest.raises(ValueError, match="unsupported_pending_contract"):
        assert_pair_allowed("clickhouse", "postgres")
    with pytest.raises(ValueError, match="unsupported_pending_contract"):
        assert_pair_allowed("mongodb", "sqlite")
    with pytest.raises(ValueError, match="externally_blocked"):
        assert_pair_allowed("snowflake", "postgres")
    with pytest.raises(ValueError, match="externally_blocked"):
        assert_pair_allowed("bigquery", "sqlite")
    with pytest.raises(ValueError, match="unsupported_pending_contract"):
        assert_pair_allowed("unknown_db", "postgres")


def test_explicit_experimental_opt_in_only_allows_known_adapters() -> None:
    allowed = assert_pair_allowed(
        "duckdb",
        "sqlite",
        allow_experimental_pairs=frozenset({("sqlite", "duckdb")}),
    )
    assert allowed.status == "experimental_unverified_pair"
    # Even explicit opt-in cannot unlock externally blocked or contract-pending sources.
    with pytest.raises(ValueError):
        assert_pair_allowed(
            "snowflake",
            "sqlite",
            allow_experimental_pairs=frozenset({("snowflake", "sqlite")}),
        )
    with pytest.raises(ValueError):
        assert_pair_allowed(
            "mongodb",
            "postgres",
            allow_experimental_pairs=frozenset({("mongodb", "postgres")}),
        )


def test_verified_list_and_matrix_honesty() -> None:
    verified = list_verified_pairs()
    assert len(verified) == 1
    assert verified[0]["left_dialect"] == "postgres"
    assert verified[0]["right_dialect"] == "sqlite"
    matrix = build_pair_matrix()
    assert len(matrix) == 45  # 9 * 10 / 2
    verified_in_matrix = [m for m in matrix if m["status"] == "verified_staging_bridge"]
    assert len(verified_in_matrix) == 1
