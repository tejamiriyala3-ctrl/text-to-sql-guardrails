"""Step 12 tests: the vote and band rules (including an exhaustive monotonicity check), schema coverage
on the real retrieval filter, the scorer's failure behaviour, and pipeline integration. No network."""
from __future__ import annotations

import itertools
import json
import math

import numpy as np
import pytest
from pydantic import ValidationError

from text2sql.confidence import (
    ConfidenceConfig, ConfidenceInputs, ConfidenceReport, ConfidenceScorer, CoverageInfo, combine,
    load_confidence_config, votes_from,
)
from text2sql.execution import QueryPipeline
from text2sql.generation import SQLGenerator
from text2sql.guardrails import AuditLog, Guardrail
from text2sql.llm import FakeLLM
from text2sql.prompt import PromptBuilder, load_examples, load_semantic_layer
from text2sql.retrieval import SchemaFilter, default_embedder
from text2sql.sanity import SanityChecker
from text2sql.sanity.models import CheckResult, Finding, SanityReport
from text2sql.validation import AlternativeGenerator, MultiQueryValidator
from text2sql.validation.models import AgreementReport
from text2sql.verification import SQLVerifier
from text2sql.verification.models import VerificationResult

CFG = load_confidence_config()                                          # the shipped default (diverge: weak_then_escalate)
HARD = CFG.model_copy(update={"diverge": "contradicts"})              # the alternative that was measured
SIMPLE = "SELECT COUNT(*) AS n FROM orders"
COMPLEX = "SELECT SUM(o.total_amount) AS s FROM orders o JOIN customers c ON c.id = o.customer_id"
RANK = {"low": 0, "medium": 1, "high": 2}


# ================================================================== state builders
def ver(status):
    if status is None:
        return None
    return VerificationResult(status=status, reason="r", score={"aligned": 1.0, "partial": 0.5, "diverged": 0.0}.get(status),
                              low_confidence=status in ("partial", "diverged"))


def san(state):
    if state is None:
        return None
    finding = lambda kind: Finding(check="c", kind=kind, message=f"{kind} finding")        # noqa: E731
    return {
        "clean": SanityReport(results=[CheckResult(check="c", outcome="pass")]),
        "not_checked": SanityReport(results=[CheckResult(check="c", outcome="skip", reason="x")]),
        "suspicious": SanityReport(results=[CheckResult(check="c", outcome="flag", findings=[finding("suspicious")])]),
        "impossible": SanityReport(results=[CheckResult(check="c", outcome="flag", findings=[finding("impossible")])]),
    }[state]


def agr(state):
    if state is None:
        return None
    return {
        "agree": AgreementReport(status="agree"),
        "agree_weak": AgreementReport(status="agree", same_model=True),
        "partial": AgreementReport(status="partial", description="ties"),
        "skipped": AgreementReport(status="skipped", reason="simple"),
        "not_compared": AgreementReport(status="not_compared", reason="failed"),
        "diverge": AgreementReport(status="diverge", description="1 vs 2"),
    }[state]


def report(v="aligned", s="clean", a="skipped", sql=SIMPLE, repaired=False, after_error=False, cov=None, cfg=CFG):
    inp = ConfidenceInputs(question="q", sql=sql, tables_used=["orders"], verification=ver(v), sanity=san(s),
                           agreement=agr(a), repaired=repaired, repaired_after_error=after_error)
    from text2sql.validation.structure import complexity
    needs = bool([k for k in complexity(sql) if k in ["join", "subquery", "cte", "set_operation", "window", "multiple_aggregates", "having"]])
    return combine(votes_from(inp, cov or CoverageInfo(available=True, used=["orders"]), cfg), needs, cfg)


# ================================================================== the band rules
@pytest.mark.parametrize("kwargs, band", [
    (dict(), "high"),                                                             # simple, everything fine
    (dict(sql=COMPLEX, a="agree"), "high"),
    (dict(sql=COMPLEX, a="agree_weak"), "high"),                                  # same-model agreement still counts
    (dict(sql=COMPLEX, a="partial"), "high"),                                     # top-N ties agree
    (dict(sql=COMPLEX, a="skipped"), "medium"),                                   # complex but no second query ran
    (dict(sql=COMPLEX, a=None), "medium"),
    (dict(sql=COMPLEX, a="not_compared"), "medium"),                              # attempted and failed
    (dict(sql=COMPLEX, a="diverge"), "medium"),                                   # a divergence alone: "check this"
    (dict(a="diverge"), "medium"),
    (dict(a="diverge", s="suspicious"), "low"),                                   # ... with a second objection: low
    (dict(a="diverge", v="partial"), "low"),
    (dict(v="partial"), "medium"),
    (dict(v="diverged"), "low"),
    (dict(v="unverified"), "medium"),                                             # missing is not a pass
    (dict(v=None), "medium"),
    (dict(s="suspicious"), "medium"),
    (dict(s="impossible"), "low"),
    (dict(s="not_checked"), "high"),                                              # free checks that did not run do not cap
    (dict(repaired=True), "medium"),
    (dict(after_error=True), "medium"),
    (dict(v="unverified", s="impossible"), "low"),                                # a veto beats everything
    (dict(v="aligned", s="clean", a="diverge", sql=COMPLEX), "medium"),   # support cannot lift a divergence to high
    (dict(a="not_compared"), "high"),                                             # simple query: nothing needed it
])
def test_band_rules(kwargs, band):
    assert report(**kwargs).band == band


