"""Turn user feedback into REVIEW candidates (Step 15). It never edits a live file.

The spec's flywheel ("correct results become new few-shot examples, incorrect ones become eval
cases") has two ways to go wrong, and this module is the guard against both:
  * POISONING: a thumbs-up on a subtly wrong query would teach the model that query. So a "correct"
    query is only a CANDIDATE, and only if it re-passes every check now (parses, guardrail allows it,
    it compiles, it returns data, it was not low-confidence, it is not a duplicate).
  * CONTAMINATION: a question must never be both a prompt example and an eval case (decision D9).
    A candidate whose question is already in the golden set, the tuning sets or the few-shot examples
    is rejected, and one question can only ever be in ONE of the two output lists.
`config/few_shot_examples.yaml` and `config/golden_set.yaml` are changed only by a human, by hand.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from text2sql.evaluation.golden import load_golden, normalise_question, other_labelled_questions
from text2sql.generation.sql_analysis import analyze_sql
from text2sql.guardrails import Guardrail
from text2sql.schema.models import SchemaInfo

CANDIDATE_NOTE = "from user feedback; REVIEW by hand before copying anywhere"


@dataclass
class CandidateSet:
    eval_cases: list[dict[str, Any]] = field(default_factory=list)
    few_shot: list[dict[str, Any]] = field(default_factory=list)
    rejected: list[tuple[str, str]] = field(default_factory=list)     # (query_id, reason)


def _sql_of(resp: dict) -> str | None:
    return (resp.get("sql_generated") or "").strip().rstrip(";") or None


def few_shot_problems(rec: dict, schema: SchemaInfo, guardrail: Guardrail, check_sql, blocked_questions: set[str]) -> list[str]:
    """Every reason this 'correct' record must NOT become a few-shot candidate (empty list = it qualifies)."""
    resp, problems = rec["response"], []
    q = (rec.get("question") or "").strip()
    sql = _sql_of(resp)
    if not q or not sql:
        return ["no question or no SQL"]
    if resp.get("outcome") != "ok":
        problems.append(f"outcome was {resp.get('outcome')!r}, not ok")
    if (resp.get("confidence") or {}).get("band") == "low":
        problems.append("the answer had low confidence")
    if not resp.get("row_count"):
        problems.append("it returned no rows")
    if normalise_question(q) in blocked_questions:
        problems.append("the question is already a prompt example, tuning item or golden case (decision D9)")
    if len(q) > 300:
        problems.append("question is too long to be a good example")
    a = analyze_sql(sql, schema)
    if not a.ok:
        problems.append("does not analyse: " + "; ".join(a.errors)[:100])
        return problems
    d = guardrail.check(sql, source="feedback-candidate")
    if not d.allowed:
        problems.append("the guardrail blocks it: " + "; ".join(d.blocked_reasons)[:100])
    elif (err := check_sql(sql)):
        problems.append(f"does not compile: {err[:100]}")
    if "orders" in a.tables and re.search(r"\bstatus\b", sql, re.I):
        problems.append("filters on orders.status: examples must not, so the casing trap stays measurable (Step 2 decision b)")
    return problems


def build_candidates(records: list[dict], schema: SchemaInfo, guardrail: Guardrail, check_sql,
                     existing_few_shot: set[str] | None = None) -> CandidateSet:
    """`records` come from HistoryStore.all_feedback(). `check_sql(sql) -> error | None` is the EXPLAIN check."""
    out = CandidateSet()
    golden = {normalise_question(c.question) for c in load_golden()}
    blocked = set(golden) | (existing_few_shot or set())
    for qs in other_labelled_questions().values():
        blocked |= qs

    by_q: dict[str, list[dict]] = {}
    for r in records:
        if (r.get("question") or "").strip():
            by_q.setdefault(normalise_question(r["question"]), []).append(r)
        else:
            out.rejected.append((r["query_id"], "no question to attach the feedback to"))
    for nq, recs in by_q.items():
        verdicts = {r["verdict"] for r in recs}
        if len(verdicts) > 1:                                   # one question, opposite verdicts: trust neither
            out.rejected += [(r["query_id"], "conflicting feedback on the same question") for r in recs]
            continue
        rec = recs[-1]                                          # the most recent feedback
        resp = rec["response"]
        if rec["verdict"] == "incorrect":
            if nq in golden:
                out.rejected.append((rec["query_id"], "already in the golden set"))
                continue
            case = {"id": f"fb-{rec['query_id']}", "question": rec["question"], "model_sql": _sql_of(resp),
                    "outcome": resp.get("outcome"), "confidence_band": (resp.get("confidence") or {}).get("band"),
                    "comment": rec.get("comment"), "corrected_sql": rec.get("corrected_sql"),
                    "note": CANDIDATE_NOTE + "; a reference SQL must be written and verified before it joins the golden set"}
            out.eval_cases.append(case)
        else:
            problems = few_shot_problems(rec, schema, guardrail, check_sql, blocked)
            if problems:
                out.rejected.append((rec["query_id"], "; ".join(problems)))
                continue
            a = analyze_sql(_sql_of(resp), schema)
            out.few_shot.append({"id": f"fb-{rec['query_id']}", "question": rec["question"].strip(),
                                 "tables": sorted(a.tables), "notes": CANDIDATE_NOTE, "sql": _sql_of(resp) + ";"})
    assert not ({normalise_question(c["question"]) for c in out.eval_cases} & {normalise_question(c["question"]) for c in out.few_shot})
    return out


def write_candidates(c: CandidateSet, directory: str | Path = "config/feedback") -> dict[str, Path]:
    """Write review files. These are NOT read by any code path that builds prompts or runs the eval."""
    d = Path(directory)
    d.mkdir(parents=True, exist_ok=True)
    paths = {"eval": d / "eval_candidates.yaml", "few_shot": d / "few_shot_candidates.yaml", "rejected": d / "rejected.yaml"}
    header = "# REVIEW FILE written by scripts/export_feedback.py. Nothing reads this automatically.\n"
    paths["eval"].write_text(header + yaml.safe_dump({"cases": c.eval_cases}, sort_keys=False, allow_unicode=True))
    paths["few_shot"].write_text(header + yaml.safe_dump({"examples": c.few_shot}, sort_keys=False, allow_unicode=True))
    paths["rejected"].write_text(header + yaml.safe_dump({"rejected": [{"query_id": q, "reason": r} for q, r in c.rejected]}, sort_keys=False))
    return paths
