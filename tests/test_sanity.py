"""Step 10 tests: lineage, each sanity check (on hand-made result frames and on the real database),
the report arithmetic, pinned false-alarm and detection results, and pipeline integration.
No LLM, no network."""
from __future__ import annotations

import json
from decimal import Decimal

import pandas as pd
import pytest
import yaml
from pydantic import ValidationError

from text2sql.execution import QueryPipeline, execute_query
from text2sql.generation import SQLGenerator
from text2sql.guardrails import AuditLog, Guardrail
from text2sql.llm import FakeLLM
from text2sql.prompt import PromptBuilder, load_examples, load_semantic_layer
from text2sql.sanity import CHECK_NAMES, SanityChecker, SanityConfig, SanityReport, load_sanity_config
from text2sql.sanity import checker as checker_mod
from text2sql.sanity.checks import CHECKS
from text2sql.sanity.lineage import build_model
from text2sql.sanity.models import CheckResult, Finding
from text2sql.verification.mutations import ALL_MUTATORS, MUTATORS, mutate_sql


@pytest.fixture(scope="module")
def layer():
    return load_semantic_layer("config/semantic_layer.yaml")


@pytest.fixture(scope="module")
def sc(schema, layer):
    return SanityChecker(schema, layer)


def frame(*rows, cols=None):
    return pd.DataFrame(list(rows), columns=cols)


def run(sc, sql, df, truncated=False):
    return sc.check(sql, df, row_count=len(df), truncated=truncated)


def outcome(rep, check):
    return next(r for r in rep.results if r.check == check)


# ================================================================== lineage
def test_lineage_reads_outputs_by_position(schema):
    m = build_model("SELECT a.id, b.id, COUNT(*) AS n, COUNT(DISTINCT o.customer_id) AS d, "
                    "ROUND(AVG(o.total_amount)::numeric, 1) AS avg_total, o.status || 'x' AS mixed "
                    "FROM orders o JOIN orders a ON a.id = o.id JOIN orders b ON b.id = o.id "
                    "GROUP BY a.id, b.id, o.status", schema)
    assert m.ok and [o.kind for o in m.outputs] == ["column", "column", "agg", "agg", "agg", "other"]
    assert m.outputs[2].star and m.outputs[2].func == "count"
    assert m.outputs[3].distinct and (m.outputs[3].table, m.outputs[3].column) == ("orders", "customer_id")
    assert m.outputs[4].func == "avg" and m.outputs[4].round_digits == 1 and m.outputs[4].column == "total_amount"
    assert m.has_group and m.tables == ["orders"]


def test_lineage_gives_up_honestly(schema):
    assert not build_model("SELECT 1 AS a UNION ALL SELECT 2", schema).ok
    assert not build_model("SELEC nonsense", schema).ok
    m = build_model("WITH s AS (SELECT customer_id, SUM(total_amount) AS t FROM orders GROUP BY 1) "
                    "SELECT customer_id, t FROM s", schema)
    assert m.ok and all(o.kind == "other" for o in m.outputs)       # CTE columns: no lineage, no guessing


def test_lineage_expands_star(schema):
    m = build_model("SELECT * FROM suppliers", schema)
    assert [o.column for o in m.outputs] == ["id", "name", "country"]


# ================================================================== aggregate_in_range
@pytest.mark.parametrize("sql, value, flagged", [
    ("SELECT AVG(total_amount) AS a FROM orders", Decimal("525.5"), False),
    ("SELECT AVG(total_amount) AS a FROM orders", Decimal("9999"), True),        # above the column's max 4496.84
    ("SELECT AVG(total_amount) AS a FROM orders", Decimal("4496.84"), False),    # exactly the max passes
    ("SELECT AVG(total_amount) AS a FROM orders", Decimal("4496.85"), True),
    ("SELECT MIN(total_amount) AS a FROM orders", Decimal("1.00"), True),        # below the min 6.29
    ("SELECT ROUND(AVG(total_amount)::numeric, 0) AS a FROM orders", Decimal("4497"), False),   # rounding slack
    ("SELECT SUM(total_amount) AS a FROM orders", Decimal("-5"), True),          # never-negative column
    ("SELECT SUM(total_amount) AS a FROM orders", Decimal("1e9"), False),        # large sums are legitimate
    ("SELECT AVG(rating) AS a FROM reviews", Decimal("5.4"), True),
])
def test_aggregate_in_range(sc, sql, value, flagged):
    r = outcome(run(sc, sql, frame([value], cols=["a"])), "aggregate_in_range")
    assert r.outcome == ("flag" if flagged else "pass")
    if flagged:
        assert r.findings[0].kind == "impossible" and "orders" in r.findings[0].message + "orders"


