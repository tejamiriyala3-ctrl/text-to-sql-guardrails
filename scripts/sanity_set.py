"""Measure the Step 10 sanity checks. Free: no LLM, no quota.

    python scripts/sanity_set.py

Part 1: every known-correct query we have (Step 6 benign set, few-shot examples, glossary examples,
        the Step 9 pairs, config/sanity_set.yaml) is executed and checked. Each flag is listed so a
        human can decide whether it is a true positive or a false alarm.
Part 2: each correct query is broken in every applicable way (Step 9 + Step 10 mutations), executed,
        and checked. Reported per kind, zeros included, and separately for mutants whose RESULT
        actually changed (a mutant that returns the same rows is not a wrong answer).
"""
from __future__ import annotations

import hashlib
import json
from collections import defaultdict

import yaml
from sqlalchemy import create_engine

from text2sql.config import get_database_url
from text2sql.execution import QueryFailed, execute_query
from text2sql.prompt import load_examples, load_semantic_layer
from text2sql.sandbox import create_reader_engine
from text2sql.sanity import SanityChecker
from text2sql.schema import extract_schema
from text2sql.verification.mutations import ALL_MUTATORS, mutate_sql


def correct_queries(layer) -> list[tuple[str, str]]:
    out = [(f"benign:{c['id']}", c["sql"]) for c in yaml.safe_load(open("tests/data/benign_sql.yaml"))["cases"]]
    out += [(f"fewshot:{e.id}", e.sql) for e in load_examples("config/few_shot_examples.yaml")]
    for term in layer.glossary:
        for i in term.interpretations:
            if i.example_sql:
                out.append((f"glossary:{term.term}/{i.label}", i.example_sql))
    out += [(f"step9:{p['id']}", p["sql"]) for p in yaml.safe_load(open("config/verification_set.yaml"))["pairs"]]
    out += [(f"sanity:{q['id']}", q["sql"]) for q in yaml.safe_load(open("config/sanity_set.yaml"))["queries"]]
    return out


def digest(ex) -> str:
    return hashlib.sha256(json.dumps([[c.name for c in ex.columns], ex.rows], default=str).encode()).hexdigest()


def main() -> None:
    schema = extract_schema(create_engine(get_database_url()))
    reader = create_reader_engine()
    layer = load_semantic_layer("config/semantic_layer.yaml")
    checker = SanityChecker(schema, layer)

    queries = correct_queries(layer)
    print(f"=== Part 1: {len(queries)} correct queries ===")
    base, flagged, not_run = {}, [], []
    for qid, sql in queries:
        sql = sql.strip().rstrip(";")
        try:
            ex = execute_query(reader, sql, row_cap=1000)
        except QueryFailed as exc:
            not_run.append((qid, exc.kind)); continue
        rep = checker.check(sql, ex.frame, row_count=ex.row_count, truncated=ex.truncated)
        base[qid] = (sql, digest(ex))
        if rep.flagged:
            flagged.append((qid, rep))
    ran = len(base)
    print(f"executed {ran}, could not execute {len(not_run)} {not_run}")
    print(f"flagged {len(flagged)} of {ran}:")
    for qid, rep in flagged:
        for f in rep.findings:
            print(f"  {qid:44} [{f.kind}] {f.check}: {f.message[:150]}")

    print("\n=== Part 2: broken copies ===")
    stats = defaultdict(lambda: dict(n=0, changed=0, flagged=0, flagged_changed=0, failed=0, same=0))
    undetected = defaultdict(list)
    for qid, (sql, h) in base.items():
        if qid.startswith(("benign:", "fewshot:", "glossary:")):
            continue    # mutate only the simple, single-purpose pairs (sets from Steps 9 and 10)
        for m in mutate_sql(sql, schema, list(ALL_MUTATORS)):
            s = stats[m.kind]
            try:
                ex = execute_query(reader, m.sql, row_cap=1000)
            except QueryFailed:
                s["failed"] += 1
                continue
            s["n"] += 1
            changed = digest(ex) != h
            rep = checker.check(m.sql, ex.frame, row_count=ex.row_count, truncated=ex.truncated)
            s["changed"] += changed
            s["flagged"] += bool(rep.flagged)
            s["flagged_changed"] += bool(rep.flagged) and changed
            if changed and not rep.flagged:
                undetected[m.kind].append(qid)
    print(f"{'kind':16}{'mutants':>8}{'result changed':>16}{'flagged (all)':>15}{'flagged (changed)':>19}{'failed to run':>15}")
    tot = defaultdict(int)
    for kind in ALL_MUTATORS:
        s = stats[kind]
        print(f"{kind:16}{s['n']:>8}{s['changed']:>16}{s['flagged']:>15}{s['flagged_changed']:>19}{s['failed']:>15}")
        for k in ("n", "changed", "flagged_changed"):
            tot[k] += s[k]
    print(f"{'TOTAL':16}{tot['n']:>8}{tot['changed']:>16}{'':>15}{tot['flagged_changed']:>19}")
    print(f"\nwrong answers caught: {tot['flagged_changed']} of {tot['changed']}")
    for k, v in undetected.items():
        print(f"  not caught, {k}: {len(v)}")


if __name__ == "__main__":
    main()
