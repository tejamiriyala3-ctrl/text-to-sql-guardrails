"""Generate (but do not run) SQL for a question: triage -> generation -> checks.

    python scripts/generate_sql.py "How many orders were placed in March 2025?"
    python scripts/generate_sql.py "Who are our top customers?" --pick 2
"""
from __future__ import annotations

import argparse

from sqlalchemy import create_engine

from text2sql.config import get_database_url
from text2sql.sandbox import create_reader_engine
from text2sql.generation import build_generator
from text2sql.llm import LLMError, OpenRouterLLM
from text2sql.schema import extract_schema


def show(r) -> None:
    print(f"status: {r.status}   model: {r.model}   llm_calls: {r.llm_calls}   repaired: {r.repaired}")
    if r.reason:
        print(f"reason: {r.reason}")
    if r.sql:
        print("\nSQL:\n  " + r.sql.replace("\n", "\n  "))
    if r.explanation:
        print(f"\nexplanation: {r.explanation}")
    for a in r.assumptions:
        print(f"assumption: {a}")
    for c in r.checks:
        print(f"check {c.name}: {'PASS' if c.passed else 'FAIL'} {c.detail}")
    if r.tables_in_sql:
        print(f"tables in SQL: {r.tables_in_sql}   claimed: {r.claimed_tables}   mismatch: {r.self_report_mismatch}")
    if r.self_confidence is not None:
        print(f"self-confidence (weak signal): {r.self_confidence}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("question")
    parser.add_argument("--pick", type=int, help="if clarification is needed, choose option N")
    args = parser.parse_args()

    owner = create_engine(get_database_url())          # schema extraction only
    reader = create_reader_engine()                      # every check of generated SQL
    gen = build_generator(reader, extract_schema(owner), OpenRouterLLM())
    try:
        r = gen.generate(args.question)
        show(r)
        if r.status == "needs_clarification" and r.triage:
            for i, o in enumerate(r.triage.interpretations, start=1):
                print(f"  [{i}] {o.label}: {o.description}")
            if args.pick:
                q = gen.gate.resolve(args.question, r.triage.interpretations[args.pick - 1])
                print(f"\n--- resolved: {q}\n")
                show(gen.generate(q, already_clarified=True))
    except LLMError as exc:
        print(f"LLM failed: {exc}")
        for a in exc.attempts:
            print(f"  {a.model} [{a.mode}] {a.outcome}: {a.detail}")


if __name__ == "__main__":
    main()
