"""Step 20: the README may only claim what the committed results say."""
from __future__ import annotations

import json
from pathlib import Path

import yaml

from scripts.update_readme import END, START, render
from text2sql.evaluation import load_golden
from text2sql.evaluation.report import summarize

README = Path("README.md").read_text()
SUMMARY = json.loads(Path("eval/results/summary.json").read_text())
RECORDS = [json.loads(x) for x in Path("eval/results/results.jsonl").read_text().splitlines() if x.strip()]


def test_the_numbers_block_is_exactly_what_the_results_file_says():
    assert render(README, SUMMARY) == README, "run: python scripts/update_readme.py"
    assert README.index(START) < README.index(END)


def test_the_summary_is_reproducible_from_the_committed_records():
    again = summarize(RECORDS, SUMMARY["cases_in_set"])
    for key in ("execution_accuracy", "refusal", "pii_requests", "clarification", "hallucination", "llm_calls", "cases_run"):
        assert again[key] == SUMMARY[key], key


def test_the_fixed_claims_match_their_sources():
    cases = load_golden()
    assert f"{len(cases)} questions" in README and f"the {len(cases)} golden cases" in README
    adversarial = yaml.safe_load(open("tests/data/adversarial_sql.yaml"))["cases"]
    assert f"{len(adversarial)} of {len(adversarial)} hand-written hostile queries blocked" in README
    assert SUMMARY["guardrail"]["adversarial_sql"] == {"n": len(adversarial), "count": len(adversarial), "rate": 1.0}


def test_the_scoring_history_is_disclosed():
    assert "36/45" in README and "after seeing the results" in README
    first = sum(r["expect"] == "answer" and r["status"] != "not_run" and r.get("rescored_from", r["kind"]) == "correct" for r in RECORDS)
    assert first == 36                                    # the figure quoted as "first scored" is recoverable from the records