def test_reasons_name_the_evidence():
    assert "impossible finding" in report(s="impossible").reason
    assert "1 vs 2" in report(a="diverge").reason
    assert "could not be checked" in report(v="unverified").reason
    assert "no independent second query" in report(sql=COMPLEX, a="skipped").reason.replace("A complex query that no independent second query confirmed", "no independent second query")
    assert report().reason == "Every available check supports this answer."


def test_a_missing_verification_is_never_high_whatever_else_says():
    for s, a, sql, rep in itertools.product(["clean", "not_checked", None], ["agree", "skipped", None, "partial"], [SIMPLE, COMPLEX], [False, True]):
        for v in (None, "unverified"):
            assert report(v=v, s=s, a=a, sql=sql, repaired=rep).band != "high"


def test_a_clean_sanity_report_is_neutral_not_support():
    votes = {v.signal: v.vote for v in votes_from(
        ConfidenceInputs(question="q", sql=SIMPLE, tables_used=["orders"], verification=ver("aligned"), sanity=san("clean"),
                         agreement=agr("skipped")), CoverageInfo(available=True), CFG)}
    assert votes["sanity"] == "neutral" and votes["verification"] == "strong_support" and votes["agreement"] == "neutral"
    # so a sanity pass alone adds nothing to the score
    assert report(s="clean").score == report(s="not_checked").score


def test_agreement_flavours():
    votes = lambda state, cfg=CFG: {v.signal: v.vote for v in votes_from(ConfidenceInputs(question="q", sql=SIMPLE, tables_used=[], agreement=agr(state)), None, cfg)}["agreement"]  # noqa: E731
    assert votes("agree") == "strong_support" and votes("agree_weak") == "weak_support" and votes("partial") == "weak_support"
    assert votes("skipped") == "neutral" and votes("not_compared") == "missing"
    assert votes("diverge") == "weak_contradicts" and votes("diverge", HARD) == "contradicts"
    same_structure = AgreementReport(status="agree", same_structure=True)
    inp = ConfidenceInputs(question="q", sql=SIMPLE, tables_used=[], agreement=same_structure)
    assert {v.signal: v.vote for v in votes_from(inp, None, CFG)}["agreement"] == "weak_support"


def test_diverge_alone_is_low_only_under_the_hard_mapping():
    assert report(a="diverge", cfg=HARD).band == "low" and report(a="diverge").band == "medium"
    assert report(a="diverge", sql=COMPLEX, cfg=HARD).band == "low"
    for kw in (dict(s="suspicious"), dict(v="partial"), dict(repaired=True), dict(s="impossible")):
        assert report(a="diverge", **kw).band == "low", kw                        # escalates with company
    assert report(a="diverge", s="clean", v="aligned").band == "medium"
    assert report(a="diverge", v="unverified").band == "medium"                  # a missing signal is not an objection


def test_coverage_is_informational_unless_switched_on():
    odd = CoverageInfo(available=True, used=["orders", "suppliers"], unexpected=["suppliers"])
    assert report(cov=odd).band == "high"
    on = CFG.model_copy(update={"coverage_votes": True})
    assert report(cov=odd, cfg=on).band == "medium"
    assert report(cov=CoverageInfo(available=True), cfg=on).band == "high"
    assert report(cov=CoverageInfo(available=False)).band == "high"                 # no filter: no signal, no penalty


def test_self_confidence_is_recorded_but_never_used():
    scorer = ConfidenceScorer(None, CFG)
    lo = scorer.score(ConfidenceInputs(question="q", sql=SIMPLE, tables_used=["orders"], verification=ver("aligned"),
                                       sanity=san("clean"), self_confidence=0.01))
    hi = scorer.score(ConfidenceInputs(question="q", sql=SIMPLE, tables_used=["orders"], verification=ver("aligned"),
                                       sanity=san("clean"), self_confidence=0.99))
    assert (lo.band, lo.score) == (hi.band, hi.score) and lo.self_confidence == 0.01 and hi.self_confidence == 0.99


