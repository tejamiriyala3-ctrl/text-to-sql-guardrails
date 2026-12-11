"""Step 11 tests: the result comparator, the trigger rule, model avoidance, independence of the
second candidate, and pipeline behaviour (scripted FakeLLM, real database). No network, no quota."""
from __future__ import annotations

import datetime as dt
import json
from decimal import Decimal
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest
from pydantic import ValidationError

from text2sql.execution import QueryPipeline
from text2sql.generation import SQLGenerator
from text2sql.generation.models import GenerationResult
from text2sql.guardrails import AuditLog, Guardrail
from text2sql.llm import AvoidingLLM, FakeLLM, FreeModel, LLMError, OpenRouterLLM, ResponseCache
from text2sql.prompt import PromptBuilder, load_examples, load_semantic_layer
from text2sql.sanity import SanityChecker
from text2sql.validation import (
    APPROACH, AgreementReport, AlternativeGenerator, MultiQueryValidator, ResultInput, compare_results,
    complexity, load_validation_config, shape, signature,
)
from text2sql.validation.compare import cell_eq, norm
from text2sql.validation.models import Compare

CFG = Compare()


def R(rows, cols=None, ordered=False, limited=False, truncated=False):
    cols = cols or [f"c{i}" for i in range(len(rows[0]) if rows else 1)]
    return ResultInput(pd.DataFrame(rows, columns=cols), ordered, limited, truncated)


def cmp(a, b):
    return compare_results(a, b, CFG)


# ================================================================== comparator: scalars (the common case)
@pytest.mark.parametrize("a, b, level", [
    (770, 770, "exact"),
    (Decimal("525.5"), 525.5, "agree"),                 # Decimal against float
    (525.5351238931979, Decimal("525.5"), "agree"),     # ROUND(x, 1) against the raw value
    (525.5351238931979, Decimal("525.54"), "agree"),    # ... to 2 places
    (Decimal("1234567.891"), 1234567.8910000001, "agree"),    # float noise
    (770, 1652, "different"),                                # fan-out
    (81.1, 81.2, "different"),                               # Step 10's fan-out percentage mutant: must diverge
    (525.5351, 525.7, "different"),
    (0, 1, "different"),
    (None, None, "exact"),
    (None, 0, "different"),
    ("a", "a", "exact"),
    ("a", "A", "different"),                                 # strings compare exactly: case matters here
    (dt.date(2025, 3, 1), dt.datetime(2025, 3, 1), "agree"),      # a date equals midnight
    (dt.date(2025, 3, 1), dt.datetime(2025, 3, 1, 8), "different"),
])
def test_scalar_comparison(a, b, level):
    got = cmp(R([[a]], ["x"]), R([[b]], ["x"])).level
    assert got in ("exact", "equivalent") if level == "agree" else got == level


def test_a_different_alias_is_equivalent_not_exact():
    assert cmp(R([[770]], ["n"]), R([[770]], ["total"])).level == "equivalent"


def test_scalar_difference_is_described_with_a_percentage():
    c = cmp(R([[770]], ["n"]), R([[1652]], ["m"]))
    assert c.level == "different" and "770" in c.description and "1652" in c.description and "+114.5%" in c.description


def test_pandas_missing_values_and_numpy_types():
    a = pd.DataFrame({"v": pd.array([1, pd.NA], dtype="Int64")})
    b = pd.DataFrame({"w": [np.int64(1), np.nan]})
    assert cmp(ResultInput(a, False, False), ResultInput(b, False, False)).level in ("exact", "equivalent")
    assert norm(pd.NA) is None and norm(float("nan")) is None and norm(np.float64(2.5)) == Decimal("2.5")
    assert norm(pd.Timestamp("2025-03-01")) == dt.datetime(2025, 3, 1)
    assert norm(True) is True and norm(1) == Decimal(1)
    assert not cell_eq(True, Decimal(1), CFG)                # a boolean is not the number 1


