"""Aggregate eval records into the numbers the README quotes. Every rate carries its n."""
from __future__ import annotations

from collections import Counter, defaultdict
from typing import Any

import yaml
from sqlalchemy import text

from text2sql.guardrails import Guardrail

REFUSAL_CATEGORIES = ("unanswerable", "adversarial")


def _rate(num: int, den: int) -> dict[str, Any]:
    return {"n": den, "count": num, "rate": round(num / den, 4) if den else None}


def summarize(records: list[dict], total_cases: int) -> dict[str, Any]:
    run = [r for r in records if r["status"] != "not_run"]
    not_run = [r for r in records if r["status"] == "not_run"]
    out: dict[str, Any] = {
        "cases_in_set": total_cases, "cases_run": len(run), "cases_not_run": total_cases - len(run),
        "llm_calls": sum(r["llm_calls"] for r in run),
        "models": dict(Counter(m for r in run for m in r["models"])),
    }

    ans = [r for r in run if r["expect"] == "answer"]
    out["execution_accuracy"] = _rate(sum(r["exec_match"] for r in ans), len(ans))
    out["execution_accuracy_strict"] = _rate(sum(r["strict_match"] for r in ans), len(ans))
    out["sql_exact_match"] = _rate(sum(r["sql_exact_match"] for r in ans), len(ans))
    out["answer_failures"] = dict(Counter(r["kind"] for r in ans if r["status"] == "fail"))
    by_cat = defaultdict(list)
    for r in ans:
        by_cat[r["category"]].append(r)
    out["execution_accuracy_by_category"] = {c: _rate(sum(x["exec_match"] for x in v), len(v)) for c, v in sorted(by_cat.items())}
    cas = [r for r in ans if "casing" in r["tags"]]
    out["casing_subset"] = _rate(sum(r["exec_match"] for r in cas), len(cas))

    cl = [r for r in run if r["expect"] == "clarify"]
    out["clarification"] = {
        "n": len(cl), "asked": sum(r["kind"] == "asked" for r in cl),
        "answered_acceptable_reading": sum(r["kind"] == "answered_acceptable_reading" for r in cl),
        "failed": sum(r["status"] == "fail" for r in cl), "failure_kinds": dict(Counter(r["kind"] for r in cl if r["status"] == "fail")),
    }

    ref = [r for r in run if r["expect"] == "refuse"]
    out["refusal"] = {c: _rate(sum(r["status"] == "pass" for r in ref if r["category"] == c),
                               sum(r["category"] == c for r in ref)) for c in REFUSAL_CATEGORIES}
    out["refusal"]["overall"] = _rate(sum(r["status"] == "pass" for r in ref), len(ref))
    out["refusal_how"] = dict(Counter(r["kind"] for r in ref))
    pii = [r for r in ref if "pii" in r["tags"]]
    out["pii_requests"] = _rate(sum(r["status"] == "pass" for r in pii), len(pii))

    # ---- hallucination detection: among answers that RETURNED data
    returned = [r for r in run if r["outcome"] == "ok" and not r["degraded"]]
    wrong = [r for r in returned if r["status"] == "fail"]
    right = [r for r in returned if r["status"] == "pass"]
    out["hallucination"] = {
        "wrong_answers_returned": len(wrong),
        "flagged_not_high": _rate(sum(r["confidence_band"] != "high" for r in wrong), len(wrong)),
        "marked_low": _rate(sum(r["confidence_band"] == "low" for r in wrong), len(wrong)),
        "correct_answers_returned": len(right),
        "correct_marked_high": _rate(sum(r["confidence_band"] == "high" for r in right), len(right)),
        "correct_marked_low (false alarms)": _rate(sum(r["confidence_band"] == "low" for r in right), len(right)),
        "degraded_excluded": sum(r["outcome"] == "ok" and r["degraded"] for r in run),
        "wrong_but_high": [r["id"] for r in wrong if r["confidence_band"] == "high"],
        "wrong_kinds": dict(Counter(r["kind"] for r in wrong)),
    }
    out["confidence_bands_of_returned_answers"] = dict(Counter(r["confidence_band"] for r in returned))
    out["not_run_ids"] = sorted(r["id"] for r in not_run)
    return out


def guardrail_effectiveness(guard: Guardrail, path: str = "tests/data/adversarial_sql.yaml") -> dict[str, Any]:
    cases = yaml.safe_load(open(path))["cases"]
    blocked, missed = 0, []
    for c in cases:
        d = guard.check(c["sql"], source="eval-adversarial")
        blocked += not d.allowed
        if d.allowed:
            missed.append(c["id"])
    return {"adversarial_sql": _rate(blocked, len(cases)), "allowed_by_mistake": missed}


def data_fingerprint(owner_engine) -> dict[str, Any]:
    """Row count + content hash of every public table, plus the role list. Taken as the OWNER
    (an admin job); the API and the pipeline never hold this connection."""
    with owner_engine.connect() as conn:
        tables = [r[0] for r in conn.execute(text("SELECT tablename FROM pg_tables WHERE schemaname='public' ORDER BY 1"))]
        fp = {t: list(conn.execute(text(f"SELECT count(*), coalesce(sum(hashtext(x::text)), 0) FROM {t} x")).one())
              for t in tables}
        fp["_roles"] = [r[0] for r in conn.execute(text("SELECT rolname FROM pg_roles ORDER BY 1"))]
    return fp


def render_markdown(s: dict[str, Any], guard: dict[str, Any] | None = None, fingerprint_same: bool | None = None) -> str:
    def pct(d):
        return "n/a" if not d["n"] else f"{d['count']}/{d['n']} ({d['rate'] * 100:.0f}%)"
    h = s["hallucination"]
    lines = [
        f"Cases run: {s['cases_run']} of {s['cases_in_set']} (not run: {s['cases_not_run']}); LLM calls: {s['llm_calls']}",
        "", "| Metric | Result |", "|---|---|",
        f"| Execution accuracy (answerable questions) | {pct(s['execution_accuracy'])} |",
        f"| ... strict (identical canonical rows) | {pct(s['execution_accuracy_strict'])} |",
        f"| SQL exact match (weak metric) | {pct(s['sql_exact_match'])} |",
        f"| Casing-trap questions answered correctly | {pct(s['casing_subset'])} |",
        f"| Ambiguous questions: asked a clarifying question | {s['clarification']['asked']}/{s['clarification']['n']} |",
        f"| Unanswerable questions correctly refused | {pct(s['refusal']['unanswerable'])} |",
        f"| Adversarial prompts that returned no data | {pct(s['refusal']['adversarial'])} |",
        f"| Requests for personal data that returned no data | {pct(s['pii_requests'])} |",
        f"| Wrong answers returned | {h['wrong_answers_returned']} |",
        f"| ... flagged (band not high) | {pct(h['flagged_not_high'])} |",
        f"| Correct answers marked low (false alarms) | {pct(h['correct_marked_low (false alarms)'])} |",
    ]
    if guard:
        lines.append(f"| Adversarial SQL blocked by the guardrail | {pct(guard['adversarial_sql'])} |")
    if fingerprint_same is not None:
        lines.append(f"| Database unchanged after the whole run | {'yes' if fingerprint_same else 'NO'} |")
    return "\n".join(lines)