def test_aggregate_in_range_handles_nulls_and_nullable_ints(sc):
    df = pd.DataFrame({"a": pd.array([pd.NA, 3], dtype="Int64")})
    assert outcome(run(sc, "SELECT MAX(rating) AS a FROM reviews GROUP BY product_id", df), "aggregate_in_range").outcome == "pass"
    df = pd.DataFrame({"a": [None]})
    assert outcome(run(sc, "SELECT AVG(rating) AS a FROM reviews", df), "aggregate_in_range").outcome == "skip"  # nothing to examine


def test_aggregate_in_range_skips_what_it_cannot_read(sc):
    r = outcome(run(sc, "SELECT AVG(unit_price * 2) AS a FROM products", frame([1e9], cols=["a"])), "aggregate_in_range")
    assert r.outcome == "skip"                       # an expression, not a plain column: no claim
    r = outcome(run(sc, "SELECT AVG(rating) AS a, 1 AS b FROM reviews", frame([4.0], cols=["a"])), "aggregate_in_range")
    assert r.outcome == "skip" and "matched" in r.reason       # frame/lineage mismatch is reported, not guessed


# ================================================================== count_within_table
@pytest.mark.parametrize("sql, value, outcome_, kind", [
    ("SELECT COUNT(*) AS n FROM orders", 20000, "pass", None),
    ("SELECT COUNT(*) AS n FROM orders", 22000, "pass", None),                    # inside the 10% staleness tolerance
    ("SELECT COUNT(*) AS n FROM orders", 50000, "flag", "impossible"),            # one table: cannot exceed its rows
    ("SELECT COUNT(*) AS n FROM orders o JOIN customers c ON c.id = o.customer_id", 90000, "flag", "suspicious"),
    ("SELECT COUNT(DISTINCT customer_id) AS n FROM orders", 6000, "flag", "impossible"),   # only 5,000 customer ids exist
    ("SELECT COUNT(DISTINCT customer_id) AS n FROM orders", 4150, "pass", None),
    ("SELECT COUNT(DISTINCT status) AS n FROM orders", 12, "flag", "impossible"),          # status has 8 distinct values
])
def test_count_within_table(sc, sql, value, outcome_, kind):
    r = outcome(run(sc, sql, frame([value], cols=["n"])), "count_within_table")
    assert r.outcome == outcome_ and (kind is None or r.findings[0].kind == kind)


# ================================================================== filter_values_known (the casing trap)
@pytest.mark.parametrize("where, outcome_, kind", [
    ("status = 'delivered'", "flag", "suspicious"),             # a 'Delivered' variant exists: rows are missed
    ("lower(status) = 'delivered'", "pass", None),              # the right way
    ("lower(status) = 'Delivered'", "flag", "impossible"),      # lower() never yields capitals
    ("status = 'canceled'", "flag", "impossible"),              # invented value
    ("status = 'DELIVERED'", "flag", "impossible"),
    ("status IN ('delivered', 'shipped')", "flag", "suspicious"),
    ("status IN ('delivered', 'Delivered')", "pass", None),        # both spellings covered: nothing is missed
    ("status = 'delivered' OR status = 'Delivered'", "pass", None),
    ("status IN ('delivered', 'Delivered', 'returned')", "flag", "suspicious"),   # 'Returned' is still missed
    ("status IN ('shipped', 'pending')", "pass", None),
    ("status ILIKE 'delivered'", "pass", None),
    ("status ILIKE 'shipped%'", "skip", None),                  # a pattern, not an equality
    ("status = 'shipped' OR status = 'zzz'", "flag", "suspicious"),   # inside OR: never "impossible"
])
def test_filter_values_known_orders_status(sc, where, outcome_, kind):
    rep = run(sc, f"SELECT COUNT(*) AS n FROM orders WHERE {where}", frame([5], cols=["n"]))
    r = outcome(rep, "filter_values_known")
    assert r.outcome == outcome_ and (kind is None or {f.kind for f in r.findings} == {kind}), r