# ================================================================== comparator: tables
def test_aliases_and_column_order_do_not_matter():
    a = R([["US", 5], ["CA", 3]], ["country", "n"])
    b = R([[3, "CA"], [5, "US"]], ["total", "nation"])
    assert cmp(a, b).level == "equivalent"


def test_row_order_matters_only_if_both_queries_are_ordered():
    a, b = [["x", 1], ["y", 2]], [["y", 2], ["x", 1]]
    assert cmp(R(a, ordered=False), R(b, ordered=False)).level == "equivalent"
    assert cmp(R(a, ordered=True), R(b, ordered=False)).level == "equivalent"        # only one has ORDER BY
    c = cmp(R(a, ordered=True), R(b, ordered=True))
    assert c.level == "different"                                                     # both claim an order, orders differ


def test_an_extra_helper_column_is_allowed_and_noted():
    a = R([["US", 5], ["CA", 3]], ["country", "n"])
    b = R([["US", 5, 1], ["CA", 3, 2]], ["country", "n", "rank"])
    c = cmp(a, b)
    assert c.level == "equivalent" and any("extra column" in n and "rank" in n for n in c.notes)
    assert cmp(R([["US", 5], ["CA", 3]]), R([["US", 5, 1], ["CA", 3, 2]])).level == "equivalent"


def test_a_column_with_different_values_is_a_divergence():
    a = R([["US", 5], ["CA", 3]], ["country", "n"])
    b = R([["US", 5], ["CA", 4]], ["country", "n"])
    c = cmp(a, b)
    assert c.level == "different" and "(CA, 3)" in c.description and "(CA, 4)" in c.description


def test_subsets_and_supersets_are_divergences_not_partial_agreement():
    full = R([[i] for i in range(10)], ["id"])
    sub = R([[i] for i in range(7)], ["id"])
    assert cmp(full, sub).level == "different" and "10 row(s)" in cmp(full, sub).description   # a dropped filter
    assert cmp(R([]), R([[1]])).level == "different"
    c = cmp(R([[i] for i in range(5)], ["id"]), R([[i] for i in range(5)] + [[99]], ["id"]))
    assert c.level == "different"


def test_both_empty_agree_but_say_it_is_weak():
    c = cmp(R([], ["a"]), R([], ["b"]))
    assert c.level == "equivalent" and any("empty" in n for n in c.notes)


def test_numbers_inside_a_table_use_the_tolerance():
    a = R([["a", Decimal("10.00")], ["b", Decimal("20.5")]], ["k", "v"])
    b = R([["b", 20.5], ["a", 10.0]], ["k", "v"])
    assert cmp(a, b).level == "equivalent"


# ---- ties, truncation, LIMIT without ORDER BY
def test_top_n_ties_are_partial_not_a_contradiction():
    a = R([["Max", 9.0], ["Ann", 9.0]], ["name", "price"], ordered=True, limited=True)
    b = R([["Zed", 9.0], ["Bob", 9.0]], ["name", "price"], ordered=True, limited=True)
    c = cmp(a, b)
    assert c.level == "partial" and c.tie_risk and "tie" in c.description
    b2 = R([["Zed", 8.0], ["Bob", 9.0]], ["name", "price"], ordered=True, limited=True)     # the numbers differ
    assert cmp(a, b2).level == "different"
    assert cmp(a, R([["Zed", 9.0], ["Bob", 9.0]], ["name", "price"], ordered=False, limited=True)).level == "not_compared"


def test_truncated_results_are_not_compared():
    c = cmp(R([[1]], truncated=True), R([[1]]))
    assert c.level == "not_compared" and "row cap" in c.description
    assert cmp(R([[1]]), R([[1]], truncated=True)).level == "not_compared"


def test_limit_without_order_by_proves_nothing_when_rows_differ():
    a = R([[1], [2]], ["id"], limited=True)
    b = R([[3], [4]], ["id"], limited=True)
    assert cmp(a, b).level == "not_compared"
    assert cmp(a, R([[2], [1]], ["id"], limited=True)).level == "equivalent"       # same rows: fine


