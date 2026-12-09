"""Run the Step 4 triage gate on a question (uses the real free OpenRouter models;
cached replies cost nothing).

    python scripts/triage.py "What was revenue last quarter?"
    python scripts/triage.py "Who are our top customers?"
    python scripts/triage.py "Who are our top customers?" --pick 1   # answer the clarification
"""
from __future__ import annotations

import argparse

from sqlalchemy import create_engine

from text2sql.ambiguity import build_gate
from text2sql.config import get_database_url
from text2sql.sandbox import create_reader_engine
from text2sql.llm import LLMError, OpenRouterLLM
from text2sql.schema import extract_schema


def show(r) -> None:
    print(f"status: {r.status}   source: {r.source}   model: {r.model}   cached: {r.cached}")
    print(f"reason: {r.reason}")
    if r.resolved_terms:
        print(f"resolved terms: {r.resolved_terms}")
    if r.assumption:
        print(f"assumption: {r.assumption}")
    for i, o in enumerate(r.interpretations, start=1):
        print(f"\n  [{i}] {o.label}: {o.description}")
        if o.example_sql:
            print("      " + o.example_sql.strip().replace("\n", "\n      "))
    for label, why in r.dropped:
        print(f"  (dropped '{label}': {why})")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("question")
    parser.add_argument("--pick", type=int, help="choose interpretation N and re-run triage")
    args = parser.parse_args()

    owner = create_engine(get_database_url())          # schema extraction only
    reader = create_reader_engine()                      # every check of generated SQL
    gate = build_gate(reader, extract_schema(owner), OpenRouterLLM())
    try:
        result = gate.triage(args.question)
        show(result)
        if args.pick and result.needs_user:
            resolved = gate.resolve(args.question, result.interpretations[args.pick - 1])
            print(f"\n--- resolved question: {resolved}")
            show(gate.triage(resolved, already_clarified=True))
    except LLMError as exc:
        print(f"LLM failed: {exc}")
        for a in exc.attempts:
            print(f"  {a.model} [{a.mode}] {a.outcome}: {a.detail}")


if __name__ == "__main__":
    main()