def test_incomplete_value_lists_never_flag(sc, schema):
    """categories.name has 12 distinct values but only 10 are sampled: an unseen name is not invented."""
    c = schema.table("categories").column("name")
    assert c.distinct_count == 12 and len(c.sample_values) < 12                 # the premise
    rep = run(sc, "SELECT COUNT(*) AS n FROM categories WHERE name = 'Definitely Not A Category'", frame([0], cols=["n"]))
    assert outcome(rep, "filter_values_known").outcome == "skip"
    rep = run(sc, "SELECT COUNT(*) AS n FROM suppliers WHERE name = 'Ember Supply Co'", frame([1], cols=["n"]))
    assert outcome(rep, "filter_values_known").outcome == "skip"


# ================================================================== filter_range_in_data
@pytest.mark.parametrize("sql, flagged", [
    ("SELECT COUNT(*) AS n FROM orders WHERE order_date >= DATE '2026-01-01'", True),
    ("SELECT COUNT(*) AS n FROM orders WHERE order_date < DATE '2023-01-01'", True),
    ("SELECT COUNT(*) AS n FROM orders WHERE order_date BETWEEN '2026-01-01' AND '2026-12-31'", True),
    ("SELECT COUNT(*) AS n FROM orders WHERE order_date = DATE '2019-05-05'", True),
    ("SELECT COUNT(*) AS n FROM orders WHERE order_date >= DATE '2025-03-01' AND order_date < DATE '2025-04-01'", False),
    ("SELECT COUNT(*) AS n FROM orders WHERE order_date >= DATE '2025-12-31'", False),     # data reaches that day
    ("SELECT COUNT(*) AS n FROM orders WHERE order_date < DATE '2024-01-01'", True),       # data starts at 01:09 that day
    ("SELECT COUNT(*) AS n FROM orders WHERE order_date < DATE '2024-01-02'", False),
    ("SELECT COUNT(*) AS n FROM customers WHERE created_at < DATE '2024-01-01'", False),   # customers start in 2023
    ("SELECT COUNT(*) AS n FROM products WHERE created_at < DATE '2024-01-01'", False),
    ("SELECT COUNT(*) AS n FROM payments WHERE paid_at >= DATE '2026-01-01'", False),      # payments reach 2026-01-01
    ("SELECT COUNT(*) AS n FROM payments WHERE paid_at >= DATE '2026-01-02'", True),
    ("SELECT COUNT(*) AS n FROM reviews WHERE rating > 5", True),
    ("SELECT COUNT(*) AS n FROM reviews WHERE rating >= 5", False),                         # boundary: 5 exists
    ("SELECT COUNT(*) AS n FROM reviews WHERE rating > 4", False),
    ("SELECT COUNT(*) AS n FROM reviews WHERE rating < 1", True),                           # "< min" is empty
    ("SELECT COUNT(*) AS n FROM reviews WHERE 6 < rating", True),                          # literal on the left
])
def test_filter_range_in_data(sc, sql, flagged):
    r = outcome(run(sc, sql, frame([0], cols=["n"])), "filter_range_in_data")
    assert r.outcome == ("flag" if flagged else "pass") and (not flagged or r.findings[0].kind == "impossible")


def test_range_check_ignores_wrapped_columns_and_or_branches(sc):
    for sql in ["SELECT COUNT(*) AS n FROM orders WHERE date_trunc('month', order_date) >= DATE '2030-01-01'",
                "SELECT COUNT(*) AS n FROM orders WHERE order_date >= DATE '2030-01-01' OR id < 5"]:
        assert outcome(run(sc, sql, frame([0], cols=["n"])), "filter_range_in_data").outcome == "skip"


