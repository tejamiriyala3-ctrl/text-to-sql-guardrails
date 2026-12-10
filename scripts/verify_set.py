"""Measure the Step 9 verifier on the labelled set (LIVE: uses the free LLM quota; cached on rerun).

    python scripts/verify_set.py                      # 12 correct queries + up to 2 mutants each
    python scripts/verify_set.py --mutants-per-pair 1 --max-items 20

Reports detection rate (wrong SQL flagged), false-alarm rate (correct SQL flagged), judge calls,
and the similarity of correct vs wrong items so the thresholds in config/verification.yaml can
be checked against data. Stops cleanly when the daily quota is exhausted; rerun tomorrow, the
cache makes finished items free.
"""
from __future__ import annotations

import argparse
import json
import statistics
from collections import Counter, defaultdict
from pathlib import Path

import yaml
from sqlalchemy import create_engine

from text2sql.config import get_database_url
from text2sql.llm import OpenRouterLLM
from text2sql.schema import extract_schema
from text2sql.verification import build_verifier
from text2sql.verification.mutations import MUTATORS, mutate_sql


def pick_mutants(sql, schema, n, used: Counter):
    ms = mutate_sql(sql, schema)
    ms.sort(key=lambda m: (used[m.kind], list(MUTATORS).index(m.kind)))  # spread across kinds
    chosen = ms[:n]
    for m in chosen:
        used[m.kind] += 1
    return chosen


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--mutants-per-pair", type=int, default=2)
    ap.add_argument("--max-items", type=int, default=1000)
    ap.add_argument("--out", default="logs/verify_set_results.json")
    args = ap.parse_args()

    schema = extract_schema(create_engine(get_database_url()))
    verifier = build_verifier(schema, OpenRouterLLM())
    pairs = yaml.safe_load(open("config/verification_set.yaml"))["pairs"]

    items, used = [], Counter()
    for p in pairs:
        items.append(dict(id=p["id"], label="correct", kind="-", question=p["question"], sql=p["sql"].strip()))
        for m in pick_mutants(p["sql"].strip(), schema, args.mutants_per_pair, used):
            items.append(dict(id=p["id"], label="wrong", kind=m.kind, question=p["question"], sql=m.sql))
    items = items[: args.max_items]

    results, failures = [], 0
    for it in items:
        r = verifier.verify(it["question"], it["sql"])
        if r.status == "unverified" and "unavailable" in r.reason:
            failures += 1
            print(f"  [llm unavailable] {it['id']} {it['kind']}: {r.reason[:100]}")
            if failures >= 3:
                print("\nstopping: the LLM is rate-limited or out of quota. Rerun later; finished items are cached.")
                break
            continue
        failures = 0
        results.append({**it, "status": r.status, "similarity": r.similarity, "judge_used": r.judge_used,
                        "conflicts": r.conflicts, "reason": r.reason,
                        "bt": r.back_translation.question if r.back_translation else None,
                        "mismatches": [m.model_dump() for m in r.mismatches], "models": r.models})
        flag = "ok   " if (r.status == "aligned") == (it["label"] == "correct") else "WRONG"
        print(f"{flag} {it['label']:7} {it['kind']:14} {it['id']:26} sim={r.similarity} {r.status:9}"
              f"{' judge' if r.judge_used else ''}{' facts' if r.conflicts else ''}")

    Path(args.out).parent.mkdir(parents=True, exist_ok=True)
    Path(args.out).write_text(json.dumps(results, indent=2))

    ok = [x for x in results if x["label"] == "correct"]
    bad = [x for x in results if x["label"] == "wrong"]
    if not results:
        return
    print(f"\n=== {len(ok)} correct, {len(bad)} wrong (measured so far) ===")
    if ok:
        fa = [x for x in ok if x["status"] != "aligned"]
        print(f"false alarms (correct but flagged): {len(fa)}/{len(ok)}  {[x['id'] for x in fa]}")
    if bad:
        miss = [x for x in bad if x["status"] == "aligned"]
        print(f"detected (wrong and flagged):       {len(bad) - len(miss)}/{len(bad)}")
        by_kind = defaultdict(lambda: [0, 0])
        for x in bad:
            by_kind[x["kind"]][1] += 1
            by_kind[x["kind"]][0] += x["status"] != "aligned"
        for k, (d, n) in sorted(by_kind.items()):
            print(f"   {k:14} {d}/{n}")
        print(f"missed: {[(x['id'], x['kind']) for x in miss]}")
        via_facts = sum(1 for x in bad if x["conflicts"] and x["status"] != "aligned")
        print(f"flagged with a code-detected conflict: {via_facts}")
    print(f"judge calls: {sum(x['judge_used'] for x in results)} of {len(results)} items")
    for name, group in (("correct", ok), ("wrong", bad)):
        sims = [x["similarity"] for x in group if x["similarity"] is not None]
        if sims:
            print(f"similarity {name:8} min {min(sims):.2f}  median {statistics.median(sims):.2f}  max {max(sims):.2f}")
    print(f"models: {Counter(m for x in results for m in x['models'])}")


if __name__ == "__main__":
    main()
