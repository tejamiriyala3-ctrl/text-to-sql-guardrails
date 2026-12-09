"""Step 5 tests: the SQL generator, with a scripted FakeLLM (no network, no quota)."""
from __future__ import annotations

import pytest

from text2sql.ambiguity import AmbiguityGate
from text2sql.generation import OUTPUT_INSTRUCTIONS, SQLGenerator
from text2sql.llm import FakeLLM, LLMError
from text2sql.prompt import PromptBuilder, PromptConfig, load_examples, load_semantic_layer

GOOD = "SELECT COUNT(*) AS n FROM orders WHERE order_date >= DATE '2025-03-01' AND order_date < DATE '2025-04-01'"
HALLUCINATED = "SELECT SUM(revenue) FROM orders"


@pytest.fixture(scope="module")
def layer():
    return load_semantic_layer("config/semantic_layer.yaml")


@pytest.fixture(scope="module")
def builder(schema, layer):
    return PromptBuilder(schema, layer, load_examples("config/few_shot_examples.yaml"))


def reply(sql="", tables=("orders",), cannot="", conf=0.8, assumptions=()):
    return {"sql": sql, "explanation": "Counts orders.", "tables_used": list(tables),
            "columns_used": [], "self_confidence": conf, "assumptions": list(assumptions),
            "cannot_answer": cannot}


def by_purpose(**replies):
    """Responder that answers per purpose: generate_sql, repair_sql, triage."""
    return lambda purpose, system, user: replies[purpose]


def make(engine, schema, builder, responder, **kw):
    fake = FakeLLM(responder)
    return SQLGenerator(fake, builder, engine, schema, **kw), fake


# ------------------------------------------------------------------ happy path
def test_valid_sql_in_one_call(engine, schema, builder):
    gen, fake = make(engine, schema, builder, by_purpose(generate_sql=reply(GOOD + ";")))
    r = gen.generate("How many orders were placed in March 2025?")
    assert r.status == "ok" and r.llm_calls == 1 and not r.repaired
    assert r.sql == GOOD  # trailing semicolon removed
    assert [(c.name, c.passed) for c in r.checks] == [("syntax_and_schema", True), ("compiles", True)]
    assert r.tables_in_sql == ["orders"] and "orders.order_date" in r.columns_in_sql
    assert r.self_report_mismatch == [] and r.self_confidence == 0.8
    call = fake.calls[0]
    assert OUTPUT_INSTRUCTIONS in call["system"] and "Treat 2025-12-31 as today's date" in call["system"]
    assert "<examples>" in call["user"]  # generation prompt keeps few-shot examples
    assert call["user"].rstrip().endswith("</question>")


def test_self_report_mismatch_is_recorded_not_fatal(engine, schema, builder):
    sql = "SELECT c.cust_seg_cd, COUNT(*) FROM orders o JOIN customers c ON c.id = o.customer_id GROUP BY 1"
    gen, _ = make(engine, schema, builder, by_purpose(generate_sql=reply(sql, tables=["public.orders"])))
    r = gen.generate("Orders per segment")
    assert r.status == "ok" and r.self_report_mismatch == ["customers"]


# ------------------------------------------------------------------ repair loop
def test_hallucinated_column_is_repaired_once(engine, schema, builder):
    gen, fake = make(engine, schema, builder,
                     by_purpose(generate_sql=reply(HALLUCINATED), repair_sql=reply(GOOD)))
    r = gen.generate("What is the total revenue?")
    assert r.status == "ok" and r.repaired and r.llm_calls == 2 and r.sql == GOOD
    repair_prompt = fake.calls[1]["user"]
    assert HALLUCINATED in repair_prompt and "unknown column" in repair_prompt
    assert [c["purpose"] for c in fake.calls] == ["generate_sql", "repair_sql"]