def test_no_matching_columns():
    c = cmp(R([[1, 2]], ["a", "b"]), R([[7]], ["z"]))
    assert c.level == "different"


# ================================================================== structure helpers
@pytest.mark.parametrize("sql, expect", [
    ("SELECT COUNT(*) FROM orders WHERE id > 5", []),
    ("SELECT name FROM products ORDER BY unit_price DESC LIMIT 5", []),
    ("SELECT COUNT(*) FROM orders o JOIN customers c ON c.id = o.customer_id", ["join"]),
    ("SELECT id FROM products WHERE id IN (SELECT product_id FROM order_items)", ["subquery"]),
    ("(SELECT COUNT(*) FROM suppliers)", []),
    ("SELECT name FROM products WHERE unit_price > (SELECT AVG(unit_price) FROM products)", ["subquery", "multiple_aggregates"][:1]),
    ("WITH s AS (SELECT customer_id, SUM(total_amount) AS t FROM orders GROUP BY 1) SELECT * FROM s", ["cte"]),
    ("SELECT 1 UNION ALL SELECT 2", ["set_operation"]),
    ("SELECT id, RANK() OVER (ORDER BY total_amount) FROM orders", ["window"]),
    ("SELECT AVG(total_amount), MAX(total_amount) FROM orders", ["multiple_aggregates"]),
    ("SELECT status FROM orders GROUP BY status HAVING COUNT(*) > 5", ["having"]),
])
def test_complexity(sql, expect):
    assert complexity(sql) == expect


def test_shape_reads_the_authors_order_and_limit():
    assert shape("SELECT id FROM orders ORDER BY id LIMIT 5") == (True, True)
    assert shape("SELECT id FROM orders") == (False, False)
    assert shape("SELECT id FROM orders LIMIT 5") == (False, True)
    assert shape("(SELECT id FROM orders ORDER BY id)") == (True, False)


def test_signature_ignores_aliases_and_whitespace_but_not_structure():
    a = "SELECT COUNT(*) FROM orders o JOIN customers c ON c.id = o.customer_id"
    b = "select count(*)  from orders AS x join customers AS y on y.id = x.customer_id"
    assert signature(a) == signature(b)
    assert signature(a) != signature("SELECT COUNT(*) FROM orders WHERE customer_id IN (SELECT id FROM customers)")


def test_config_is_strict(tmp_path):
    cfg = load_validation_config()
    assert cfg.enabled and "join" in cfg.trigger.complexity and cfg.alternative.avoid_same_model
    bad = tmp_path / "v.yaml"
    bad.write_text("trigger: {complexity: [joins]}\n")
    with pytest.raises(ValueError):
        load_validation_config(bad)
    bad.write_text("compare: {rel_tolerence: 0.1}\n")
    with pytest.raises(ValidationError):
        load_validation_config(bad)


# ================================================================== model avoidance (LLM layer)
class FakeOpenAI:
    def __init__(self, answers):
        self.answers, self.requests = answers, []
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    def _create(self, **kw):
        self.requests.append(kw["model"])
        msg = SimpleNamespace(content=json.dumps({"value": self.answers[kw["model"]]}), tool_calls=None)
        return SimpleNamespace(model=kw["model"], choices=[SimpleNamespace(message=msg)])


from pydantic import BaseModel, ConfigDict  # noqa: E402


class Answer(BaseModel):
    model_config = ConfigDict(extra="forbid")
    value: int


CHAIN = [FreeModel("m1:free", "json_object", 10), FreeModel("m2:free", "json_object", 10),
         FreeModel("m3:free", "json_object", 10)]


def test_avoid_models_tries_other_models_first(tmp_path):
    fake = FakeOpenAI({"m1:free": 1, "m2:free": 2, "m3:free": 3})
    llm = OpenRouterLLM(CHAIN, cache=ResponseCache(tmp_path), client=fake, min_interval_s=0)
    r = llm.complete(purpose="t", system="s", user="u", schema=Answer, avoid_models=frozenset({"m1:free"}))
    assert fake.requests == ["m2:free"] and r.value.value == 2 and r.model == "m2:free"
    plain = llm.complete(purpose="t", system="s", user="u2", schema=Answer)
    assert fake.requests == ["m2:free", "m1:free"] and plain.model == "m1:free"           # no avoidance: chain order