def test_repair_penalty_can_be_switched_off():
    off = CFG.model_copy(update={"repair_penalty": False})
    assert report(repaired=True, cfg=off).band == "high"


# ================================================================== exhaustive properties
VER = ["aligned", "unverified", "partial", "diverged"]            # best -> worst
SAN = ["clean", "not_checked", "suspicious", "impossible"]
AGR = ["agree", "agree_weak", "partial", "skipped", "not_compared", "diverge"]
GRID = list(itertools.product([SIMPLE, COMPLEX], VER, SAN, AGR, [False, True], [False, True]))   # 768 states


def _eval(sql, v, s, a, rep, odd, cfg):
    cov = CoverageInfo(available=True, used=["orders"], unexpected=["x"] if odd else [])
    return report(v=v, s=s, a=a, sql=sql, repaired=rep, cov=cov, cfg=cfg)


@pytest.mark.parametrize("mapping", ["weak_then_escalate", "contradicts"])
def test_worsening_any_signal_never_raises_the_band_or_the_score(mapping):
    on = CFG.model_copy(update={"coverage_votes": True, "diverge": mapping})
    checked = 0
    for sql, v, s, a, rep, odd in GRID:
        base = _eval(sql, v, s, a, rep, odd, on)
        steps = []
        for chain, idx, pos in ((VER, 1, VER.index(v)), (SAN, 2, SAN.index(s)), (AGR, 3, AGR.index(a))):
            if pos + 1 < len(chain):
                steps.append((idx, chain[pos + 1]))
        args = [sql, v, s, a, rep, odd]
        for idx, worse in steps:
            w = list(args)
            w[idx] = worse
            worse_rep = _eval(*w, on)
            assert RANK[worse_rep.band] <= RANK[base.band], (args, w)
            assert worse_rep.score <= base.score + 1e-9, (args, w)
            checked += 1
        for idx, flag in ((4, True), (5, True)):                       # repairs / odd coverage: False -> True is worse
            if not args[idx]:
                w = list(args)
                w[idx] = flag
                worse_rep = _eval(*w, on)
                assert RANK[worse_rep.band] <= RANK[base.band] and worse_rep.score <= base.score + 1e-9, (args, w)
                checked += 1
    assert checked == 2560                                            # every single-step worsening of every state, none sampled


def test_every_high_score_is_above_every_medium_above_every_low():
    for cfg in (CFG, HARD, CFG.model_copy(update={"coverage_votes": True})):
        scores = {"high": [], "medium": [], "low": []}
        for sql, v, s, a, rep, odd in GRID:
            r = _eval(sql, v, s, a, rep, odd, cfg)
            scores[r.band].append(r.score)
        assert all(scores.values())                                   # every band is reachable
        assert min(scores["high"]) > max(scores["medium"]) and min(scores["medium"]) > max(scores["low"])
        assert all(0 <= x <= 1 for xs in scores.values() for x in xs)


def test_support_can_never_outvote_a_contradiction():
    for sql, v, s, a, rep, odd in GRID:
        vs = {"verification": ver(v), "sanity": san(s)}
        if (vs["verification"] and vs["verification"].status == "diverged") or (vs["sanity"] and vs["sanity"].findings
                and any(f.kind == "impossible" for f in vs["sanity"].findings)):
            assert _eval(sql, v, s, a, rep, odd, CFG).band == "low"
        if a == "diverge":                                                         # never high, and low under the hard mapping
            assert _eval(sql, v, s, a, rep, odd, CFG).band != "high"
            assert _eval(sql, v, s, a, rep, odd, HARD).band == "low"


# ================================================================== config + failure behaviour
def test_config_rejects_overlapping_bands_and_typos(tmp_path):
    bad = tmp_path / "c.yaml"
    bad.write_text("score: {low: 0.1, medium: 0.15, high: 0.7, support_step: 0.05}\n")
    with pytest.raises(ValueError, match="overlap"):
        load_confidence_config(bad)
    bad.write_text("diverge: maybe\n")
    with pytest.raises(ValidationError):
        load_confidence_config(bad)
    bad.write_text("verificaton_required_for_high: false\n")
    with pytest.raises(ValidationError):
        load_confidence_config(bad)


