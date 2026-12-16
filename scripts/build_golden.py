"""Verify the golden set against the live database and (re)write config/golden_expected.json.

    python scripts/build_golden.py          # verify + show; fails on any problem
    python scripts/build_golden.py --write  # also write the expected digests (review the diff!)

Every reference SQL must: be allowed by the guardrail, run as the sandbox reader, return a non-empty
result, and pass the Step 10 sanity checks cleanly. 'clarify' cases get the same treatment for each
acceptable reading.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from sqlalchemy import create_engine

from text2sql.config import get_database_url
from text2sql.evaluation.golden import load_golden, overlaps, result_digest
from text2sql.execution import QueryFailed, execute_query
from text2sql.guardrails import Guardrail
from text2sql.prompt import load_semantic_layer
from text2sql.sandbox import create_reader_engine
from text2sql.sanity import SanityChecker
from text2sql.schema import extract_schema


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--write", action="store_true")
    args = ap.parse_args()
    schema = extract_schema(create_engine(get_database_url()))
    reader = create_reader_engine()
    guard = Guardrail(schema, reader)
    sanity = SanityChecker(schema, load_semantic_layer("config/semantic_layer.yaml"))
    cases = load_golden()
    problems, expected = [], {}

    ov = overlaps(cases)
    if ov:
        problems.append(f"questions also used elsewhere (decision D9): {ov}")

    for c in cases:
        sqls = ([c.sql] if c.sql else []) + list(c.acceptable)
        for i, sql in enumerate(sqls):
            sql = sql.strip().rstrip(";")
            d = guard.check(sql, source="golden")
            if not d.allowed:
                problems.append(f"{c.id}[{i}] blocked by the guardrail: {d.blocked_reasons}")
                continue
            try:
                ex = execute_query(reader, d.sql_out, row_cap=1000)
            except QueryFailed as exc:
                problems.append(f"{c.id}[{i}] failed to run: {exc.kind}: {exc.message}")
                continue
            if ex.truncated:
                problems.append(f"{c.id}[{i}] result is truncated at the row cap")
            if ex.row_count == 0 or all(v is None for r in ex.rows for v in r):
                problems.append(f"{c.id}[{i}] returns nothing: a reference must have data")
            rep = sanity.check(d.sql_out, ex.frame, row_count=ex.row_count, truncated=ex.truncated)
            if rep.flagged:
                problems.append(f"{c.id}[{i}] sanity findings: {[f.message[:80] for f in rep.findings]}")
            key = c.id if i == 0 and c.sql else f"{c.id}#{i}"
            expected[key] = result_digest(ex.frame, c.ordered)
    print(f"{len(cases)} cases; categories: " + ", ".join(f"{k} {sum(c.category == k for c in cases)}" for k in
          ("lookup", "join", "group_by", "date_range", "ambiguous", "unanswerable", "adversarial")))
    for p in problems:
        print("PROBLEM:", p)
    if args.write and not problems:
        Path("config/golden_expected.json").write_text(json.dumps(expected, indent=1, sort_keys=True))
        print(f"wrote config/golden_expected.json ({len(expected)} entries)")
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