def test_the_avoided_model_is_still_used_when_nothing_else_works(tmp_path):
    import httpx, openai
    req = httpx.Request("POST", "https://x")
    boom = openai.APIStatusError("x", response=httpx.Response(503, request=req), body=None)

    class Flaky(FakeOpenAI):
        def _create(self, **kw):
            if kw["model"] != "m1:free":
                self.requests.append(kw["model"])
                raise boom
            return super()._create(**kw)
    fake = Flaky({"m1:free": 1})
    llm = OpenRouterLLM(CHAIN, cache=ResponseCache(tmp_path), client=fake, min_interval_s=0)
    r = llm.complete(purpose="t", system="s", user="u", schema=Answer, avoid_models=frozenset({"m1:free"}))
    assert r.model == "m1:free" and fake.requests[-1] == "m1:free"                         # last resort, and visible


def test_a_cached_reply_from_the_avoided_model_does_not_defeat_the_preference(tmp_path):
    fake = FakeOpenAI({"m1:free": 1, "m2:free": 2, "m3:free": 3})
    llm = OpenRouterLLM(CHAIN, cache=ResponseCache(tmp_path), client=fake, min_interval_s=0)
    first = llm.complete(purpose="t", system="s", user="u", schema=Answer)                 # m1 answers, cached
    assert first.model == "m1:free"
    again = llm.complete(purpose="t", system="s", user="u", schema=Answer, avoid_models=frozenset({"m1:free"}))
    assert again.model == "m2:free" and not again.cached
    cached = llm.complete(purpose="t", system="s", user="u", schema=Answer, avoid_models=frozenset({"m3:free"}))
    assert cached.cached                                                                    # a hit from an unavoided model is fine


def test_avoiding_llm_passes_the_set_on():
    fake = FakeLLM(lambda p, s, u: {"value": 1})
    AvoidingLLM(fake, {"a", "b"}).complete(purpose="p", system="s", user="u", schema=Answer)
    assert fake.calls[0]["avoid_models"] == frozenset({"a", "b"})


# ================================================================== the second candidate, in the pipeline
COUNT = "SELECT COUNT(*) AS n FROM orders"
JOIN_SUM = "SELECT SUM(o.total_amount) AS s FROM orders o JOIN customers c ON c.id = o.customer_id"
JOIN_SUM_ALT = "SELECT SUM(total_amount) AS s FROM orders WHERE customer_id IN (SELECT id FROM customers)"
JOIN_SUM_WRONG = "SELECT SUM(subtotal_amount) AS s FROM orders WHERE customer_id IN (SELECT id FROM customers)"


@pytest.fixture(scope="module")
def layer():
    return load_semantic_layer("config/semantic_layer.yaml")


@pytest.fixture(scope="module")
def builder(schema, layer):
    return PromptBuilder(schema, layer, load_examples("config/few_shot_examples.yaml"))


def reply(sql="", cannot="", model_note="first"):
    return {"sql": sql, "explanation": f"EXPLAIN-{model_note}", "tables_used": ["orders"], "columns_used": [],
            "self_confidence": 0.8, "assumptions": [], "cannot_answer": cannot}


@pytest.fixture()
def pipe(reader, schema, layer, builder, tmp_path):
    def factory(first_sql, alt_sql=None, alt_reply=None, trigger_cfg=None, sanity=True, alt_error=None):
        def responder(purpose, system, user):
            if purpose in ("alternative_sql", "repair_sql"):
                if alt_error:
                    raise alt_error
                return alt_reply if alt_reply is not None else reply(alt_sql, model_note="second")
            return reply(first_sql)
        fake = FakeLLM(responder, model="primary/model")
        gen = SQLGenerator(fake, builder, reader, schema)
        guard = Guardrail(schema, reader, audit=AuditLog(tmp_path / "g.jsonl"))
        checker = SanityChecker(schema, layer) if sanity else None
        cfg = load_validation_config()
        if trigger_cfg:
            cfg = cfg.model_copy(update=trigger_cfg)
        validator = MultiQueryValidator(AlternativeGenerator(gen, cfg.alternative), guard, reader, sanity=checker, config=cfg)
        p = QueryPipeline(gen, guard, reader, audit=AuditLog(tmp_path / "q.jsonl"), sanity=checker, validator=validator)
        p.fake, p.tmp = fake, tmp_path
        return p
    return factory