def test_a_crash_is_unknown_never_high():
    scorer = ConfidenceScorer(None, CFG)
    broken = ConfidenceInputs(question="q", sql=SIMPLE, tables_used=[], verification=object())      # no .status
    r = scorer.score(broken)
    assert r.band == "unknown" and r.score is None and "could not be computed" in r.reason
    garbage = ConfidenceInputs(question="q", sql="SELEC (", tables_used=[], verification=ver("aligned"))
    assert scorer.score(garbage).band in ("high", "medium", "low")        # unparseable SQL has no complexity: must not crash


def test_report_is_json_safe():
    r = report(sql=COMPLEX, a="agree")
    d = json.loads(json.dumps(r.model_dump(mode="json"), allow_nan=False))
    assert d["band"] == "high" and d["needs_agreement"] is True and {s["signal"] for s in d["signals"]} >= {"verification", "agreement"}


# ================================================================== schema coverage on the real filter
@pytest.fixture(scope="module")
def layer():
    return load_semantic_layer("config/semantic_layer.yaml")


@pytest.fixture(scope="module")
def builder(schema, layer):
    return PromptBuilder(schema, layer, load_examples("config/few_shot_examples.yaml"))


@pytest.fixture(scope="module")
def flt(schema, layer, builder):
    return SchemaFilter(schema, layer, default_embedder(), builder=builder)


@pytest.mark.parametrize("question, used, unexpected, unused", [
    ("How many orders were placed in March 2025?", ["orders"], [], []),
    ("What is the average rating of Audio products?", ["reviews", "products", "categories"], [], []),     # bridge tables
    ("How many orders were placed in March 2025?", ["orders", "suppliers"], ["suppliers"], []),
    ("How many refunds were issued in 2024?", ["orders"], [], ["refunds"]),                              # named but unused
    ("How many refunds were issued in 2024?", ["refunds"], [], []),
    ("Which customers received refunds?", ["orders"], [], ["customers", "refunds"]),                       # a table that connects two named ones
    ("Which customers received refunds?", ["customers", "orders", "refunds"], [], []),
    ("Which customers received refunds?", ["customers", "refunds", "suppliers"], ["suppliers"], []),
])
def test_schema_coverage(flt, question, used, unexpected, unused):
    cov = ConfidenceScorer(flt, CFG).coverage(question, used)
    assert cov.available and cov.unexpected == unexpected and cov.mentioned_unused == unused


def test_coverage_without_a_filter_is_unavailable_not_fine():
    cov = ConfidenceScorer(None, CFG).coverage("q", ["orders"])
    assert not cov.available and cov.summary == "no schema filter configured"
    votes = {v.signal: v.vote for v in votes_from(ConfidenceInputs(question="q", sql=SIMPLE, tables_used=["orders"]), cov, CFG)}
    assert votes["coverage"] == "missing"


def test_select_is_unchanged_by_the_evidence_refactor(flt):
    sel = flt.select("How many refunds were issued in 2024?")
    assert sel.tables and "refunds" in sel.tables
    reasons, scores, ranked, best = flt.evidence("How many refunds were issued in 2024?")
    assert ranked[0] in scores and best == scores[ranked[0]] and "refunds" in reasons


# ================================================================== pipeline integration
class AngleEmbedder:
    model_name = "fake"

    def __init__(self, angles=None):
        self.angles = angles or {}

    def embed_query(self, text):
        a = self.angles.get(text, 0.0)
        return np.array([math.cos(a), math.sin(a)], dtype=np.float32)

    def embed_documents(self, texts):
        return np.stack([self.embed_query(t) for t in texts])


def gen_reply(sql):
    return {"sql": sql, "explanation": "t", "tables_used": ["orders"], "columns_used": [], "self_confidence": 0.8,
            "assumptions": [], "cannot_answer": ""}


BT = {"question": "Count of orders", "metric": "count", "filters": [], "grouping": [], "ordering": "", "limit": ""}


@pytest.fixture()
def pipe(reader, schema, layer, builder, flt, tmp_path):
    def factory(first_sql, alt_sql=None, with_verifier=True, with_validator=False, with_scorer=True, sim=0.95):
        def responder(purpose, system, user):
            if purpose == "generate_sql" or purpose == "repair_sql":
                return gen_reply(first_sql)
            if purpose == "alternative_sql":
                return gen_reply(alt_sql)
            if purpose == "backtranslate_sql":
                return BT
            if purpose == "judge_alignment":
                return {"verdict": "aligned", "mismatches": [], "reason": "ok"}
            raise AssertionError(purpose)
        fake = FakeLLM(responder, model="m1")
        gen = SQLGenerator(fake, builder, reader, schema, schema_filter=flt)
        guard = Guardrail(schema, reader, audit=AuditLog(tmp_path / "g.jsonl"))
        checker = SanityChecker(schema, layer)
        verifier = SQLVerifier(fake, schema, layer, AngleEmbedder({"Count of orders": math.acos(sim)})) if with_verifier else None
        validator = MultiQueryValidator(AlternativeGenerator(gen), guard, reader, sanity=checker) if with_validator else None
        scorer = ConfidenceScorer(flt, CFG) if with_scorer else None
        p = QueryPipeline(gen, guard, reader, audit=AuditLog(tmp_path / "q.jsonl"), sanity=checker, verifier=verifier,
                          validator=validator, confidence=scorer)
        p.tmp = tmp_path
        return p
    return factory


