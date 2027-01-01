"""Regression tests for local SQLGlot output-lineage analyzer."""

from __future__ import annotations

from app.engine.lineage import (
    SourceColumnRef,
    analyze_federation_lineage,
    analyze_query_lineage,
    annotate_lineage_sensitivity,
)
from app.engine.sensitivity import classify_schema

SCHEMA = {
    "customers": {"id": "bigint", "email": "text", "full_name": "text", "city": "text"},
    "orders": {"id": "bigint", "customer_id": "bigint", "amount": "numeric", "status": "text"},
    "payments": {"id": "bigint", "order_id": "bigint", "card_number": "text", "paid_at": "timestamp"},
}


def test_aliases_direct_and_star_expansion():
    rep = analyze_query_lineage(
        "SELECT c.email AS contact_info, c.city FROM customers c",
        SCHEMA,
    )
    assert not rep.has_unresolved
    assert rep.referenced_tables == ("customers",)
    c0, c1 = rep.columns
    assert c0.output_name == "contact_info"
    assert c0.source_columns == (SourceColumnRef("customers", "email"),)
    assert c0.is_direct and c0.is_alias and not c0.safe_for_external_release
    assert c1.output_name == "city"
    assert c1.is_direct and not c1.is_alias

    star = analyze_query_lineage("SELECT c.* FROM customers c", SCHEMA)
    assert not star.has_unresolved
    assert [c.output_name for c in star.columns] == ["id", "email", "full_name", "city"]


def test_joins_self_join_and_ambiguous_column_fail_closed():
    joined = analyze_query_lineage(
        """
        SELECT c.id AS cid, o.amount, p.card_number
        FROM customers c
        INNER JOIN orders o ON o.customer_id = c.id
        LEFT JOIN payments p ON p.order_id = o.id
        """,
        SCHEMA,
    )
    assert joined.has_joins and not joined.has_unresolved
    assert joined.referenced_tables == ("customers", "orders", "payments")
    assert joined.columns[2].source_columns == (SourceColumnRef("payments", "card_number"),)

    # Unqualified ambiguous 'id' across customers + orders fails closed.
    ambig = analyze_query_lineage(
        "SELECT id FROM customers JOIN orders ON orders.customer_id = customers.id",
        SCHEMA,
    )
    assert ambig.has_unresolved
    assert ambig.columns[0].unresolved
    assert any("ambiguous_column" in r for r in ambig.columns[0].unresolved_reasons)
    assert len(ambig.columns[0].source_columns) == 2

    # Self-join preserves distinct aliases cleanly.
    self_j = analyze_query_lineage(
        "SELECT a.email AS email_a, b.email AS email_b FROM customers a JOIN customers b ON a.city = b.city",
        SCHEMA,
    )
    assert not self_j.has_unresolved
    assert self_j.columns[0].source_columns == (SourceColumnRef("customers", "email"),)
    assert self_j.columns[1].source_columns == (SourceColumnRef("customers", "email"),)


def test_ctes_chained_and_recursive_cte():
    cte_rep = analyze_query_lineage(
        """
        WITH base_orders AS (
            SELECT customer_id, amount FROM orders
        ),
        rolled AS (
            SELECT customer_id, SUM(amount) AS total_spend
            FROM base_orders
            GROUP BY customer_id
        )
        SELECT c.email, r.total_spend
        FROM customers c
        JOIN rolled r ON r.customer_id = c.id
        """,
        SCHEMA,
    )
    assert cte_rep.has_ctes and cte_rep.has_aggregates and not cte_rep.has_unresolved
    spend = cte_rep.columns[1]
    assert spend.is_aggregate and spend.is_calculated and not spend.is_direct
    assert spend.source_columns == (SourceColumnRef("orders", "amount"),)
    assert not spend.safe_for_external_release

    rec = analyze_query_lineage(
        "WITH RECURSIVE tree AS (SELECT id FROM customers UNION ALL SELECT id FROM tree) SELECT id FROM tree",
        SCHEMA,
    )
    assert rec.has_unresolved
    assert rec.columns[0].unresolved
    assert "recursive_cte" in rec.columns[0].unresolved_reasons