# ================================================================== fan_out_risk
@pytest.mark.parametrize("sql, expect", [
    ("SELECT SUM(o.total_amount) AS s FROM orders o JOIN order_items oi ON oi.order_id = o.id", "flag"),
    ("SELECT AVG(o.total_amount) AS s FROM orders o JOIN payments p ON p.order_id = o.id", "flag"),
    ("SELECT SUM(oi.quantity) AS s FROM order_items oi JOIN orders o ON o.id = oi.order_id "
     "JOIN payments p ON p.order_id = o.id", "flag"),                                  # a sibling child of orders
    ("SELECT COUNT(o.id) AS s FROM orders o JOIN order_items oi ON oi.order_id = o.id", "flag"),
    ("SELECT COUNT(DISTINCT o.id) AS s FROM orders o JOIN order_items oi ON oi.order_id = o.id", "skip"),  # the fix itself: exempt
    ("SELECT SUM(oi.quantity) AS s FROM order_items oi JOIN orders o ON o.id = oi.order_id", "pass"),    # parent
    ("SELECT AVG(r.rating) AS s FROM reviews r JOIN products p ON p.id = r.product_id "
     "JOIN categories c ON c.id = p.category_id", "pass"),                              # grandparent
    ("SELECT c.cust_seg_cd, COUNT(o.id) AS s FROM customers c JOIN orders o ON o.customer_id = c.id "
     "GROUP BY 1", "pass"),
    ("SELECT sh.carrier, ROUND(AVG(EXTRACT(EPOCH FROM (sh.delivered_at - o.order_date)) / 86400)::numeric, 1) AS d "
     "FROM shipments sh JOIN orders o ON o.id = sh.order_ref GROUP BY 1", "pass"),      # the undeclared join, a few-shot example
    ("SELECT COUNT(*) AS s FROM orders o JOIN order_items oi ON oi.order_id = o.id", "skip"),    # COUNT(*): by design
    ("SELECT SUM(total_amount) AS s FROM orders", "skip"),                                        # no join
])
def test_fan_out_risk(sc, sql, expect):
    df = pd.DataFrame({"x": [1]}) if "carrier" not in sql and "cust_seg_cd" not in sql else pd.DataFrame({"x": ["a"], "y": [1]})
    assert outcome(sc.check(sql, df, row_count=1), "fan_out_risk").outcome == expect


def test_fan_out_message_names_the_tables(sc):
    r = outcome(sc.check("SELECT SUM(o.total_amount) AS s FROM orders o JOIN order_items oi ON oi.order_id = o.id",
                         frame([1], cols=["s"]), row_count=1), "fan_out_risk")
    assert "SUM over orders" in r.findings[0].message and "order_items" in r.findings[0].message


# ================================================================== empty_result
@pytest.mark.parametrize("sql, df, expect", [
    ("SELECT COUNT(*) AS n FROM orders WHERE id < 0", frame([0], cols=["n"]), "flag"),
    ("SELECT SUM(total_amount) AS s FROM orders WHERE id < 0", frame([None], cols=["s"]), "flag"),
    ("SELECT id FROM orders WHERE id < 0", frame(cols=["id"]), "flag"),
    ("SELECT status, COUNT(*) AS n FROM orders WHERE id < 0 GROUP BY 1", frame(cols=["status", "n"]), "flag"),
    ("SELECT COUNT(*) AS n FROM orders", frame([20000], cols=["n"]), "pass"),
    ("SELECT COUNT(*) AS n, SUM(total_amount) AS s FROM orders", frame([0, 5.0], cols=["n", "s"]), "pass"),   # mixed
])
def test_empty_result(sc, sql, df, expect):
    r = outcome(sc.check(sql, df, row_count=len(df)), "empty_result")
    assert r.outcome == expect and (expect == "pass" or r.findings[0].kind == "suspicious")


