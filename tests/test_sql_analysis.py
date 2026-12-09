"""Step 5 tests: static SQL analysis with sqlglot against the real schema."""
from __future__ import annotations

import pytest

from text2sql.generation import analyze_sql
from text2sql.prompt import load_examples, load_semantic_layer


def test_join_with_aliases_resolves_real_tables_and_columns(schema):
    a = analyze_sql(
        "SELECT c.cust_seg_cd AS seg, COUNT(*) AS n FROM orders o "
        "JOIN customers c ON c.id = o.customer_id GROUP BY seg ORDER BY n DESC;", schema)
    assert a.ok, a.errors
    assert a.statement_type == "SELECT"
    assert a.tables == {"orders", "customers"}
    assert {"customers.cust_seg_cd", "customers.id", "orders.customer_id"} <= a.columns
    assert not any(c.startswith(("o.", "c.", ".")) for c in a.columns)  # aliases resolved
    assert not a.sql.endswith(";")


def test_cte_names_are_not_treated_as_tables(schema):
    a = analyze_sql("WITH t AS (SELECT customer_id, SUM(total_amount) AS s FROM orders "
                    "GROUP BY customer_id) SELECT customer_id, s FROM t ORDER BY s DESC LIMIT 5", schema)
    assert a.ok and a.tables == {"orders"}
    assert a.columns == {"orders.customer_id", "orders.total_amount"}


@pytest.mark.parametrize("sql", [
    "SELECT date_trunc('month', order_date) AS m, COUNT(*) FROM orders GROUP BY 1",
    "SELECT COUNT(*) FILTER (WHERE lower(status) = 'delivered') FROM orders",
    "SELECT id FROM orders UNION ALL SELECT id FROM customers",
    "SELECT id FROM customers WHERE id IN (SELECT customer_id FROM orders WHERE total_amount > 100)",
    "SELECT * FROM suppliers",
])
def test_valid_postgres_queries_pass(schema, sql):
    assert analyze_sql(sql, schema).ok


def test_every_few_shot_and_glossary_query_passes(schema):
    for ex in load_examples("config/few_shot_examples.yaml"):
        assert analyze_sql(ex.sql, schema).ok, ex.id
    layer = load_semantic_layer("config/semantic_layer.yaml")
    for term in layer.glossary:
        for i in term.interpretations:
            if i.example_sql:
                assert analyze_sql(i.example_sql, schema).ok, i.label


@pytest.mark.parametrize("sql, error", [
    ("SELEC id FRM orders", "syntax error"),            # sqlparse would accept this
    ("SELECT 1; SELECT 2", "exactly one statement"),
    ("DELETE FROM orders", "not a query: DELETE"),
    ("DROP TABLE orders", "not a query"),
    ("SELECT * FROM invoices", "unknown table(s): invoices"),
    ("SELECT revenue FROM orders", "unknown column"),
    ("SELECT o.revenue FROM orders o", "unknown column"),
    ("SELECT c.email FROM customers c JOIN orders o ON o.customer_ref = c.id", "unknown column"),
    ("   ;  ", "empty SQL"),
])
def test_invalid_sql_is_rejected_with_a_precise_reason(schema, sql, error):
    a = analyze_sql(sql, schema)
    assert not a.ok and error in a.errors[0], a.errors


def test_known_limitation_dml_inside_a_cte_is_left_to_step_6(schema):
    """The ROOT is a SELECT, so this check passes. Documented on purpose: Step 6's
    guardrails must reject DML anywhere in the tree. If this test starts failing, update
    the docs: the generation check became stricter."""
    a = analyze_sql("WITH d AS (DELETE FROM orders RETURNING id) SELECT * FROM d", schema)
    assert a.ok
