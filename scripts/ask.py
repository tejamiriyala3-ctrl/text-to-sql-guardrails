"""Ask the database a question end to end: triage -> generate -> guardrail -> sandboxed run.

    python scripts/ask.py "How many orders were placed in March 2025?"
    python scripts/ask.py "What was revenue last quarter?" --pick 2
    python scripts/ask.py "..." --json        # the full response as JSON (what the API will return)
"""
from __future__ import annotations

import argparse
import json

from sqlalchemy import create_engine

from text2sql.config import get_database_url
from text2sql.execution import QueryResponse, build_pipeline
from text2sql.llm import OpenRouterLLM
from text2sql.sandbox import create_reader_engine
from text2sql.schema import extract_schema


def show(r: QueryResponse, max_rows: int = 15) -> None:
    print(f"outcome: {r.outcome}   {r.message}")
    if r.confidence:
        c = r.confidence
        print(f"CONFIDENCE: {c.band.upper()}" + (f"  (ordinal score {c.score}, not a probability)" if c.score is not None else "")
              + f"\n  {c.reason}")
        print("  evidence: " + ", ".join(f"{sv.signal}={sv.vote}" for sv in c.signals))
    print(f"request {r.request_id}   model {r.model}   llm_calls {r.llm_calls}"
          f"{'   (repaired after a database error)' if r.repaired_after_error else ''}")
    if r.sql_generated:
        print("\nSQL the model wrote:\n  " + r.sql_generated.replace("\n", "\n  "))
    if r.sql_executed and r.sql_executed != r.sql_generated:
        print("\nSQL that actually ran (after the guardrail):\n  " + r.sql_executed.replace("\n", "\n  "))
    if r.explanation:
        print(f"\nexplanation: {r.explanation}")
    for a in r.assumptions:
        print(f"assumption: {a}")
    for w in r.warnings:
        print(f"warning: {w}")
    for b in r.blocked_reasons:
        print(f"blocked: {b}")
    if r.error:
        print(f"error: {r.error.kind} ({r.error.sqlstate}) {r.error.message}"
              f"{'   <-- SECURITY SIGNAL' if r.error.security_signal else ''}")
    if r.columns:
        print(f"\n{r.row_count} row(s){' (truncated at ' + str(r.row_cap) + ')' if r.truncated else ''}:")
        print(r.frame.head(max_rows).to_string(index=False))
    if r.sanity:
        sa = r.sanity
        print(f"\nresult checks: {sa.status}   ran {sa.checks_run}, passed {sa.passed}, flagged {sa.flagged}, "
              f"skipped {sa.skipped}" + (f"   pass rate {sa.pass_rate}" if sa.pass_rate is not None else ""))
        for f in sa.findings:
            print(f"  {f.kind}: {f.message}")
    if r.agreement and r.agreement.status != "skipped":
        ag = r.agreement
        print(f"\nsecond query: {ag.status}   ({ag.trigger})" + ("   SAME MODEL" if ag.same_model else f"   model {ag.alt_model}")
              + ("   same structure" if ag.same_structure else ""))
        if ag.alt_sql:
            print("  " + ag.alt_sql.replace("\n", "\n  "))
        if ag.description or ag.reason:
            print(f"  {ag.description or ag.reason}")
        if ag.alt_rows:
            print(f"  its result: {ag.alt_rows[:5]}")
    if r.verification:
        v = r.verification
        print(f"\nverification: {v.status}" + (f" (similarity {v.similarity})" if v.similarity is not None else "")
              + (f"   judge used" if v.judge_used else ""))
        if v.back_translation:
            print(f"  the SQL reads as: {v.back_translation.question}")
        for c in v.conflicts:
            print(f"  conflict: {c}")
        for m in v.mismatches:
            print(f"  {m.severity} {m.aspect}: asked {m.asked!r}, SQL {m.sql_does!r}")
        print(f"  {v.reason}")
    if r.plan_text:
        print("\nplan (estimate):\n  " + r.plan_text.replace("\n", "\n  "))
    t = r.timings
    print(f"\ntimings ms: generation {t.generation_ms}  guardrail {t.guardrail_ms}  "
          f"execution {t.execution_ms}  sanity {t.sanity_ms}  verification {t.verification_ms}  second query {t.validation_ms}  total {t.total_ms}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("question")
    parser.add_argument("--pick", type=int, help="if clarification is needed, choose option N")
    parser.add_argument("--json", action="store_true", help="print the response as JSON")
    args = parser.parse_args()

    owner = create_engine(get_database_url())      # schema extraction only
    reader = create_reader_engine()                # everything that touches generated SQL
    pipe = build_pipeline(reader, extract_schema(owner), OpenRouterLLM())
    r = pipe.run(args.question)
    if r.outcome == "needs_clarification":
        for i, o in enumerate(r.clarification, start=1):
            print(f"  [{i}] {o.label}: {o.description}")
        if args.pick:
            r = pipe.clarify(args.question, r.clarification[args.pick - 1])
    print(json.dumps(r.model_dump(mode="json"), indent=2) if args.json else "", end="")
    if not args.json:
        show(r)


if __name__ == "__main__":
    main()