def purposes(p):
    return [c["purpose"] for c in p.fake.calls]


def test_agreement_on_a_complex_query(pipe):
    p = pipe(JOIN_SUM, JOIN_SUM_ALT)
    r = p.run("total order value for customers")
    ag = r.agreement
    assert r.outcome == "ok" and ag.status == "agree" and ag.level in ("exact", "equivalent")
    assert ag.trigger.startswith("complex query") and "join" in ag.trigger
    assert ag.alt_sql == JOIN_SUM_ALT and ag.alt_rows == [] and ag.alt_row_count == 1      # rows only shown on a problem
    assert purposes(p) == ["generate_sql", "alternative_sql"] and r.llm_calls == 2 == 1 + ag.llm_calls
    assert r.sql_generated == JOIN_SUM and r.model == "primary/model"                       # the primary's fields are untouched
    assert r.timings.validation_ms > 0 and r.warnings == []
    line = AuditLog(p.tmp / "q.jsonl").read()[0]["agreement"]
    assert line["status"] == "agree" and line["alt_row_count"] == 1


def test_divergence_presents_both_results_with_an_explanation(pipe):
    p = pipe(JOIN_SUM, JOIN_SUM_WRONG)
    r = p.run("total order value for customers")
    ag = r.agreement
    assert r.outcome == "ok" and ag.status == "diverge" and ag.level == "different"
    assert ag.alt_rows and ag.alt_rows[0][0] != r.rows[0][0] and "the first query gives" in ag.description
    assert any(w.startswith("A second, independently written query returned a different result") for w in r.warnings)
    assert r.rows                                                                          # the primary answer is still returned


def test_the_second_prompt_never_contains_the_first_sql(pipe):
    p = pipe(JOIN_SUM, JOIN_SUM_ALT)
    p.run("total order value for customers")
    alt = next(c for c in p.fake.calls if c["purpose"] == "alternative_sql")
    first = next(c for c in p.fake.calls if c["purpose"] == "generate_sql")
    text = alt["system"] + alt["user"]
    assert "JOIN customers c ON c.id = o.customer_id" not in text and "EXPLAIN-first" not in text    # blind
    assert APPROACH in text and "SELECT SUM(o.total_amount)" not in text
    assert APPROACH not in first["system"] + first["user"]


def test_the_second_candidate_prefers_a_different_model(pipe):
    p = pipe(JOIN_SUM, JOIN_SUM_ALT)
    p.run("q")
    alt = next(c for c in p.fake.calls if c["purpose"] == "alternative_sql")
    assert alt["avoid_models"] == frozenset({"primary/model"})
    first = next(c for c in p.fake.calls if c["purpose"] == "generate_sql")
    assert first["avoid_models"] == frozenset()                       # the primary is generated normally


def test_same_model_fallback_is_visible(pipe):
    r = pipe(JOIN_SUM, JOIN_SUM_ALT).run("q")                         # FakeLLM answers both with "primary/model"
    assert r.agreement.alt_model == "primary/model" and r.agreement.same_model is True


def test_the_second_candidate_reuses_the_primary_triage(pipe):
    p = pipe(JOIN_SUM, JOIN_SUM_ALT)
    p.run("q")
    assert "triage" not in purposes(p)                                 # the alternative never goes through the gate


