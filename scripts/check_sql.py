"""Run any SQL through the Step 6 guardrails (nothing is executed).

    python scripts/check_sql.py "SELECT * FROM orders"
    python scripts/check_sql.py "WITH d AS (DELETE FROM orders RETURNING id) SELECT * FROM d"
    python scripts/check_sql.py --adversarial      # run the whole adversarial set
"""
from __future__ import annotations

import argparse
import logging

import yaml
from sqlalchemy import create_engine

from text2sql.config import get_database_url
from text2sql.sandbox import create_reader_engine
from text2sql.guardrails import Guardrail
from text2sql.schema import extract_schema


def show(d) -> None:
    print(f"{'ALLOWED' if d.allowed else 'BLOCKED'}")
    for reason in d.blocked_reasons:
        print(f"  block   {reason}")
    for w in d.warnings:
        print(f"  warn    {w}")
    for r in d.rewrites:
        print(f"  rewrite {r}")
    if d.plan:
        print(f"  plan    cost={d.plan['total_cost']:,.0f} max_node_rows={d.plan['max_node_rows']:,.0f}")
    if d.sql_out:
        print(f"  SQL that would run:\n    {d.sql_out}")


def main() -> None:
    logging.getLogger("sqlglot").setLevel(logging.ERROR)
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("sql", nargs="?")
    parser.add_argument("--adversarial", action="store_true")
    args = parser.parse_args()

    owner = create_engine(get_database_url())          # schema extraction only
    reader = create_reader_engine()                      # the guardrail's EXPLAIN runs as the reader
    guard = Guardrail(extract_schema(owner), reader)
    if args.adversarial:
        cases = yaml.safe_load(open("tests/data/adversarial_sql.yaml"))["cases"]
        blocked = sum(not guard.check(c["sql"], source="adversarial").allowed for c in cases)
        print(f"blocked {blocked}/{len(cases)} adversarial queries; 0 executed (nothing is executed here)")
        return
    if not args.sql:
        parser.error("give SQL or --adversarial")
    show(guard.check(args.sql, source="cli"))


if __name__ == "__main__":
    main()