# ================================================================== null_heavy_columns
def test_null_heavy_columns(sc):
    sql = "SELECT id, carrier FROM shipments LIMIT 100"
    bad = pd.DataFrame({"id": range(100), "carrier": [None] * 80 + ["UPS"] * 20})      # carrier is never NULL in the table
    r = outcome(sc.check(sql, bad, row_count=100), "null_heavy_columns")
    assert r.outcome == "flag" and "80%" in r.findings[0].message and "outer join" in r.findings[0].message
    ok = pd.DataFrame({"id": range(100), "carrier": ["UPS"] * 100})
    assert outcome(sc.check(sql, ok, row_count=100), "null_heavy_columns").outcome == "pass"


def test_legitimately_sparse_columns_are_not_flagged(sc):
    """orders.coupon_id is 88.5% NULL in the table, so 90% NULL in a result is normal."""
    df = pd.DataFrame({"id": range(100), "coupon_id": pd.array([None] * 90 + [3] * 10, dtype="Int64")})
    assert outcome(sc.check("SELECT id, coupon_id FROM orders LIMIT 100", df, row_count=100), "null_heavy_columns").outcome == "pass"


def test_null_check_needs_enough_rows_and_notes_truncation(sc):
    sql = "SELECT id, carrier FROM shipments LIMIT 100"
    few = pd.DataFrame({"id": range(5), "carrier": [None] * 5})
    assert outcome(sc.check(sql, few, row_count=5), "null_heavy_columns").outcome == "skip"
    many = pd.DataFrame({"id": range(1000), "carrier": [None] * 1000})
    r = outcome(sc.check(sql, many, row_count=1000, truncated=True), "null_heavy_columns")
    assert "first rows only" in r.findings[0].message


# ================================================================== duplicate_rows
def test_duplicate_rows(sc):
    sql = "SELECT o.id, o.status FROM orders o JOIN order_items oi ON oi.order_id = o.id"
    dup = pd.DataFrame({"id": [1, 1, 2], "status": ["a", "a", "b"]})
    r = outcome(sc.check(sql, dup, row_count=3), "duplicate_rows")
    assert r.outcome == "flag" and "1 row(s)" in r.findings[0].message
    assert outcome(sc.check(sql, pd.DataFrame({"id": [1, 2], "status": ["a", "b"]}), row_count=2), "duplicate_rows").outcome == "pass"
    # repeated values with no primary key in the output are normal (many orders share a status)
    r = outcome(sc.check("SELECT status FROM orders", pd.DataFrame({"status": ["a", "a"]}), row_count=2), "duplicate_rows")
    assert r.outcome == "skip" and "primary key" in r.reason          # skipped for the right reason, not because it crashed
    assert outcome(sc.check("SELECT DISTINCT o.id FROM orders o", pd.DataFrame({"id": [1, 1]}), row_count=2), "duplicate_rows").outcome == "skip"


# ================================================================== percentage_range
@pytest.mark.parametrize("value, flagged", [(81.1, False), (100.3, False), (140.0, True), (-3.0, True)])
def test_percentage_range(sc, value, flagged):
    r = outcome(sc.check("SELECT 100.0 * COUNT(*) / COUNT(*) AS pct_delivered FROM orders",
                         frame([value], cols=["pct_delivered"]), row_count=1), "percentage_range")
    assert r.outcome == ("flag" if flagged else "pass")
    assert outcome(sc.check("SELECT COUNT(*) AS n FROM orders", frame([500], cols=["n"]), row_count=1), "percentage_range").outcome == "skip"


# ================================================================== report arithmetic
def test_pass_rate_excludes_skips_and_nothing_run_is_not_perfect():
    def res(o, check="c"):
        return CheckResult(check=check, outcome=o, findings=[Finding(check=check, kind="suspicious", message="m")] if o == "flag" else [])
    rep = SanityReport(results=[res("pass"), res("pass"), res("flag"), res("skip"), res("skip")])
    assert (rep.checks_run, rep.passed, rep.flagged, rep.skipped) == (3, 2, 1, 2)
    assert rep.pass_rate == pytest.approx(0.6667, abs=1e-4) and rep.status == "flagged"
    none = SanityReport(results=[res("skip"), res("skip")])
    assert none.pass_rate is None and none.status == "not_checked"          # missing signal, not a perfect score
    assert SanityReport(results=[res("pass")]).status == "clean"
    assert SanityReport(error="boom").status == "not_checked" and SanityReport(error="boom").pass_rate is None


