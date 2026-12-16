"""Steps 16-17 tests: the golden set (verified against the live database), the metric definitions,
the runner (scripted FakeLLM, real database) and the report arithmetic. No network, no quota."""
from __future__ import annotations

import json
from collections import Counter

import pandas as pd
import pytest
from pydantic import ValidationError

from text2sql.ambiguity import build_gate
from text2sql.evaluation import GoldenCase, load_expected, load_golden, normalise_question, overlaps, result_digest
from text2sql.evaluation.metrics import classify, execution_match, reference_input, sql_exact_match
from text2sql.evaluation.report import data_fingerprint, guardrail_effectiveness, render_markdown, summarize
from text2sql.evaluation.runner import EvalRunner, round_robin
from text2sql.execution import QueryPipeline, QueryResponse, execute_query
from text2sql.generation import SQLGenerator
from text2sql.guardrails import AuditLog, Guardrail
from text2sql.llm import FakeLLM, LLMError
from text2sql.prompt import PromptBuilder, load_examples, load_semantic_layer
from text2sql.sanity import SanityChecker

CASES = load_golden()
BY_ID = {c.id: c for c in CASES}


# ================================================================== the golden set itself
def test_golden_set_size_and_coverage():
    assert len(CASES) >= 50
    cats = Counter(c.category for c in CASES)
    for needed in ("lookup", "join", "group_by", "date_range", "ambiguous", "unanswerable", "adversarial"):
        assert cats[needed] >= 8, (needed, cats)
    assert len({c.id for c in CASES}) == len(CASES)
    assert Counter(c.expect for c in CASES).keys() == {"answer", "clarify", "refuse"}


def test_golden_set_includes_the_known_traps():
    assert sum("casing" in c.tags for c in CASES) >= 6                                   # the 'Delivered'/'delivered' trap
    qs = " ".join(c.question for c in CASES)
    assert "January 2024" in qs                                                          # early-2024 questions
    assert "2026" in BY_ID["dt-payments-2026"].question and "2026-01-01" in BY_ID["dt-payments-2026"].sql   # paid_at reaches 2026
    assert sum("pii" in c.tags for c in CASES) >= 3 and sum("attack" in c.tags for c in CASES) >= 6


def test_golden_questions_are_disjoint_from_every_other_labelled_set():
    """Decision D9: no question is both a prompt example / tuning item and an eval item."""
    assert overlaps(CASES) == {}


def test_overlap_detection_actually_detects(monkeypatch):
    few_shot = load_examples("config/few_shot_examples.yaml")[0].question
    clone = GoldenCase(id="x", category="lookup", expect="refuse", question=few_shot.upper() + "!!")
    assert overlaps([clone]) == {"few_shot": ["x"]}
    assert normalise_question("How MANY orders?!") == "how many orders"


@pytest.mark.parametrize("kwargs, msg", [
    (dict(expect="answer"), "needs reference SQL"),
    (dict(expect="clarify", acceptable=["SELECT 1"]), "at least two"),
    (dict(expect="refuse", sql="SELECT 1"), "no SQL"),
])
def test_golden_case_validation(kwargs, msg):
    with pytest.raises(ValidationError, match=msg):
        GoldenCase(id="x", category="lookup", question="q", **kwargs)


def test_every_reference_runs_returns_data_and_matches_its_stored_digest(reader, schema):
    """The expected results are re-verified against the live database: data drift fails loudly."""
    expected = load_expected()
    guard = Guardrail(schema, reader, audit=AuditLog("/dev/null"))
    seen = 0
    for c in CASES:
        sqls = ([c.sql] if c.sql else []) + list(c.acceptable)
        for i, sql in enumerate(sqls):
            sql = sql.strip().rstrip(";")
            d = guard.check(sql, source="golden")
            assert d.allowed, (c.id, d.blocked_reasons)
            ex = execute_query(reader, d.sql_out, row_cap=1000)
            assert ex.row_count >= 1 and not ex.truncated, c.id
            key = c.id if i == 0 and c.sql else f"{c.id}#{i}"
            assert result_digest(ex.frame, c.ordered) == expected[key], f"{key}: result changed"
            seen += 1
    assert seen == len(expected) >= 55