def test_repair_that_still_fails_returns_invalid(engine, schema, builder):
    gen, _ = make(engine, schema, builder,
                  by_purpose(generate_sql=reply(HALLUCINATED), repair_sql=reply("SELECT * FROM invoices")))
    r = gen.generate("q")
    assert r.status == "invalid" and r.llm_calls == 2 and "unknown table" in r.reason


def test_no_repair_when_disabled(engine, schema, builder):
    gen, fake = make(engine, schema, builder, by_purpose(generate_sql=reply(HALLUCINATED)), max_repairs=0)
    assert gen.generate("q").status == "invalid" and len(fake.calls) == 1


@pytest.mark.parametrize("bad", ["DELETE FROM orders", "SELECT 1; DROP TABLE orders", "SELEC 1"])
def test_unsafe_or_broken_sql_never_comes_back_ok(engine, schema, builder, bad):
    gen, _ = make(engine, schema, builder, by_purpose(generate_sql=reply(bad), repair_sql=reply(bad)))
    r = gen.generate("q")
    assert r.status == "invalid" and r.checks[0].passed is False


def test_database_compile_check_catches_what_the_parser_cannot(engine, schema, builder):
    """sqlglot accepts SUM over a text column; PostgreSQL does not."""
    bad = "SELECT SUM(status) FROM orders"
    gen, _ = make(engine, schema, builder, by_purpose(generate_sql=reply(bad), repair_sql=reply(bad)))
    r = gen.generate("q")
    assert r.status == "invalid"
    assert [(c.name, c.passed) for c in r.checks] == [("syntax_and_schema", True), ("compiles", False)]
    assert "sum(text)" in r.checks[1].detail.lower() or "does not exist" in r.checks[1].detail


# ------------------------------------------------------------------ other outcomes
def test_cannot_answer_skips_checks(engine, schema, builder):
    gen, _ = make(engine, schema, builder,
                  by_purpose(generate_sql=reply("", tables=[], cannot="No marketing data.")))
    r = gen.generate("Profit by marketing channel?")
    assert r.status == "cannot_answer" and r.reason == "No marketing data." and r.checks == []


def test_out_of_range_confidence_is_rejected_as_invalid_json(engine, schema, builder):
    gen, _ = make(engine, schema, builder, by_purpose(generate_sql=reply(GOOD, conf=1.7)))
    with pytest.raises(LLMError):
        gen.generate("q")


# ------------------------------------------------------------------ with the triage gate
def triage_builder(schema, layer):
    return PromptBuilder(schema, layer, load_examples("config/few_shot_examples.yaml"),
                         PromptConfig(include_examples=False))


def test_ambiguous_question_stops_before_generation(engine, schema, builder, layer):
    responder = by_purpose(generate_sql=reply(GOOD))
    fake = FakeLLM(responder)
    gate = AmbiguityGate(fake, triage_builder(schema, layer), engine, schema, layer)
    gen = SQLGenerator(fake, builder, engine, schema, gate=gate)
    r = gen.generate("What was revenue last quarter?")  # glossary rule, no LLM
    assert r.status == "needs_clarification" and r.triage.source == "glossary"
    assert fake.calls == []
    assert gen.generate("What was revenue in 2019?").status == "unanswerable"
    assert fake.calls == []


def test_triage_assumption_is_passed_to_generation(engine, schema, builder, layer):
    triage = {"status": "ambiguous", "reason": "r", "interpretations": [
        {"label": "a", "description": "d", "example_sql": "SELECT 1"}]}  # 1 valid -> clear + assumption
    fake = FakeLLM(by_purpose(triage=triage, generate_sql=reply(GOOD)))
    gate = AmbiguityGate(fake, triage_builder(schema, layer), engine, schema, layer)
    r = SQLGenerator(fake, builder, engine, schema, gate=gate).generate("Who are our top customers?")
    assert r.status == "ok" and r.triage.assumption
    assert "Note: Only one interpretation had a valid query" in fake.calls[-1]["user"]
