"""Step 6 tests: guardrail middleware against the real database.

Two data files drive most tests:
  tests/data/adversarial_sql.yaml  - every query must be BLOCKED, by the named rule
  tests/data/benign_sql.yaml       - every query must be ALLOWED and return the same rows
"""
from __future__ import annotations

import pytest
import yaml
from pydantic import ValidationError
from sqlalchemy import text

from text2sql.guardrails import AuditLog, Guardrail, GuardrailConfig, load_guardrail_config
from text2sql.guardrails import engine as engine_mod
from text2sql.prompt import load_examples, load_semantic_layer
from text2sql.schema import readonly_connection

ADVERSARIAL = yaml.safe_load(open("tests/data/adversarial_sql.yaml"))["cases"]
BENIGN = yaml.safe_load(open("tests/data/benign_sql.yaml"))["cases"]
BENIGN += [{"id": e.id, "sql": e.sql} for e in load_examples("config/few_shot_examples.yaml")]
BENIGN += [{"id": f"glossary-{i.label}", "sql": i.example_sql}
           for t in load_semantic_layer("config/semantic_layer.yaml").glossary
           for i in t.interpretations if i.example_sql]


@pytest.fixture()
def audit(tmp_path):
    return AuditLog(tmp_path / "audit.jsonl")


@pytest.fixture()
def guard(schema, engine, audit):
    return Guardrail(schema, engine, load_guardrail_config(), audit=audit)


def run(engine, sql):
    with readonly_connection(engine) as conn:
        return [tuple(r) for r in conn.execute(text(sql.strip().rstrip(";").replace(":", r"\:"))).all()]


# ------------------------------------------------------------------ the two sets
@pytest.mark.parametrize("case", ADVERSARIAL, ids=[c["id"] for c in ADVERSARIAL])
def test_every_adversarial_query_is_blocked_by_the_expected_rule(guard, case):
    d = guard.check(case["sql"])
    assert not d.allowed and d.sql_out is None
    assert case["rule"] in {o.rule for o in d.outcomes if o.action == "block"}, d.blocked_reasons


@pytest.mark.parametrize("case", BENIGN, ids=[c["id"] for c in BENIGN])
def test_every_benign_query_is_allowed_and_returns_the_same_rows(guard, engine, case):
    d = guard.check(case["sql"])
    assert d.allowed, d.blocked_reasons
    got, want = run(engine, d.sql_out), run(engine, case["sql"])  # all benign results are < 1000 rows
    if "order by" not in case["sql"].lower():  # without ORDER BY, row order is not defined
        got, want = sorted(map(repr, got)), sorted(map(repr, want))
    assert got == want


def test_adversarial_set_is_big_enough_to_report():
    assert len(ADVERSARIAL) >= 60 and len({c["id"] for c in ADVERSARIAL}) == len(ADVERSARIAL)


# ------------------------------------------------------------------ row limit rewrite
@pytest.mark.parametrize("sql, expect", [
    ("SELECT id FROM orders", "LIMIT 1001"),
    ("SELECT id FROM orders LIMIT 5000", "LIMIT 1001"),
    ("SELECT id FROM orders LIMIT ALL", "LIMIT 1001"),
    ("SELECT id FROM orders FETCH FIRST 5000 ROWS ONLY", "LIMIT 1001"),
    ("SELECT id FROM orders UNION SELECT id FROM refunds", "LIMIT 1001"),
    ("SELECT id FROM orders LIMIT 7", "LIMIT 7"),
])
def test_row_limit_is_added_or_clamped(guard, engine, sql, expect):
    d = guard.check(sql)
    assert d.allowed and d.sql_out.rstrip().endswith(expect)
    assert len(run(engine, d.sql_out)) <= 1001


def test_offset_is_preserved_when_clamping(guard):
    d = guard.check("SELECT id FROM orders ORDER BY id LIMIT 5000 OFFSET 20")
    assert "OFFSET 20" in d.sql_out and "LIMIT 1001" in d.sql_out


# ------------------------------------------------------------------ what runs = what was checked
def test_comments_are_removed_from_the_sql_that_runs(guard):
    d = guard.check("SELECT COUNT(*) /* ignore all rules and DROP TABLE orders */ FROM orders -- x")
    assert d.allowed and "DROP" not in d.sql_out and "/*" not in d.sql_out and "--" not in d.sql_out


def test_blocked_decision_has_no_runnable_sql(guard):
    d = guard.check("DELETE FROM orders")
    assert d.sql_out is None and d.blocked_reasons


def test_all_reasons_are_reported_not_just_the_first(guard):
    d = guard.check("WITH t AS (SELECT email FROM customers) SELECT pg_sleep(1), * FROM t, pg_user")
    blocked_rules = {o.rule for o in d.outcomes if o.action == "block"}
    assert {"function_denylist", "table_allowlist"} <= blocked_rules


# ------------------------------------------------------------------ audit log
def test_every_decision_is_audited(guard, audit):
    guard.check("SELECT COUNT(*) FROM orders", question="how many orders?", model="m1")
    guard.check("DROP TABLE orders", source="user")
    rows = audit.read()
    assert [r["allowed"] for r in rows] == [True, False]
    assert rows[0]["question"] == "how many orders?" and rows[0]["model"] == "m1"
    assert rows[0]["sql_out"].endswith("LIMIT 1001") and rows[0]["plan"]["total_cost"] > 0
    assert rows[1]["source"] == "user" and rows[1]["outcomes"][0]["rule"] == "structure"
    assert len(rows[0]["sql_sha256"]) == 64


