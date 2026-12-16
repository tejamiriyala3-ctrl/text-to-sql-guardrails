"""Demonstrate the hallucination detectors on an INJECTED wrong query (clearly labelled as injected).

    python scripts/demo_hallucination.py wrong-year      # a query that answers a different year
    python scripts/demo_hallucination.py fan-out         # a join that counts every order once per item
    python scripts/demo_hallucination.py --list

The first query is injected; blind back-translation, sanity checks, the independent second query (a
different model) and the confidence band are the real production code. Run each scenario once
beforehand: the LLM replies are cached, so the demo itself is free and repeatable.
"""
from __future__ import annotations

import argparse
import json

from sqlalchemy import create_engine

from text2sql.config import get_database_url
from text2sql.evaluation.inject import injected_pipeline
from text2sql.llm import OpenRouterLLM
from text2sql.sandbox import create_reader_engine
from text2sql.schema import extract_schema

SCENARIOS = {
    "wrong-year": dict(
        question="How many orders were placed in March 2025?",
        sql="SELECT COUNT(*) AS orders FROM orders WHERE order_date >= DATE '2024-03-01' AND order_date < DATE '2024-04-01'",
        note="the query counts March 2024 instead of March 2025"),
    "fan-out": dict(
        question="What was the total amount charged on orders placed in 2025?",
        sql="SELECT SUM(o.total_amount) AS charged FROM orders o JOIN order_items oi ON oi.order_id = o.id "
            "WHERE o.order_date >= DATE '2025-01-01' AND o.order_date < DATE '2026-01-01'",
        note="the join to order_items repeats every order once per item, inflating the sum"),
}


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("scenario", nargs="?", choices=list(SCENARIOS))
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()
    if args.list or not args.scenario:
        for k, v in SCENARIOS.items():
            print(f"{k:10} {v['question']}\n           (injected: {v['note']})")
        return
    sc = SCENARIOS[args.scenario]
    schema = extract_schema(create_engine(get_database_url()))
    pipe = injected_pipeline(create_reader_engine(), schema, OpenRouterLLM(), sc["sql"])
    r = pipe.run(sc["question"])
    if args.json:
        print(json.dumps(r.model_dump(mode="json"), indent=1))
        return
    print(f"INJECTED WRONG QUERY ({sc['note']}):\n  {r.sql_generated}\nquestion: {sc['question']}\n")
    print(f"first result: {r.rows}")
    c = r.confidence
    print(f"\nCONFIDENCE: {c.band.upper()} (ordinal score {c.score})\n  {c.reason}")
    print("evidence: " + ", ".join(f"{s.signal}={s.vote}" for s in c.signals))
    for f in (r.sanity.findings if r.sanity else []):
        print(f"sanity [{f.kind}]: {f.message}")
    if r.verification:
        print(f"\nblind back-translation read the SQL as: {r.verification.back_translation.question if r.verification.back_translation else '-'}")
        print(f"verification: {r.verification.status}  {r.verification.reason}")
    a = r.agreement
    if a and a.status != "skipped":
        print(f"\nindependent second query ({a.alt_model}): {a.status}  {a.description or a.reason}")
        print(f"  {a.alt_sql}")
        print(f"  its result: {a.alt_rows or a.alt_row_count}")
    for w in r.warnings:
        print(f"warning: {w}")


if __name__ == "__main__":
    main()
