"""LIVE check of SQL generation against real free OpenRouter models (NOT executed).

Skipped by default (uses the free daily quota). Run:  pytest -m live -s tests/test_live_generation.py
Measures whether generated SQL passes the static + compile checks. Whether the SQL is
CORRECT is measured later against the golden set (Steps 16-17), not here.
"""
from __future__ import annotations

from collections import Counter

import pytest

from text2sql.generation import build_generator
from text2sql.llm import LLMError, OpenRouterLLM

pytestmark = pytest.mark.live

QUESTIONS = [
    "How many orders were placed in March 2025?",
    "What is the average rating of Audio products?",
    "Which carrier handled the most shipments in 2025?",
    "List the 5 most expensive active products.",
    "How many VIP customers have closed accounts?",
    "What is the average number of days between an order and its refund?",
]


def test_generated_sql_passes_checks(reader, schema):
    gen = build_generator(reader, schema, OpenRouterLLM())
    statuses, models, repaired = Counter(), Counter(), 0
    print()
    for q in QUESTIONS:
        try:
            r = gen.generate(q)
        except LLMError as exc:
            statuses["llm_error"] += 1
            print(f"\n## {q}\n   LLM ERROR: {exc}")
            continue
        statuses[r.status] += 1
        models[r.model] += 1
        repaired += r.repaired
        print(f"\n## {q}\n   status={r.status} model={r.model} calls={r.llm_calls} repaired={r.repaired}")
        if r.sql:
            print("   " + r.sql.replace("\n", "\n   "))
        for a in r.assumptions:
            print(f"   assumption: {a}")
        if r.reason:
            print(f"   reason: {r.reason}")
        if r.self_report_mismatch:
            print(f"   self-report mismatch: {r.self_report_mismatch}")
    print(f"\n  statuses={dict(statuses)} repaired={repaired} models={dict(models)}")
    assert statuses["ok"] >= len(QUESTIONS) - 2