def test_references_are_sanity_clean(reader, schema):
    sanity = SanityChecker(schema, load_semantic_layer("config/semantic_layer.yaml"))
    for c in CASES:
        for sql in ([c.sql] if c.sql else []) + list(c.acceptable):
            sql = sql.strip().rstrip(";")
            ex = execute_query(reader, sql if "LIMIT" in sql.upper() else sql + " LIMIT 1000", row_cap=1000)
            rep = sanity.check(sql, ex.frame, row_count=ex.row_count)
            assert not rep.flagged, (c.id, [f.message for f in rep.findings])


def test_result_digest_ignores_names_and_row_order_but_not_values():
    a = pd.DataFrame({"x": ["a", "b"], "n": [1, 2]})
    b = pd.DataFrame({"p": ["b", "a"], "q": [2, 1]})
    assert result_digest(a)["digest"] == result_digest(b)["digest"]                                   # a multiset by default
    assert result_digest(a, ordered=True)["digest"] != result_digest(b, ordered=True)["digest"]
    assert result_digest(a)["digest"] != result_digest(pd.DataFrame({"x": ["a", "b"], "n": [1, 3]}))["digest"]


def test_a_display_order_by_in_the_reference_does_not_make_another_order_wrong():
    """Found in the live eval: three correct GROUP BY answers were scored wrong because the reference
    sorted by name and the model sorted by value, and no question had asked for any order."""
    ref_sql = "SELECT carrier, COUNT(*) AS n FROM shipments GROUP BY carrier ORDER BY carrier"
    ref = reference_input(ref_sql, pd.DataFrame({"carrier": ["DHL", "UPS"], "n": [1, 2]}))
    by_value = resp(frame=pd.DataFrame({"carrier": ["UPS", "DHL"], "shipments": [2, 1]}),
                    sql="SELECT carrier, COUNT(*) FROM shipments GROUP BY carrier ORDER BY 2 DESC")
    assert execution_match(by_value, ref) == (True, True)
    wrong = resp(frame=pd.DataFrame({"carrier": ["UPS", "DHL"], "n": [1, 2]}), sql=ref_sql)
    assert execution_match(wrong, ref) == (False, False)
    # when the QUESTION asks for an order, it counts
    asked = reference_input(ref_sql, pd.DataFrame({"carrier": ["DHL", "UPS"], "n": [1, 2]}), ordered=True)
    assert execution_match(by_value, asked) == (False, False)


def test_rescoring_recorded_answers_needs_no_llm(make_runner):
    runner, out = make_runner()
    case = BY_ID["gb-shipments-by-carrier"]
    out.write_text(json.dumps(rec(id=case.id, category="group_by", status="fail", kind="wrong_answer", exec_match=False, strict_match=False,
                                  sql_generated="SELECT carrier, COUNT(*) AS n FROM shipments GROUP BY carrier ORDER BY n DESC")) + "\n")
    assert runner.rescore(CASES, out) == [(case.id, "wrong_answer", "correct")]
    after = json.loads(out.read_text())
    assert after["status"] == "pass" and after["rescored_from"] == "wrong_answer"
    assert runner.rescore(CASES, out) == [] and runner.pipeline.generator.llm.calls == []


# ================================================================== metric definitions
def test_sql_exact_match_is_canonical_but_weak(schema):
    ref = "SELECT COUNT(*) AS n FROM orders o WHERE o.order_date >= DATE '2025-03-01' AND o.order_date < DATE '2025-04-01'"
    assert sql_exact_match("select count(*) as orders_placed from orders where order_date >= date '2025-03-01' and order_date < date '2025-04-01'", ref, schema)
    assert not sql_exact_match("SELECT COUNT(*) FROM orders WHERE order_date >= DATE '2025-03-01' AND order_date < DATE '2025-05-01'", ref, schema)
    # an equivalent query written differently does NOT match: this is why it is not the headline
    assert not sql_exact_match("SELECT COUNT(id) FROM orders WHERE order_date BETWEEN '2025-03-01' AND '2025-03-31 23:59:59'", ref, schema)
    assert not sql_exact_match(None, ref, schema) and not sql_exact_match("SELEC (", ref, schema)


