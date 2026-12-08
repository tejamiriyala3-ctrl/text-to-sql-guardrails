"""CLI: extract the schema from the database and write schema.json.

    python scripts/extract_schema.py [--out schema.json]
"""
from __future__ import annotations

import argparse

from sqlalchemy import create_engine

from text2sql.config import get_database_url
from text2sql.schema import extract_schema, save_schema


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", default="schema.json")
    args = parser.parse_args()

    engine = create_engine(get_database_url())
    schema = extract_schema(engine)
    path = save_schema(schema, args.out)

    n_cols = sum(len(t.columns) for t in schema.tables)
    n_fks = sum(len(t.foreign_keys) for t in schema.tables)
    print(f"Wrote {path}")
    print(f"  tables: {len(schema.tables)}  columns: {n_cols}  declared FKs: {n_fks}")
    print(f"  fingerprint: {schema.structure_fingerprint[:16]}")
    print()
    print(f"{'table':<22}{'rows~':>8}  {'cols':>4}  {'fks':>3}  profiled")
    for t in schema.tables:
        print(
            f"{t.name:<22}{t.row_estimate if t.row_estimate is not None else '?':>8}  "
            f"{len(t.columns):>4}  {len(t.foreign_keys):>3}  {t.profiled}"
        )


if __name__ == "__main__":
    main()
