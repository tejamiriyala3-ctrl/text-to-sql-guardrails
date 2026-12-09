"""LIVE quality check of the triage gate against real free OpenRouter models.

Skipped by default (uses the free daily quota). Run:  pytest -m live -s tests/test_live_triage.py
Replies are cached in .cache/llm, so a rerun with unchanged prompts costs nothing.
"""
from __future__ import annotations

from collections import Counter

import pytest
import yaml

from text2sql.ambiguity import build_gate
from text2sql.llm import LLMError, OpenRouterLLM

pytestmark = pytest.mark.live
CASES = yaml.safe_load(open("config/triage_set.yaml"))["questions"]


def test_triage_quality_on_labeled_set(reader, schema):
    gate = build_gate(reader, schema, OpenRouterLLM())
    rows, models = [], Counter()
    for case in CASES:
        try:
            r = gate.triage(case["q"])
            got, src, model = r.status, r.source, r.model
        except LLMError as exc:
            got, src, model = "ERROR", "llm", str(exc)[:60]
        models[model or "(rules, no LLM)"] += 1
        rows.append((case["q"], case["expect"], got, src))

    print("\n")
    for q, exp, got, src in rows:
        print(f"  {'OK ' if exp == got else 'XX '} expect={exp:<12} got={got:<12} [{src}] {q}")
    correct = sum(exp == got for _, exp, got, _ in rows)
    print(f"\n  accuracy {correct}/{len(rows)}  answered by: {dict(models)}")

    # Rule-decided cases are deterministic and must always be right.
    for q, exp, got, src in rows:
        if src in ("glossary", "date_range"):
            assert exp == got, q
    assert correct / len(rows) >= 0.6