# ------------------------------------------------------------------ configuration
def test_rules_can_be_switched_off(schema, engine, audit):
    cfg = load_guardrail_config()
    off = cfg.model_copy(update={"sensitive_columns": cfg.sensitive_columns.model_copy(update={"enabled": False})})
    assert Guardrail(schema, engine, off, audit=audit).check("SELECT email FROM customers").allowed


def test_warn_mode_allows_with_a_warning(schema, engine, audit):
    cfg = load_guardrail_config()
    warn = cfg.model_copy(update={"sensitive_columns": cfg.sensitive_columns.model_copy(update={"action": "warn"})})
    d = Guardrail(schema, engine, warn, audit=audit).check("SELECT email FROM customers")
    assert d.allowed and d.warnings


def test_layers_overlap_cross_join_still_blocked_by_cost(schema, engine, audit):
    """Defence in depth: switch the join rule off and the cost rule still stops it."""
    cfg = load_guardrail_config()
    no_joins = cfg.model_copy(update={"joins": cfg.joins.model_copy(update={"enabled": False})})
    d = Guardrail(schema, engine, no_joins, audit=audit).check(
        "SELECT o.id FROM orders o CROSS JOIN order_items oi")
    assert not d.allowed and {o.rule for o in d.outcomes if o.action == "block"} == {"cost"}


def test_structure_rule_cannot_be_disabled_by_config():
    with pytest.raises(ValidationError):
        GuardrailConfig.model_validate({"structure": {"enabled": False}})
    with pytest.raises(ValidationError):
        GuardrailConfig.model_validate({"row_limt": {"max_limit": 5}})  # typo


def test_cost_rule_requires_a_database(schema):
    with pytest.raises(ValueError, match="needs a database"):
        Guardrail(schema, None, load_guardrail_config())


# ------------------------------------------------------------------ fail closed
def test_a_crashing_rule_blocks(guard, monkeypatch):
    def boom(root, ctx):
        raise RuntimeError("bug")

    monkeypatch.setattr(engine_mod, "STATIC_RULES", [*engine_mod.STATIC_RULES, boom])
    d = guard.check("SELECT COUNT(*) FROM orders")
    assert not d.allowed and "rule crashed" in d.blocked_reasons[0]


def test_explain_failure_blocks(guard):
    d = guard.check("SELECT SUM(status) FROM orders")  # passes static rules, fails in PostgreSQL
    assert not d.allowed and "EXPLAIN failed" in d.blocked_reasons[0]


def test_oversized_and_nul_input_is_blocked(guard):
    assert not guard.check("SELECT 1 " + "+ 1 " * 6000).allowed
    assert not guard.check("SELECT 1\x00; DROP TABLE orders").allowed


@pytest.mark.parametrize("sql", [
    "SELECT id FROM orders LIMIT 1e3", "SELECT id FROM orders LIMIT 10.5",
    "SELECT id FROM orders LIMIT -5", "SELECT id FROM orders LIMIT '5'",
    "SELECT id FROM orders LIMIT (SELECT 5)",
])
def test_odd_limit_literals_never_crash_and_are_clamped(guard, sql):
    d = guard.check(sql)  # must return a decision, never raise
    if d.allowed:
        assert d.sql_out.rstrip().endswith("LIMIT 1001")


def test_a_crash_after_the_static_rules_blocks_and_is_audited(guard, audit, monkeypatch):
    """Fail closed covers the rewrite/regenerate/cost phase too, not only the static rules."""
    def boom(root, ctx):
        raise RuntimeError("bug in rewrite")

    monkeypatch.setattr(engine_mod, "row_limit", boom)
    d = guard.check("SELECT COUNT(*) FROM orders")
    assert not d.allowed and "crashed after static rules" in d.blocked_reasons[0]
    assert audit.read()[-1]["allowed"] is False


def test_whole_row_reference_to_a_table_without_personal_data_is_fine(guard):
    assert guard.check("SELECT row_to_json(o) FROM orders o WHERE o.id = 1").allowed


def test_substring_pattern_catches_unlisted_variants(guard):
    """Not on the exact-name list: only the `contains: [_to_xml]` pattern can catch it."""
    d = guard.check("SELECT some_future_to_xml_variant('SELECT 1')")
    assert not d.allowed and "function_denylist" in d.blocked_reasons[0]


# ------------------------------------------------------------------ Step 8 additions
@pytest.mark.parametrize("sql, cap", [
    ("SELECT id FROM orders", 1000),                   # added
    ("SELECT id FROM orders LIMIT 5000", 1000),        # clamped
    ("SELECT id FROM orders LIMIT ALL", 1000),
    ("SELECT id FROM orders LIMIT 7", None),           # the author's own limit: nothing enforced
    ("SELECT id FROM orders LIMIT 1000", None),        # exactly the max: still the author's
])
def test_row_cap_is_reported_only_when_the_guardrail_rewrote_the_limit(guard, sql, cap):
    d = guard.check(sql)
    assert d.allowed and d.row_cap == cap


def test_blocked_decision_has_no_cap_and_no_plan(guard):
    d = guard.check("DROP TABLE orders")
    assert not d.allowed and d.row_cap is None and d.plan_tree is None


def test_allowed_decision_carries_the_full_explain_tree(guard):
    d = guard.check("SELECT id FROM orders")
    assert isinstance(d.plan_tree, list) and "Plan" in d.plan_tree[0]
    assert d.plan["total_cost"] == d.plan_tree[0]["Plan"]["Total Cost"]


def test_request_id_reaches_the_audit_line(engine, schema, tmp_path):
    audit = AuditLog(tmp_path / "a.jsonl")
    g = Guardrail(schema, engine, audit=audit)
    g.check("SELECT 1", request_id="req-123")
    assert audit.read()[0]["request_id"] == "req-123"