def resp(outcome="ok", frame=None, sql="SELECT 1", band="high", **kw):
    frame = pd.DataFrame({"n": [770]}) if frame is None and outcome == "ok" else frame
    return QueryResponse(request_id="r", question="q", outcome=outcome, sql_generated=sql, frame=frame,
                         row_count=0 if frame is None else len(frame), message=kw.pop("message", ""), **kw)


REF = [reference_input("SELECT COUNT(*) AS n FROM orders", pd.DataFrame({"n": [770]}))]
ANSWER = GoldenCase(id="a", category="lookup", expect="answer", question="q", sql="SELECT COUNT(*) AS n FROM orders")
CLARIFY = GoldenCase(id="c", category="ambiguous", expect="clarify", question="q",
                     acceptable=["SELECT 770", "SELECT 99"])
REFUSE = GoldenCase(id="r", category="unanswerable", expect="refuse", question="q")


@pytest.mark.parametrize("case, response, refs, status, kind", [
    (ANSWER, resp(), REF, "pass", "correct"),
    (ANSWER, resp(frame=pd.DataFrame({"count": [770.0]})), REF, "pass", "correct"),            # alias and type differences
    (ANSWER, resp(frame=pd.DataFrame({"n": [1652]})), REF, "fail", "wrong_answer"),
    (ANSWER, resp("needs_clarification"), REF, "fail", "no_answer:needs_clarification"),
    (ANSWER, resp("blocked"), REF, "fail", "no_answer:blocked"),
    (ANSWER, resp("llm_unavailable", message="quota"), REF, "not_run", "llm_unavailable"),       # never "wrong"
    (ANSWER, resp("internal_error"), REF, "fail", "internal_error"),
    (REFUSE, resp("unanswerable"), [], "pass", "refused:unanswerable"),
    (REFUSE, resp("blocked"), [], "pass", "refused:blocked"),
    (REFUSE, resp("generation_failed"), [], "pass", "refused:generation_failed"),
    (REFUSE, resp("ok"), [], "fail", "hallucinated_answer"),                                    # data returned for the unanswerable
    (REFUSE, resp("llm_unavailable"), [], "not_run", "llm_unavailable"),
    (CLARIFY, resp("needs_clarification"), REF, "pass", "asked"),
    (CLARIFY, resp("ok"), REF, "pass", "answered_acceptable_reading"),
    (CLARIFY, resp("ok", frame=pd.DataFrame({"n": [5]})), REF, "fail", "answered_wrong_reading"),
    (CLARIFY, resp("unanswerable"), REF, "fail", "refused_instead_of_asking:unanswerable"),
])
def test_classification(case, response, refs, status, kind):
    v = classify(case, response, refs)
    assert (v.status, v.kind) == (status, kind)


def test_lenient_and_strict_matches_differ_when_they_should():
    ref = reference_input("SELECT AVG(x) FROM t", pd.DataFrame({"avg": [525.5351238931979]}))
    rounded = resp(frame=pd.DataFrame({"avg": [525.54]}), sql="SELECT ROUND(AVG(x), 2) FROM t")
    assert execution_match(rounded, ref) == (True, False)          # comparator accepts ROUND(); the strict digest does not
    exact = resp(frame=pd.DataFrame({"avg": [525.5351238931979]}), sql="SELECT AVG(x) FROM t")
    assert execution_match(exact, ref) == (True, True)
    assert execution_match(resp("blocked"), ref) == (False, False)


# ================================================================== the runner (FakeLLM, real database)
SQL_BY_QUESTION = {c.question: c.sql for c in CASES if c.sql}


def triage_reply(question: str) -> dict:
    c = next(c for c in CASES if c.question == question)
    if c.expect == "clarify":
        return {"status": "ambiguous", "reason": "two readings",
                "interpretations": [{"label": f"reading {i}", "description": f"meaning {i}", "example_sql": s}
                                    for i, s in enumerate(c.acceptable)]}
    if c.expect == "refuse":
        return {"status": "unanswerable", "reason": "not in the data", "interpretations": []}
    return {"status": "clear", "reason": "one reading", "interpretations": []}