def test_pipeline_high_for_a_verified_simple_query(pipe):
    p = pipe(SIMPLE)
    r = p.run("How many orders are there?")
    c = r.confidence
    assert r.outcome == "ok" and c.band == "high" and c.score == pytest.approx(0.75) and r.warnings == []
    assert {s.signal: s.vote for s in c.signals} == {"syntax": "neutral", "verification": "strong_support", "sanity": "neutral",
                                                     "agreement": "neutral", "coverage": "neutral"}
    assert c.self_confidence == 0.8
    line = AuditLog(p.tmp / "q.jsonl").read()[0]["confidence"]
    assert line["band"] == "high" and line["signals"]["verification"] == "strong_support"


def test_pipeline_medium_when_verification_is_missing(pipe):
    r = pipe(SIMPLE, with_verifier=False).run("How many orders are there?")
    assert r.confidence.band == "medium" and "could not be checked" in r.confidence.reason and r.confidence.caps == ["verification"]


def test_pipeline_complex_query_needs_the_second_query(pipe):
    first = "SELECT SUM(o.total_amount) AS s FROM orders o JOIN customers c ON c.id = o.customer_id"
    alt = "SELECT SUM(total_amount) AS s FROM orders WHERE customer_id IN (SELECT id FROM customers)"
    assert pipe(first, alt, with_validator=False).run("total").confidence.band == "medium"
    r = pipe(first, alt, with_validator=True).run("total")
    assert r.agreement.status == "agree" and r.confidence.band == "high" and r.confidence.needs_agreement


def test_pipeline_low_band_adds_a_leading_warning_but_returns_rows(pipe):
    r = pipe("SELECT COUNT(*) AS n FROM orders WHERE order_date >= DATE '2026-03-01'").run("How many orders in 2026?")
    assert r.outcome == "ok" and r.rows == [[0]] and r.confidence.band == "low"
    assert r.warnings[0].startswith("Low confidence: Something looks wrong") and "can match this filter" in r.warnings[0]


def test_only_ok_outcomes_get_a_confidence(pipe):
    blocked = pipe("SELECT COUNT(*) AS n FROM orders a CROSS JOIN customers b").run("q")
    failed = pipe("SELECT id / (id - id) AS x FROM orders").run("q")
    assert blocked.outcome == "blocked" and blocked.confidence is None
    assert failed.outcome == "execution_error" and failed.confidence is None


def test_a_crashing_scorer_is_unknown_not_high(pipe, monkeypatch):
    p = pipe(SIMPLE)
    monkeypatch.setattr(p.confidence, "score", lambda inp: (_ for _ in ()).throw(RuntimeError("boom")))
    r = p.run("How many orders are there?")
    assert r.outcome == "ok" and r.confidence.band == "unknown" and r.confidence.score is None


def test_pipeline_without_a_scorer_is_unchanged(pipe):
    assert pipe(SIMPLE, with_scorer=False).run("q").confidence is None


def test_response_with_confidence_is_json_safe(pipe):
    d = json.loads(json.dumps(pipe(SIMPLE).run("How many orders are there?").model_dump(mode="json"), allow_nan=False))
    assert d["confidence"]["band"] == "high" and "frame" not in d


def test_a_used_table_that_connects_other_used_tables_is_not_unexpected():
    """Rule 2 of the coverage check, isolated with a stub graph: c links a and d, the question points only at a."""
    from types import SimpleNamespace

    def bridges(tables):
        return {"c"} if {"a", "d"} <= set(tables) and "c" not in tables else set()

    stub = SimpleNamespace(evidence=lambda q: ({"a": ["lexical: table name 'a'"]}, {}, ["a"], 0.0),
                           graph=SimpleNamespace(bridge_tables=bridges))
    cov = ConfidenceScorer(stub, CFG).coverage("q", ["a", "c", "d"])
    assert cov.unexpected == ["d"] and cov.mentioned_unused == []