def test_subqueries_aggregates_calculated_and_window_expressions():
    rep = analyze_query_lineage(
        """
        SELECT
            sub.email_masked,
            COUNT(*) AS row_cnt,
            CASE WHEN sub.amount > 100 THEN sub.email_masked ELSE sub.city END AS cond_out,
            ROW_NUMBER() OVER (PARTITION BY sub.city ORDER BY sub.amount) AS rn
        FROM (
            SELECT c.email AS email_masked, c.city, o.amount
            FROM customers c
            JOIN orders o ON o.customer_id = c.id
        ) sub
        GROUP BY sub.email_masked, sub.city, sub.amount
        """,
        SCHEMA,
    )
    assert rep.has_subqueries and rep.has_aggregates and not rep.has_unresolved
    assert rep.columns[1].tracks_row_cardinality and rep.columns[1].is_aggregate
    assert not rep.columns[1].safe_for_external_release
    assert rep.columns[2].is_calculated and not rep.columns[2].is_direct
    assert SourceColumnRef("customers", "email") in rep.columns[2].source_columns
    assert SourceColumnRef("orders", "amount") in rep.columns[2].source_columns
    assert SourceColumnRef("customers", "city") in rep.columns[2].source_columns
    assert rep.columns[3].is_window and rep.columns[3].tracks_row_cardinality


def test_correlated_scalar_subquery_and_set_operations():
    scalar = analyze_query_lineage(
        "SELECT c.id, (SELECT MAX(o.amount) FROM orders o WHERE o.customer_id = c.id) AS max_amt FROM customers c",
        SCHEMA,
    )
    assert scalar.has_subqueries and not scalar.has_unresolved
    assert scalar.columns[1].source_columns == (SourceColumnRef("orders", "amount"),)

    union_rep = analyze_query_lineage(
        "SELECT email AS contact FROM customers UNION SELECT status FROM orders",
        SCHEMA,
    )
    assert union_rep.has_set_operations and not union_rep.has_unresolved
    assert union_rep.columns[0].source_columns == (
        SourceColumnRef("customers", "email"),
        SourceColumnRef("orders", "status"),
    )

    bad_union = analyze_query_lineage("SELECT id, email FROM customers UNION SELECT id FROM orders", SCHEMA)
    assert bad_union.has_unresolved
    assert any("set_op_arity_mismatch" in r for r in bad_union.columns[0].unresolved_reasons)


def test_unknown_table_column_and_invalid_statements_fail_closed():
    unk = analyze_query_lineage("SELECT mystery_col FROM ghost_table", SCHEMA)
    assert unk.has_unresolved and unk.columns[0].unresolved

    dml = analyze_query_lineage("DELETE FROM customers WHERE id = 1", SCHEMA)
    assert dml.has_unresolved and dml.parse_error is not None

    multi = analyze_query_lineage("SELECT id FROM customers; SELECT id FROM orders", SCHEMA)
    assert multi.has_unresolved and multi.parse_error == "multiple_statements_not_allowed"

    bad = analyze_query_lineage("SELECT FROM WHERE", SCHEMA)
    assert bad.has_unresolved and bad.parse_error == "sql_parse_error"


def test_federation_lineage_and_sensitivity_propagation():
    left = analyze_query_lineage(
        "SELECT id AS customer_id, email FROM customers", SCHEMA, source_id="src-pg-1"
    )
    right = analyze_query_lineage(
        "SELECT customer_id, SUM(amount) AS total_amount FROM orders GROUP BY customer_id",
        SCHEMA,
        source_id="src-sqlite-2",
    )
    fed = analyze_federation_lineage(
        {
            "left_key": "customer_id",
            "right_key": "customer_id",
            "output_columns": [
                {"side": "left", "column": "email", "alias": "contact"},
                {"side": "right", "column": "total_amount", "alias": "metric"},
                {"side": "right", "column": "nonexistent", "alias": "bad_col"},
            ],
        },
        left,
        right,
    )
    assert fed.has_joins and fed.has_unresolved
    assert fed.columns[0].source_columns == (SourceColumnRef("customers", "email", "src-pg-1"),)
    assert fed.columns[1].source_columns == (SourceColumnRef("orders", "amount", "src-sqlite-2"),)
    assert fed.columns[2].unresolved

    # Sensitivity annotation propagates PII & flags unresolved conservatively; never safe=True.
    classification = classify_schema(SCHEMA)
    notes = annotate_lineage_sensitivity(fed, classification)
    assert notes[0].inherited_category == "PII"
    assert notes[0].safe_for_external_release is False
    assert notes[1].safe_for_external_release is False
    assert "lineage:aggregate_never_auto_safe" in notes[1].reasons
    assert notes[2].inherited_category == "UNKNOWN_UNRESOLVED"
    assert notes[2].suggested_action == "RESTRICT"