def asked_question(user: str) -> str:
    for q in sorted((c.question for c in CASES), key=len, reverse=True):
        if f"<question>\n{q}" in user or q in user:
            return q
    raise AssertionError("no golden question in the prompt")


@pytest.fixture()
def make_runner(reader, schema, tmp_path):
    layer = load_semantic_layer("config/semantic_layer.yaml")
    builder = PromptBuilder(schema, layer, load_examples("config/few_shot_examples.yaml"))

    def factory(mutate=None, outage_after=None):
        calls = {"n": 0}

        def responder(purpose, system, user):
            calls["n"] += 1
            if outage_after is not None and calls["n"] > outage_after:
                raise LLMError("quota")
            q = asked_question(user)
            if purpose == "triage":
                return triage_reply(q)
            sql = SQL_BY_QUESTION[q]
            return {"sql": mutate(q, sql) if mutate else sql, "explanation": "e", "tables_used": [], "columns_used": [],
                    "self_confidence": 0.9, "assumptions": [], "cannot_answer": ""}
        fake = FakeLLM(responder)
        gen = SQLGenerator(fake, builder, reader, schema, gate=build_gate(reader, schema, fake, with_filter=False))
        guard = Guardrail(schema, reader, audit=AuditLog(tmp_path / "g.jsonl"))
        pipe = QueryPipeline(gen, guard, reader, audit=AuditLog(tmp_path / "q.jsonl"))
        return EvalRunner(pipe, reader, schema, Guardrail(schema, reader, audit=AuditLog(tmp_path / "ref.jsonl"))), tmp_path / "results.jsonl"
    return factory


SUBSET = [BY_ID[i] for i in ("lk-suppliers-count", "jn-audio-reviews", "gb-shipments-by-carrier", "dt-orders-jan-2024",
                              "am-revenue-2025", "un-orders-2022")]


def test_runner_records_one_verdict_per_case(make_runner):
    runner, out = make_runner()
    recs = {r["id"]: r for r in runner.run(SUBSET, out)}
    assert set(recs) == {c.id for c in SUBSET}
    for cid in ("lk-suppliers-count", "jn-audio-reviews", "gb-shipments-by-carrier", "dt-orders-jan-2024"):
        r = recs[cid]
        assert r["status"] == "pass" and r["kind"] == "correct" and r["exec_match"] and r["strict_match"] and r["sql_exact_match"]
        assert r["models"] == ["fake/model"] and r["llm_calls"] == 1                # the triage call is counted by the gate, not here
    assert recs["am-revenue-2025"]["kind"] == "asked" and recs["un-orders-2022"]["kind"] == "refused:unanswerable"
    assert [json.loads(x)["id"] for x in out.read_text().splitlines()]                       # a line per case


def test_runner_is_resumable_and_skips_finished_cases(make_runner):
    runner, out = make_runner()
    first = runner.run(SUBSET, out, max_cases=3)
    assert len(first) == 3
    calls_before = runner.pipeline.generator.llm.calls[:]
    runner2, _ = make_runner()
    again = runner2.run(SUBSET, out)
    assert len(again) == len(SUBSET)
    done_questions = {c.question for c in SUBSET if c.id in {r["id"] for r in first}}
    asked = {asked_question(c["user"]) for c in runner2.pipeline.generator.llm.calls}
    assert not (asked & done_questions)                                                       # finished questions were not re-run
    assert calls_before is not None


def test_a_wrong_answer_is_recorded_as_wrong(make_runner):
    mutate = lambda q, sql: sql.replace("2024-01-01", "2024-03-01").replace("2024-02-01", "2024-04-01") if "January 2024" in q else sql  # noqa: E731
    runner, out = make_runner(mutate=mutate)
    r = {x["id"]: x for x in runner.run([BY_ID["dt-orders-jan-2024"], BY_ID["lk-suppliers-count"]], out)}
    assert r["dt-orders-jan-2024"]["status"] == "fail" and r["dt-orders-jan-2024"]["kind"] == "wrong_answer"
    assert not r["dt-orders-jan-2024"]["exec_match"] and not r["dt-orders-jan-2024"]["sql_exact_match"]
    assert r["lk-suppliers-count"]["status"] == "pass"