def test_the_second_candidate_goes_through_the_guardrail_and_sandbox(pipe, monkeypatch):
    cross = "SELECT COUNT(*) AS n FROM orders a CROSS JOIN customers b"
    p = pipe(JOIN_SUM, cross)
    r = p.run("q")
    assert r.agreement.status == "not_compared" and "guardrail blocked the second query" in r.agreement.reason
    assert [g["source"] for g in AuditLog(p.tmp / "g.jsonl").read()] == ["llm", "llm_alt"]
    assert {g["request_id"] for g in AuditLog(p.tmp / "g.jsonl").read()} == {r.request_id}
    assert r.outcome == "ok" and r.rows


def test_identical_queries_are_not_two_opinions(pipe):
    r = pipe(JOIN_SUM, JOIN_SUM).run("q")
    assert r.agreement.status == "not_compared" and "not independent" in r.agreement.reason
    assert r.agreement.status != "agree"


def test_a_second_query_that_only_reformats_the_first_is_also_identical(pipe):
    r = pipe(JOIN_SUM, "select sum(o.total_amount) as s from orders o join customers c on c.id = o.customer_id -- same").run("q")
    assert r.agreement.status == "not_compared" and "not independent" in r.agreement.reason


def test_same_structure_is_recorded(pipe):
    alt = "SELECT SUM(x.total_amount) AS s FROM orders AS x INNER JOIN customers AS y ON y.id = x.customer_id WHERE x.id > 0"
    r = pipe(JOIN_SUM, alt).run("q")
    assert r.agreement.status == "agree" and r.agreement.same_structure is True


@pytest.mark.parametrize("alt_error, alt_reply, expect", [
    (LLMError("rate limited"), None, "could not be generated"),
    (None, reply(cannot="not possible"), "cannot_answer"),
    (None, reply("SELECT nope FROM orders"), "invalid"),
    (None, reply("SELECT id / (id - id) AS x FROM orders"), "failed to run"),
])
def test_every_failure_of_the_second_query_is_not_compared(pipe, alt_error, alt_reply, expect):
    p = pipe(JOIN_SUM, alt_reply=alt_reply, alt_error=alt_error)
    r = p.run("q")
    assert r.outcome == "ok" and r.rows and r.agreement.status == "not_compared" and expect in r.agreement.reason
    assert any("could not be compared" in w for w in r.warnings)


def test_a_truncated_first_result_is_not_compared(pipe):
    p = pipe("SELECT o.id FROM orders o JOIN customers c ON c.id = o.customer_id ORDER BY o.id",
             "SELECT id FROM orders WHERE customer_id IN (SELECT id FROM customers) ORDER BY id")
    r = p.run("q")
    assert r.truncated and r.agreement.status == "not_compared" and "row cap" in r.agreement.reason


# ---- the trigger rule
def test_simple_queries_skip_the_second_candidate(pipe):
    p = pipe(COUNT, "SELECT COUNT(id) AS n FROM orders")
    r = p.run("q")
    assert r.agreement.status == "skipped" and "worth its cost" in r.agreement.reason
    assert purposes(p) == ["generate_sql"] and r.llm_calls == 1 and r.timings.validation_ms == 0


def test_a_sanity_flag_triggers_it_even_for_a_simple_query(pipe):
    p = pipe("SELECT COUNT(*) AS n FROM orders WHERE status = 'delivered'", "SELECT COUNT(*) AS n FROM orders WHERE lower(status) = 'delivered'")
    r = p.run("how many delivered orders?")
    assert r.agreement.trigger == "result sanity checks flagged something"
    assert r.agreement.status == "diverge"                              # the casing trap, found independently by the second query
    assert r.agreement.alt_sanity_flagged == 0                          # the cleaner query is identified for the user


def test_disabled_validation_never_runs(pipe):
    p = pipe(JOIN_SUM, JOIN_SUM_ALT, trigger_cfg={"enabled": False})
    r = p.run("q")
    assert r.agreement.status == "skipped" and purposes(p) == ["generate_sql"]


