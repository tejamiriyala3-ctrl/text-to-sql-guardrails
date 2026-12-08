"""Step 1 tests: the schema extractor against the real, seeded Postgres database.

Prerequisites (tests FAIL loudly, not skip, if these are missing):
    docker compose up -d --wait
    python db/seed.py
"""
from __future__ import annotations

import dataclasses
import json
from decimal import Decimal

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from text2sql.config import ExtractorConfig
from text2sql.schema import extract_schema, load_schema, readonly_connection, save_schema

EXPECTED_TABLES = {
    "addresses", "categories", "coupons", "customers", "inventory_movements", "order_items",
    "orders", "payments", "products", "refunds", "reviews", "shipments", "suppliers",
}

# (table, columns, referenced table, referenced columns): the DECLARED foreign keys in db/schema.sql
EXPECTED_FKS = {
    ("addresses", ("customer_id",), "customers", ("id",)),
    ("categories", ("parent_id",), "categories", ("id",)),
    ("inventory_movements", ("product_id",), "products", ("id",)),
    ("order_items", ("order_id",), "orders", ("id",)),
    ("order_items", ("product_id",), "products", ("id",)),
    ("orders", ("coupon_id",), "coupons", ("id",)),
    ("orders", ("customer_id",), "customers", ("id",)),
    ("payments", ("order_id",), "orders", ("id",)),
    ("products", ("category_id",), "categories", ("id",)),
    ("products", ("supplier_id",), "suppliers", ("id",)),
    ("refunds", ("order_id",), "orders", ("id",)),
    ("reviews", ("customer_id",), "customers", ("id",)),
    ("reviews", ("product_id",), "products", ("id",)),
}


# `engine` and `schema` fixtures live in tests/conftest.py (moved there in Step 2).


def scalar(engine, sql: str):
    with engine.connect() as conn:
        return conn.execute(text(sql)).scalar()


# ------------------------------------------------------------------ structure
def test_tables_match_information_schema(engine, schema):
    """Independent check: compare against a direct catalog query, not our own code."""
    with engine.connect() as conn:
        rows = conn.execute(text(
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_schema = 'public' AND table_type = 'BASE TABLE'"
        )).scalars().all()
    assert {t.name for t in schema.tables} == set(rows) == EXPECTED_TABLES


def test_column_counts_match_information_schema(engine, schema):
    with engine.connect() as conn:
        rows = dict(conn.execute(text(
            "SELECT table_name, count(*) FROM information_schema.columns "
            "WHERE table_schema = 'public' GROUP BY table_name"
        )).all())
    for t in schema.tables:
        assert len(t.columns) == rows[t.name], t.name


def test_declared_foreign_keys_are_exact(schema):
    found = {
        (t.name, tuple(fk.columns), fk.ref_table, tuple(fk.ref_columns))
        for t in schema.tables for fk in t.foreign_keys
    }
    assert found == EXPECTED_FKS


def test_undeclared_foreign_key_is_not_detected(schema):
    """KNOWN LIMITATION, asserted on purpose: shipments.order_ref -> orders.id has no
    constraint, so reflection cannot see it. If this ever fails, someone added inference
    or a constraint, and the docs must change."""
    shipments = schema.table("shipments")
    assert shipments.foreign_keys == []
    assert shipments.column("order_ref").comment is None


def test_primary_keys_and_comments(schema):
    for t in schema.tables:
        assert t.primary_key == ["id"], t.name
        assert t.column("id").is_primary_key
    assert "A1 = VIP" in schema.table("customers").column("cust_seg_cd").comment
    assert schema.table("orders").comment.startswith("One row per customer order")
    # No table or column description defines "revenue" (intentional ambiguity for Step 4).
    blob = json.dumps(schema.model_dump()).lower()
    assert "revenue" not in blob


def test_types_are_rendered_and_classified(schema):
    orders = schema.table("orders")
    assert orders.column("total_amount").type == "NUMERIC(12, 2)"
    assert orders.column("total_amount").kind == "numeric"
    assert orders.column("order_date").kind == "temporal"
    assert orders.column("status").kind == "text"
    assert schema.table("products").column("is_deleted").kind == "boolean"


# ------------------------------------------------------------------ profiling
def test_categorical_columns_have_samples(schema):
    status = schema.table("orders").column("status")
    # TRAP check: both casings are visible, so the LLM can pick the right literal.
    assert {"delivered", "Delivered"} <= set(status.sample_values)
    assert set(schema.table("customers").column("cust_seg_cd").sample_values) == {"A1", "B2", "C3", "D4"}
    assert set(schema.table("products").column("is_deleted").sample_values) == {"true", "false"}


def test_high_cardinality_columns_have_no_samples(schema):
    assert schema.table("products").column("sku").sample_values is None
    assert schema.table("products").column("name").sample_values is None  # ~100 distinct names
    assert schema.table("shipments").column("tracking_no").sample_values is None


def test_sensitive_columns_have_no_samples_or_ranges(schema, tmp_path):
    for table, col in [("customers", "name"), ("customers", "email"), ("customers", "phone"),
                       ("addresses", "street"), ("reviews", "review_text")]:
        c = schema.table(table).column(col)
        assert c.sensitive, f"{table}.{col}"
        assert c.sample_values is None and c.min_value is None and c.max_value is None
        assert c.null_fraction is not None  # null fraction is safe and still collected
    # End-to-end leak check on the serialised file: no email address anywhere.
    path = save_schema(schema, tmp_path / "schema.json")
    raw = path.read_text()
    assert "@example.com" not in raw
    assert "555-" not in raw  # phone numbers