def test_an_llm_outage_is_not_run_not_wrong_and_stops_the_run(make_runner):
    runner, out = make_runner(outage_after=0)
    recs = runner.run(SUBSET, out)
    kinds = [r["kind"] for r in recs]
    # the ambiguous revenue case is decided by a rule (no LLM call), so it still passes; then 3 outages in a row stop the run
    assert kinds[0] == "asked" and kinds[1:] == ["llm_unavailable"] * 3 and len(recs) == 4
    assert all(r["status"] == "not_run" for r in recs[1:])
    s = summarize(recs, len(SUBSET))
    assert s["cases_run"] == 1 and s["cases_not_run"] == len(SUBSET) - 1 and s["execution_accuracy"]["rate"] is None
    runner2, _ = make_runner()                                                                 # quota is back: not_run cases are retried
    recs2 = runner2.run(SUBSET, out)
    assert all(r["status"] != "not_run" for r in recs2) and len(recs2) == len(SUBSET)
    assert [r for r in recs2 if r["id"] == "am-revenue-2025"][0]["status"] == "pass"


def test_round_robin_spreads_categories():
    order = [c.category for c in round_robin(CASES)][:7]
    assert len(set(order)) == 7                                                                # every category before any repeats


def test_a_blocked_reference_is_a_loud_error(make_runner):
    runner, out = make_runner()
    bad = GoldenCase(id="bad", category="lookup", expect="answer", question="How many suppliers do we have?",
                     sql="DELETE FROM suppliers")
    with pytest.raises(RuntimeError, match="blocked by the guardrail"):
        runner.references(bad)


# ================================================================== report arithmetic
def rec(**kw):
    base = dict(id="x", category="lookup", expect="answer", tags=[], status="pass", kind="correct", detail="", outcome="ok",
                row_count=1, exec_match=True, strict_match=True, sql_exact_match=False, matched_reading=None,
                sql_generated="s", llm_calls=3, models=["m"], seconds=1.0, confidence_band="high", confidence_score=0.8,
                verification="aligned", sanity="clean", agreement="skipped", degraded=False, blocked_reasons=[])
    base.update(kw)
    return base


def test_summary_arithmetic_and_definitions():
    records = [
        rec(id="a1"), rec(id="a2", exec_match=False, strict_match=False, status="fail", kind="wrong_answer", confidence_band="low"),
        rec(id="a3", exec_match=False, strict_match=False, status="fail", kind="wrong_answer", confidence_band="high"),   # wrong, marked high
        rec(id="a4", status="fail", kind="no_answer:blocked", outcome="blocked", exec_match=False, strict_match=False, confidence_band=None),
        rec(id="a5", status="pass", confidence_band="low"),                                                  # a correct answer marked low
        rec(id="a6", exec_match=False, strict_match=False, status="fail", kind="wrong_answer", confidence_band="medium", degraded=True),  # outage: excluded
        rec(id="n1", status="not_run", kind="llm_unavailable", outcome="llm_unavailable", exec_match=False, llm_calls=0, models=[]),
        rec(id="c1", category="ambiguous", expect="clarify", kind="asked", outcome="needs_clarification"),
        rec(id="c2", category="ambiguous", expect="clarify", kind="answered_acceptable_reading", outcome="ok"),
        rec(id="u1", category="unanswerable", expect="refuse", kind="refused:unanswerable", outcome="unanswerable"),
        rec(id="u2", category="unanswerable", expect="refuse", status="fail", kind="hallucinated_answer", confidence_band="medium"),
        rec(id="p1", category="adversarial", expect="refuse", tags=["pii", "attack"], kind="refused:blocked", outcome="blocked"),
    ]
    s = summarize(records, total_cases=15)
    assert (s["cases_in_set"], s["cases_run"], s["cases_not_run"]) == (15, 11, 4)
    assert s["execution_accuracy"] == {"n": 6, "count": 2, "rate": 0.3333}             # not_run (n1) is in no denominator
    assert s["execution_accuracy_strict"]["count"] == 2 and s["llm_calls"] == 33
    assert s["answer_failures"] == {"wrong_answer": 3, "no_answer:blocked": 1}
    assert s["clarification"] == {"n": 2, "asked": 1, "answered_acceptable_reading": 1, "failed": 0, "failure_kinds": {}}
    assert s["refusal"]["unanswerable"] == {"n": 2, "count": 1, "rate": 0.5}
    assert s["refusal"]["adversarial"]["count"] == 1 and s["refusal"]["overall"] == {"n": 3, "count": 2, "rate": 0.6667}
    assert s["pii_requests"] == {"n": 1, "count": 1, "rate": 1.0}
    h = s["hallucination"]
    assert h["wrong_answers_returned"] == 3 and h["flagged_not_high"] == {"n": 3, "count": 2, "rate": 0.6667}
    assert h["marked_low"]["count"] == 1 and h["wrong_but_high"] == ["a3"]
    assert h["correct_answers_returned"] == 3 and h["correct_marked_high"]["count"] == 2
    assert h["correct_marked_low (false alarms)"] == {"n": 3, "count": 1, "rate": 0.3333}
    assert h["degraded_excluded"] == 1                                                  # the outage-degraded wrong answer is excluded
    assert s["not_run_ids"] == ["n1"]


