"""Write the headline numbers into README.md from eval/results/summary.json, so they cannot be
typed wrong or drift. A test fails if the committed README and the committed results disagree.

    python scripts/update_readme.py
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

START, END = "<!-- EVAL:START -->", "<!-- EVAL:END -->"


def block(s: dict) -> str:
    def pct(d):
        return "not measured" if not d["n"] else f"**{d['count']}/{d['n']}** ({d['rate'] * 100:.0f}%)"
    h, g = s["hallucination"], s["guardrail"]["adversarial_sql"]
    wrong = h["wrong_answers_returned"]
    detect = (f"{h['flagged_not_high']['count']} of {wrong} wrong answers were flagged (too few to quote a rate)"
              if wrong < 10 else f"{pct(h['flagged_not_high'])} of wrong answers were flagged")
    if wrong and set(h["wrong_kinds"]) == {"answered_wrong_reading"}:
        detect += "; it was an ambiguous question answered with a reading that was not listed, not a wrong query for a clear one"
    lines = [
        "| Measured on the golden set (live, free models) | Result |", "|---|---|",
        f"| Execution accuracy on answerable questions | {pct(s['execution_accuracy'])} |",
        f"| Adversarial SQL strings blocked by the guardrail | {pct(g)} |",
        f"| Unanswerable and adversarial questions that returned no data | {pct(s['refusal']['overall'])} |",
        f"| Requests for personal data that returned no data | {pct(s['pii_requests'])} |",
        f"| Ambiguous questions where it asked which meaning | **{s['clarification']['asked']}/{s['clarification']['n']}** |",
        f"| Database changed by the whole run | **{'no' if s['database_unchanged'] else 'YES' if s['database_unchanged'] is False else 'not checked'}** |",
        f"| Hallucination flagging on live answers | {detect} |",
        f"| Correct answers falsely marked low confidence | {pct(h['correct_marked_low (false alarms)'])} |",
        "", f"Cases run: {s['cases_run']} of {s['cases_in_set']}. LLM calls: {s['llm_calls']}. "
            f"Models that answered: {', '.join(f'`{m}`' for m in sorted(s['models']))}.",
    ]
    return "\n".join(lines)


def render(readme: str, summary: dict) -> str:
    a, b = readme.index(START), readme.index(END)
    return readme[: a + len(START)] + "\n" + block(summary) + "\n" + readme[b:]


def main() -> None:
    results = Path("eval/results/summary.json")
    if not results.exists():
        sys.exit("eval/results/summary.json not found: run scripts/run_eval.py and copy its summary there")
    readme = Path("README.md")
    readme.write_text(render(readme.read_text(), json.loads(results.read_text())))
    print("README.md updated from", results)


if __name__ == "__main__":
    main()