def test_sensitivity_rules_are_what_block_sampling(engine):
    """Negative control. Most PII columns are high-cardinality, so they would not be
    sampled anyway and the test above could pass with the rules deleted. review_text has
    only ~11 distinct values: with all rules switched off it WOULD be sampled. So the
    rules, not luck, are what keep it out."""
    never = __import__("re").compile(r"(?!x)x")  # a regex that matches nothing
    no_rules = dataclasses.replace(
        ExtractorConfig(), pii_columns=frozenset(), pii_name_pattern=never,
        free_text_name_pattern=never,
    )
    leaky = extract_schema(engine, no_rules).table("reviews").column("review_text")
    assert leaky.sensitive is False and leaky.sample_values  # would have leaked
    safe = extract_schema(engine).table("reviews").column("review_text")
    assert safe.sensitive is True and safe.sample_values is None


def test_min_max_match_direct_queries(engine, schema):
    orders = schema.table("orders")
    lo = scalar(engine, "SELECT min(order_date) FROM orders")
    hi = scalar(engine, "SELECT max(order_date) FROM orders")
    assert orders.column("order_date").min_value == lo.isoformat()
    assert orders.column("order_date").max_value == hi.isoformat()
    top = scalar(engine, "SELECT max(total_amount) FROM orders")
    assert Decimal(orders.column("total_amount").max_value) == top
    # The data window is a documented trap: nothing outside 2024..2025.
    assert lo.year == 2024 and hi.year == 2025


def test_null_fraction_matches_direct_queries(engine, schema):
    for table, col in [("orders", "coupon_id"), ("shipments", "delivered_at"),
                       ("reviews", "review_text"), ("customers", "phone")]:
        expected = scalar(engine, f"SELECT 1 - count({col})::numeric / count(*) FROM {table}")
        got = schema.table(table).column(col).null_fraction
        assert got == pytest.approx(float(expected), abs=1e-5), f"{table}.{col}"
    # And the NOT NULL column really has none.
    assert schema.table("orders").column("customer_id").null_fraction == 0.0


def test_row_estimate_is_close_after_analyze(engine, schema):
    actual = scalar(engine, "SELECT count(*) FROM orders")
    est = schema.table("orders").row_estimate
    assert est is not None and abs(est - actual) / actual < 0.1


def test_large_tables_are_skipped_when_over_the_profile_limit(engine):
    cfg = dataclasses.replace(ExtractorConfig(), max_profile_rows=100)
    small = extract_schema(engine, cfg)
    orders = small.table("orders")
    assert orders.profiled is False
    assert all(c.null_fraction is None and c.min_value is None for c in orders.columns)
    assert orders.row_estimate and orders.row_estimate > 100
    suppliers = small.table("suppliers")  # 12 rows: still profiled
    assert suppliers.profiled is True
    assert suppliers.column("country").sample_values


# ------------------------------------------------------------------ fingerprint / store
def test_fingerprint_is_stable_across_runs(engine, schema):
    again = extract_schema(engine)
    assert again.structure_fingerprint == schema.structure_fingerprint
    # Everything except the timestamp is identical, i.e. output is deterministic.
    a, b = again.model_dump(), schema.model_dump()
    a.pop("extracted_at"), b.pop("extracted_at")
    assert a == b


def test_fingerprint_changes_when_the_schema_changes(engine, schema):
    try:
        with engine.begin() as conn:
            conn.execute(text("CREATE TABLE scratch_fp (id integer PRIMARY KEY)"))
        with_table = extract_schema(engine).structure_fingerprint
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE scratch_fp ADD COLUMN extra text"))
        with_column = extract_schema(engine).structure_fingerprint
    finally:
        with engine.begin() as conn:
            conn.execute(text("DROP TABLE IF EXISTS scratch_fp"))
    after = extract_schema(engine).structure_fingerprint
    assert len({schema.structure_fingerprint, with_table, with_column}) == 3
    assert after == schema.structure_fingerprint  # back to the original once the scratch table is gone


def test_fingerprint_ignores_data_changes(engine, schema):
    """Profiles change with data, but a data-only change is not a migration."""
    original = scalar(engine, "SELECT country FROM suppliers WHERE id = 1")
    try:
        with engine.begin() as conn:  # a real, committed data change
            conn.execute(text("UPDATE suppliers SET country = 'Atlantis' WHERE id = 1"))
        changed = extract_schema(engine)
    finally:
        with engine.begin() as conn:
            conn.execute(text("UPDATE suppliers SET country = :c WHERE id = 1"), {"c": original})
    # The profile saw the new value...
    assert "Atlantis" in changed.table("suppliers").column("country").sample_values
    # ...but the structure fingerprint did not move.
    assert changed.structure_fingerprint == schema.structure_fingerprint
    assert "Atlantis" not in extract_schema(engine).table("suppliers").column("country").sample_values


def test_store_round_trip_and_tamper_detection(schema, tmp_path):
    path = save_schema(schema, tmp_path / "schema.json")
    assert load_schema(path) == schema

    data = json.loads(path.read_text())
    data["tables"][0]["columns"][0]["name"] = "hacked"
    path.write_text(json.dumps(data))
    with pytest.raises(ValueError, match="fingerprint mismatch"):
        load_schema(path)


# ------------------------------------------------------------------ safety
def test_extraction_connection_is_read_only(engine):
    """The connection the extractor uses must refuse writes at the database level."""
    with pytest.raises(DBAPIError, match="read-only"):
        with readonly_connection(engine) as conn:
            conn.execute(text("INSERT INTO suppliers (name, country) VALUES ('x', 'y')"))
    assert scalar(engine, "SELECT count(*) FROM suppliers WHERE name = 'x'") == 0