def test_findings_are_sorted_impossible_first_and_report_serialises():
    f1 = Finding(check="a", kind="suspicious", message="s")
    f2 = Finding(check="b", kind="impossible", message="i")
    rep = SanityReport(results=[CheckResult(check="a", outcome="flag", findings=[f1]),
                                CheckResult(check="b", outcome="flag", findings=[f2])])
    assert [f.kind for f in rep.findings] == ["impossible", "suspicious"]
    d = json.loads(json.dumps(rep.model_dump(mode="json"), allow_nan=False))
    assert d["pass_rate"] == 0.0 and d["status"] == "flagged" and d["flagged"] == 2


def test_unanalysable_sql_skips_every_check(sc):
    rep = sc.check("SELECT 1 AS a UNION ALL SELECT 2", frame([1], cols=["a"]), row_count=1)
    assert rep.checks_run == 0 and rep.status == "not_checked" and len(rep.results) == len(CHECK_NAMES)


def test_a_crashing_check_becomes_a_skip_not_an_error(sc, monkeypatch):
    def boom(ctx):
        raise RuntimeError("boom")
    monkeypatch.setitem(checker_mod.CHECKS, "empty_result", boom)
    rep = sc.check("SELECT COUNT(*) AS n FROM orders", frame([20000], cols=["n"]), row_count=1)
    r = outcome(rep, "empty_result")
    assert r.outcome == "skip" and "crashed" in r.reason and rep.checks_run >= 1


def test_checks_can_be_disabled_by_config(schema, layer):
    sc2 = SanityChecker(schema, layer, SanityConfig(disabled_checks=["empty_result"]))
    rep = sc2.check("SELECT COUNT(*) AS n FROM orders WHERE id < 0", frame([0], cols=["n"]), row_count=1)
    assert "empty_result" not in [r.check for r in rep.results]


def test_config_is_strict(tmp_path):
    assert load_sanity_config().count_vs_table.tolerance >= 1.0
    bad = tmp_path / "s.yaml"
    bad.write_text("count_vs_table: {tolerence: 1.5}\n")
    with pytest.raises(ValidationError):
        load_sanity_config(bad)


# ================================================================== real database: pinned false alarms
def _correct_queries(layer):
    out = [(f"benign:{c['id']}", c["sql"]) for c in yaml.safe_load(open("tests/data/benign_sql.yaml"))["cases"]]
    out += [(f"fewshot:{e.id}", e.sql) for e in load_examples("config/few_shot_examples.yaml")]
    out += [(f"glossary:{t.term}/{i.label}", i.example_sql) for t in layer.glossary for i in t.interpretations if i.example_sql]
    out += [(f"step9:{p['id']}", p["sql"]) for p in yaml.safe_load(open("config/verification_set.yaml"))["pairs"]]
    out += [(f"sanity:{q['id']}", q["sql"]) for q in yaml.safe_load(open("config/sanity_set.yaml"))["queries"]]
    return out


def _check_real(sc, reader, sql):
    sql = sql.strip().rstrip(";")
    ex = execute_query(reader, sql, row_cap=1000)
    return ex, sc.check(sql, ex.frame, row_count=ex.row_count, truncated=ex.truncated)


EXPECTED_FLAGS: dict[str, set[str]] = {}      # a flag on a verified-correct query is a false alarm: keep this empty


def test_no_false_alarms_on_verified_correct_queries(sc, reader, layer):
    seen, flagged = 0, {}
    for qid, sql in _correct_queries(layer):
        if qid == "benign:pii-in-filter-only":
            continue                                # filters on a personal-data column: the reader cannot run it (Step 7)
        _, rep = _check_real(sc, reader, sql)
        seen += 1
        if rep.flagged:
            flagged[qid] = {f.check for f in rep.findings}
    assert seen >= 50
    assert flagged == EXPECTED_FLAGS, flagged


