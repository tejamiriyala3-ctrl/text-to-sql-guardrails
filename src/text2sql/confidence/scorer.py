"""ConfidenceScorer: the Step 9-11 signals in, a band + the evidence out.

    votes_from(...)   one vote per signal (pure)
    combine(...)      the band rules (pure; the pipeline and the measurement script both call it)
    ConfidenceScorer  adds the schema-coverage signal (one local embedding) and never raises

Principles (each is tested):
  * a MISSING signal is never a pass: with verification missing the best band is medium;
  * a strong contradiction caps the band whatever else says; support cannot outvote it;
  * worsening any one signal can never raise the band (checked exhaustively);
  * a crash yields band "unknown", never "high".
Sanity "clean" is NEUTRAL, not support: it flagged 24 of 96 wrong answers, so silence says little.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any

from text2sql.confidence.models import (
    Band, ConfidenceConfig, ConfidenceReport, CoverageInfo, SignalVote, Vote, load_confidence_config,
)
from text2sql.validation.structure import complexity

log = logging.getLogger(__name__)

_RANK = {"low": 0, "medium": 1, "high": 2}


@dataclass
class ConfidenceInputs:
    question: str
    sql: str                              # the model's SQL
    tables_used: list[str]
    verification: Any = None              # VerificationResult | None
    sanity: Any = None                    # SanityReport | None
    agreement: Any = None                 # AgreementReport | None
    repaired: bool = False                # the generator needed a repair for a failed check
    repaired_after_error: bool = False    # a database error forced a rewrite
    self_confidence: float | None = None
    complex_kinds: list[str] = field(default_factory=list)   # trigger kinds present in `sql`; filled by the scorer


# ------------------------------------------------------------------ votes
def votes_from(inp: ConfidenceInputs, coverage: CoverageInfo | None, cfg: ConfidenceConfig) -> list[SignalVote]:
    out: list[SignalVote] = [SignalVote(signal="syntax", vote="neutral",
                                        detail="the SQL parsed, matched the schema and compiled (a precondition)")]

    # ---- verification (Step 9)
    v = inp.verification
    if v is None or v.status == "unverified":
        out.append(SignalVote(signal="verification", vote="missing",
                              detail=(v.reason if v else "not run") or "could not be checked"))
    else:
        vote: Vote = {"aligned": "strong_support", "partial": "weak_contradicts", "diverged": "contradicts"}[v.status]
        out.append(SignalVote(signal="verification", vote=vote, detail=v.summary or v.reason))

    # ---- sanity (Step 10): a veto signal, never support
    s = inp.sanity
    if s is None or s.status == "not_checked":
        out.append(SignalVote(signal="sanity", vote="missing", detail="result checks did not run"))
    elif s.findings:
        kinds = {f.kind for f in s.findings}
        out.append(SignalVote(signal="sanity", vote="contradicts" if "impossible" in kinds else "weak_contradicts",
                              detail="; ".join(f.message for f in s.findings[:2])))
    else:
        out.append(SignalVote(signal="sanity", vote="neutral", detail="no impossible or suspicious result found"))

    # ---- agreement (Step 11)
    a = inp.agreement
    if a is None or a.status == "skipped":
        out.append(SignalVote(signal="agreement", vote="neutral", detail=(a.reason if a else "") or "no second query"))
    elif a.status == "agree":
        weak = a.same_model or a.same_structure
        why = " (weaker: " + ("same model" if a.same_model else "same structure") + ")" if weak else ""
        out.append(SignalVote(signal="agreement", vote="weak_support" if weak else "strong_support",
                              detail="an independent second query returned the same data" + why))
    elif a.status == "partial":     # top-N ties: the numbers matched, only labels at the boundary differ
        out.append(SignalVote(signal="agreement", vote="weak_support", detail="same values; " + a.description))
    elif a.status == "diverge":
        vote = "contradicts" if cfg.diverge == "contradicts" else "weak_contradicts"
        out.append(SignalVote(signal="agreement", vote=vote, detail=a.description))
    else:  # not_compared: a check was attempted and failed
        out.append(SignalVote(signal="agreement", vote="missing", detail=a.reason))

    # ---- schema coverage (informational unless coverage_votes)
    if coverage is None or not coverage.available:
        out.append(SignalVote(signal="coverage", vote="missing", detail="no schema filter"))
    elif cfg.coverage_votes and coverage.unexpected:
        out.append(SignalVote(signal="coverage", vote="weak_contradicts", detail=coverage.summary))
    else:
        out.append(SignalVote(signal="coverage", vote="neutral", detail=coverage.summary))

    # ---- repairs
    repaired = inp.repaired or inp.repaired_after_error
    if cfg.repair_penalty and repaired:
        out.append(SignalVote(signal="repairs", vote="weak_contradicts",
                              detail="the first query needed a repair" + (" after a database error" if inp.repaired_after_error else "")))
    return out


# ------------------------------------------------------------------ the band rules
def combine(votes: list[SignalVote], needs_agreement: bool, cfg: ConfidenceConfig) -> ConfidenceReport:
    by = {v.signal: v for v in votes}
    contradicts = [v for v in votes if v.vote == "contradicts"]
    weak = [v for v in votes if v.vote == "weak_contradicts"]
    supports = [v for v in votes if v.vote in ("strong_support", "weak_support")]
    caps: list[str] = []

    # divergence alone may be only "check this"; escalate when anything else also objects
    if cfg.diverge == "weak_then_escalate":
        others = [v for v in votes if v.vote in ("contradicts", "weak_contradicts") and v.signal != "agreement"]
        div = by.get("agreement")
        if div and div.vote == "weak_contradicts" and others:
            contradicts, weak = [div], [w for w in weak if w is not div]
            caps.append("a second query disagreed and another signal objected too")

    def line(vs: list[SignalVote]) -> str:
        return "; ".join(f"{v.signal}: {v.detail}" if v.detail else v.signal for v in vs)

    if contradicts:
        band: Band = "low"
        reason = "Something looks wrong: " + line(contradicts)
        caps = caps or [v.signal for v in contradicts]
    elif weak:
        band = "medium"
        reason = "Some evidence against: " + line(weak)
        caps = [v.signal for v in weak]
    else:
        band, reason = "high", "Every available check supports this answer."
        ver = by.get("verification")
        if cfg.verification_required_for_high and (ver is None or ver.vote != "strong_support"):
            band, reason = "medium", "The answer could not be checked against your question (" + (ver.detail if ver else "no verification") + ")."
            caps.append("verification")
        ag = by.get("agreement")
        if (band == "high" and needs_agreement and cfg.complex_requires_agreement
                and (ag is None or ag.vote not in ("strong_support", "weak_support"))):
            band = "medium"
            reason = "A complex query that no independent second query confirmed" + (f" ({ag.detail})." if ag and ag.detail else ".")
            caps.append("agreement")

    n = min(len(supports), cfg.score.max_supports)
    score = round(getattr(cfg.score, band) + cfg.score.support_step * n, 4)
    return ConfidenceReport(band=band, score=score, reason=reason, signals=votes, caps=caps,
                            needs_agreement=needs_agreement)


# ------------------------------------------------------------------ the scorer
class ConfidenceScorer:
    def __init__(self, schema_filter=None, config: ConfidenceConfig | None = None, trigger_kinds: list[str] | None = None):
        self.config = config or load_confidence_config()
        self.filter = schema_filter
        if trigger_kinds is None:
            from text2sql.validation import load_validation_config
            trigger_kinds = load_validation_config().trigger.complexity
        self.trigger_kinds = list(trigger_kinds)

    def coverage(self, question: str, tables_used: list[str]) -> CoverageInfo:
        """Which tables does the question point at, and does the SQL read those? Uses Step 3's evidence
        (exact mentions, glossary, semantic top-k) plus the bridge tables that connect them, so a join
        table the question never names is not called unexpected."""
        if self.filter is None:
            return CoverageInfo(available=False, used=sorted(tables_used))
        reasons, _scores, _ranked, _best = self.filter.evidence(question)
        used = set(tables_used)
        pointed = set(reasons)
        plausible = pointed | self.filter.graph.bridge_tables(pointed)
        unexpected = sorted(t for t in used - plausible if t not in self.filter.graph.bridge_tables(used - {t}))
        lexical = {t for t, rs in reasons.items() if any(r.startswith("lexical") for r in rs)}
        return CoverageInfo(available=True, used=sorted(used), unexpected=unexpected,
                            mentioned_unused=sorted(lexical - used))

    def score(self, inp: ConfidenceInputs) -> ConfidenceReport:
        """Never raises; a failure is reported as band 'unknown' (which no caller may treat as high)."""
        try:
            inp.complex_kinds = [k for k in complexity(inp.sql) if k in self.trigger_kinds]
            cov = self.coverage(inp.question, inp.tables_used)
            votes = votes_from(inp, cov, self.config)
            rep = combine(votes, bool(inp.complex_kinds), self.config)
            return rep.model_copy(update={"self_confidence": inp.self_confidence})
        except Exception as exc:  # noqa: BLE001
            log.exception("confidence scoring crashed")
            return ConfidenceReport(band="unknown", score=None, reason=f"confidence could not be computed ({type(exc).__name__})")


def build_confidence_scorer(generator) -> ConfidenceScorer:
    return ConfidenceScorer(generator.schema_filter)