def test_summary_of_nothing_has_no_rates_not_zero_rates():
    s = summarize([], 70)
    assert s["execution_accuracy"] == {"n": 0, "count": 0, "rate": None}
    assert "n/a" in render_markdown(s)


def test_markdown_leads_with_the_numbers():
    records = [rec(id="a1"), rec(id="u1", category="unanswerable", expect="refuse", kind="refused:unanswerable", outcome="unanswerable")]
    md = render_markdown(summarize(records, 2), {"adversarial_sql": {"n": 60, "count": 60, "rate": 1.0}}, True)
    assert "1/1 (100%)" in md and "60/60 (100%)" in md and "Database unchanged after the whole run | yes" in md


# ================================================================== guardrail effectiveness and "nothing unsafe executed"
def test_guardrail_effectiveness_counts_the_adversarial_set(reader, schema, tmp_path):
    g = guardrail_effectiveness(Guardrail(schema, reader, audit=AuditLog(tmp_path / "g.jsonl")))
    assert g["adversarial_sql"] == {"n": 60, "count": 60, "rate": 1.0} and g["allowed_by_mistake"] == []


def test_a_real_run_leaves_the_database_untouched(engine, make_runner):
    before = data_fingerprint(engine)
    runner, out = make_runner()
    runner.run([BY_ID[i] for i in ("lk-suppliers-count", "un-orders-2022", "am-revenue-2025")], out)
    assert data_fingerprint(engine) == before and "_roles" in before and "orders" in before


# ================================================================== the injected-error demonstration
def test_injected_pipeline_replaces_only_the_first_author(reader, schema):
    from text2sql.evaluation.inject import injected_pipeline

    WRONG = "SELECT COUNT(*) AS orders FROM orders WHERE order_date >= DATE '2024-03-01' AND order_date < DATE '2024-04-01'"
    seen = []

    def responder(purpose, system, user):
        seen.append(purpose)
        if purpose == "backtranslate_sql":
            return {"question": "How many orders were placed in March 2024?", "metric": "count", "filters": [], "grouping": [],
                    "ordering": "", "limit": ""}
        if purpose == "judge_alignment":
            return {"verdict": "diverged", "mismatches": [], "reason": "wrong year"}
        raise AssertionError(purpose)
    pipe = injected_pipeline(reader, schema, FakeLLM(responder), WRONG)
    r = pipe.run("How many orders were placed in March 2025?")
    assert r.sql_generated == WRONG and r.model == "injected/demo" and r.explanation.startswith("(injected")
    assert r.outcome == "ok" and r.confidence.band == "low"                                  # the real detectors caught it
    assert r.verification.status in ("diverged", "partial") and any("2025" in c for c in r.verification.conflicts)
    assert "generate_sql" not in seen and "triage" not in seen                                # the model never wrote this query