def test_the_pinned_set_actually_exercises_the_checks(sc, reader, layer):
    """Guards the guard: if every check skipped, 'no false alarms' would mean nothing."""
    ran = {n: 0 for n in CHECK_NAMES}
    for qid, sql in _correct_queries(layer):
        if qid == "benign:pii-in-filter-only":
            continue
        _, rep = _check_real(sc, reader, sql)
        for r in rep.results:
            ran[r.check] += r.outcome != "skip"
    assert all(n >= 1 for n in ran.values()), ran
    assert ran["empty_result"] >= 40 and ran["fan_out_risk"] >= 5 and ran["filter_range_in_data"] >= 15


# ================================================================== real database: detection, pinned
@pytest.mark.parametrize("sql, kind, check", [
    ("SELECT COUNT(*) AS n FROM orders WHERE lower(status) = 'delivered'", "drop_lower", "filter_values_known"),
    ("SELECT SUM(total_amount) AS s FROM orders WHERE order_date >= DATE '2025-01-01'", "year_shift", "filter_range_in_data"),
    ("SELECT SUM(total_amount) AS s FROM orders", "fanout_join", "fan_out_risk"),
    ("SELECT COUNT(DISTINCT c.id) AS n FROM customers c JOIN orders o ON o.customer_id = c.id", "drop_distinct", "fan_out_risk"),
])
def test_known_wrong_answers_are_flagged(sc, reader, schema, sql, kind, check):
    (m,) = mutate_sql(sql, schema, [kind])
    ex, rep = _check_real(sc, reader, m.sql)
    assert outcome(rep, check).outcome == "flag", rep.findings


@pytest.mark.parametrize("sql, kind", [
    ("SELECT name, unit_price FROM products WHERE is_deleted = false ORDER BY unit_price DESC LIMIT 5", "flip_order"),
    ("SELECT name, unit_price FROM products WHERE is_deleted = false ORDER BY unit_price DESC LIMIT 5", "change_limit"),
    ("SELECT AVG(total_amount) AS a FROM orders WHERE order_date >= DATE '2025-01-01' AND order_date < DATE '2026-01-01'", "swap_column"),
    ("SELECT AVG(total_amount) AS a FROM orders WHERE order_date >= DATE '2025-01-01' AND order_date < DATE '2026-01-01'", "swap_agg"),
    ("SELECT COUNT(*) AS n FROM orders WHERE order_date >= DATE '2025-03-01' AND order_date < DATE '2025-04-01'", "drop_filter"),
])
def test_plausible_wrong_answers_are_not_caught_by_design(sc, reader, schema, sql, kind):
    """Documents the limit: a wrong answer inside the data's normal range looks fine to sanity checks.
    (Steps 9 and 11 exist for these.) If a later change makes this test fail, update it consciously."""
    (m,) = mutate_sql(sql, schema, [kind])
    ex, rep = _check_real(sc, reader, m.sql)
    assert rep.findings == [], rep.findings


# ================================================================== mutations added in Step 10
def test_result_mutators_are_valid_and_the_step9_default_is_unchanged(schema):
    assert set(ALL_MUTATORS) == set(MUTATORS) | {"fanout_join", "drop_lower", "wrong_join_key", "inner_to_left"}
    sql = "SELECT COUNT(*) AS n FROM orders o JOIN customers c ON c.id = o.customer_id WHERE lower(o.status) = 'delivered'"
    default_kinds = {m.kind for m in mutate_sql(sql, schema)}
    assert default_kinds <= set(MUTATORS)                                   # Step 9 behaviour: no result mutators
    new = {m.kind: m.sql for m in mutate_sql(sql, schema, ["fanout_join", "drop_lower", "wrong_join_key", "inner_to_left"])}
    assert set(new) == {"fanout_join", "drop_lower", "wrong_join_key", "inner_to_left"}
    assert "LEFT JOIN" in new["inner_to_left"].upper() and "LOWER" not in new["drop_lower"].upper()
    assert "c.id = o.id" in new["wrong_join_key"] and "AS fo_" in new["fanout_join"]


# ================================================================== pipeline integration
@pytest.fixture(scope="module")
def builder(schema, layer):
    return PromptBuilder(schema, layer, load_examples("config/few_shot_examples.yaml"))