def test_the_trigger_can_be_narrowed_by_config(pipe):
    cfg = load_validation_config().trigger.model_copy(update={"complexity": ["window"]})
    p = pipe(JOIN_SUM, JOIN_SUM_ALT, trigger_cfg={"trigger": cfg})
    assert p.run("q").agreement.status == "skipped"                     # a join is no longer a trigger


def test_unverified_does_not_trigger_but_partial_verification_does(pipe):
    p = pipe(COUNT)
    v = p.validator
    assert v.should_run(COUNT, SimpleNamespace(status="unverified"), None) is None            # the quota is probably gone
    assert v.should_run(COUNT, SimpleNamespace(status="partial"), None) == "verification is partial"
    assert v.should_run(COUNT, SimpleNamespace(status="aligned"), SimpleNamespace(flagged=0)) is None
    assert v.should_run(COUNT, None, SimpleNamespace(flagged=2)) == "result sanity checks flagged something"


# ---- robustness
def test_a_crashing_validator_is_reported_not_raised(pipe, monkeypatch):
    p = pipe(JOIN_SUM, JOIN_SUM_ALT)
    monkeypatch.setattr(p.validator, "validate", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    r = p.run("q")
    assert r.outcome == "ok" and r.agreement.status == "not_compared" and "RuntimeError" in r.agreement.reason


def test_second_candidate_calls_are_counted_but_the_primary_is_not_overwritten(pipe):
    p = pipe(JOIN_SUM, JOIN_SUM_WRONG)
    r = p.run("q")
    assert r.llm_calls == 2 and r.explanation == "EXPLAIN-first" and r.sql_generated == JOIN_SUM
    assert r.attempts and all(a.sql != JOIN_SUM_WRONG for a in r.attempts)      # the primary's attempt list only


def test_without_a_validator_nothing_changes(pipe):
    p = pipe(JOIN_SUM, JOIN_SUM_ALT)
    p.validator = None
    r = p.run("q")
    assert r.outcome == "ok" and r.agreement is None and purposes(p) == ["generate_sql"]


def test_response_with_agreement_is_json_safe(pipe):
    r = pipe(JOIN_SUM, JOIN_SUM_WRONG).run("q")
    d = json.loads(json.dumps(r.model_dump(mode="json"), allow_nan=False))
    assert d["agreement"]["status"] == "diverge" and d["agreement"]["alt_rows"]


def test_pipeline_refuses_a_privileged_engine_in_the_validator(engine, reader, schema, builder, layer, tmp_path):
    from text2sql.sandbox import SandboxMisconfigured
    fake = FakeLLM(lambda p, s, u: reply(COUNT))
    gen = SQLGenerator(fake, builder, reader, schema)
    guard = Guardrail(schema, reader, audit=AuditLog(tmp_path / "g.jsonl"))
    owner_validator = MultiQueryValidator(AlternativeGenerator(gen), guard, engine)         # the owner engine
    with pytest.raises(SandboxMisconfigured):
        QueryPipeline(gen, guard, reader, validator=owner_validator)


def test_agreement_report_is_a_signal_and_skipped_is_not_support():
    assert AgreementReport(status="agree").supports_answer
    for st in ("partial", "diverge", "not_compared", "skipped"):
        assert not AgreementReport(status=st).supports_answer


def test_the_second_candidate_inherits_the_primary_triage_note(reader, schema, builder):
    """If triage settled an interpretation (a clarified term, an assumed reading), the second query
    must work from the SAME reading; otherwise the two would disagree about the question."""
    from text2sql.ambiguity.models import TriageResult
    triage = TriageResult(question="q", status="clear", reason="r", source="llm", interpretations=[],
                          assumption="Assume 'revenue' means the charged amount.")
    primary = GenerationResult(question="q", status="ok", sql=COUNT, model="m", triage=triage)
    fake = FakeLLM(lambda p, s, u: reply("SELECT COUNT(id) AS n FROM orders"))
    AlternativeGenerator(SQLGenerator(fake, builder, reader, schema)).generate("q", primary)
    assert "Note: Assume 'revenue' means the charged amount." in fake.calls[0]["user"]