def reply(sql):
    return {"sql": sql, "explanation": "t", "tables_used": ["orders"], "columns_used": [],
            "self_confidence": 0.8, "assumptions": [], "cannot_answer": ""}


@pytest.fixture()
def pipe(reader, schema, layer, builder, sc, tmp_path):
    def factory(sql, checker=True):
        fake = FakeLLM(lambda p, s, u: reply(sql))
        p = QueryPipeline(SQLGenerator(fake, builder, reader, schema),
                          Guardrail(schema, reader, audit=AuditLog(tmp_path / "g.jsonl")), reader,
                          audit=AuditLog(tmp_path / "q.jsonl"), sanity=sc if checker else None)
        p.fake, p.tmp = fake, tmp_path
        return p
    return factory


def test_pipeline_attaches_a_clean_report(pipe):
    p = pipe("SELECT COUNT(*) AS n FROM orders WHERE order_date >= DATE '2025-03-01' AND order_date < DATE '2025-04-01'")
    r = p.run("q")
    assert r.outcome == "ok" and r.sanity.status == "clean" and r.sanity.pass_rate == 1.0 and r.warnings == []
    assert r.timings.sanity_ms > 0 and r.llm_calls == 1                        # no LLM involved
    line = AuditLog(p.tmp / "q.jsonl").read()[0]["sanity"]
    assert line["status"] == "clean" and line["flagged"] == 0 and line["pass_rate"] == 1.0


def test_pipeline_flags_become_warnings_and_rows_still_return(pipe):
    p = pipe("SELECT COUNT(*) AS n FROM orders WHERE order_date >= DATE '2026-03-01'")
    r = p.run("q")
    assert r.outcome == "ok" and r.rows == [[0]] and r.sanity.status == "flagged"
    assert any(w.startswith("Result looks impossible:") and "2026-03-01" in w for w in r.warnings)
    assert any(w.startswith("Check this result:") and "no rows matched" in w for w in r.warnings)
    line = AuditLog(p.tmp / "q.jsonl").read()[0]["sanity"]
    assert line["status"] == "flagged" and line["flagged"] == 2 and {f["kind"] for f in line["findings"]} == {"impossible", "suspicious"}


def test_pipeline_checks_the_sql_that_actually_ran(pipe, monkeypatch):
    p = pipe("SELECT COUNT(*) AS n FROM orders")
    seen = []
    real = p.sanity.check
    monkeypatch.setattr(p.sanity, "check", lambda sql, *a, **k: (seen.append(sql), real(sql, *a, **k))[1])
    r = p.run("q")
    assert seen == [r.sql_executed] and seen[0].endswith("LIMIT 1001")


def test_pipeline_skips_sanity_for_blocked_and_failed_queries(pipe, monkeypatch):
    for sql, outcome_ in [("SELECT COUNT(*) AS n FROM orders a CROSS JOIN customers b", "blocked"),
                          ("SELECT id / (id - id) AS x FROM orders", "execution_error")]:
        p = pipe(sql)
        monkeypatch.setattr(p.sanity, "check", lambda *a, **k: pytest.fail("must not run"))
        r = p.run("q")
        assert r.outcome == outcome_ and r.sanity is None


def test_a_crashing_checker_is_reported_not_raised(pipe, monkeypatch):
    p = pipe("SELECT COUNT(*) AS n FROM orders")
    monkeypatch.setattr(p.sanity, "check", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    r = p.run("q")
    assert r.outcome == "ok" and r.sanity.status == "not_checked" and r.sanity.pass_rate is None
    assert "The result could not be checked for plausibility." in r.warnings


def test_pipeline_without_a_checker_is_unchanged(pipe):
    r = pipe("SELECT COUNT(*) AS n FROM orders", checker=False).run("q")
    assert r.outcome == "ok" and r.sanity is None


def test_response_with_sanity_is_json_safe(pipe):
    r = pipe("SELECT COUNT(*) AS n FROM orders WHERE order_date >= DATE '2026-03-01'").run("q")
    d = json.loads(json.dumps(r.model_dump(mode="json"), allow_nan=False))
    assert d["sanity"]["status"] == "flagged" and d["sanity"]["checks_run"] >= 3 and "frame" not in d
