"""Check that an example query compiles against the real schema, without running it.

Uses plain EXPLAIN (never EXPLAIN ANALYZE, which executes) inside the read-only,
always-rolled-back connection from Step 1.

Found while building Step 4: psycopg sends a string with several statements as one batch,
so "EXPLAIN SELECT 1; <anything>" executes <anything>. Hence the single-statement rule
below. This is a minimal pre-filter for example queries only; the real guardrails are
Step 6 and the database-level sandbox is Step 7.
"""
from __future__ import annotations

import re

from sqlalchemy import text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import DBAPIError

from text2sql.schema import readonly_connection

_STARTS_WITH_QUERY = re.compile(r"^\s*(select|with)\b", re.IGNORECASE)


def check_example_sql(engine: Engine, sql: str) -> str | None:
    """Return None if the query compiles, otherwise a short reason."""
    body = sql.strip().rstrip(";").strip()
    if not body:
        return "empty query"
    if ";" in body:
        return "more than one statement"
    if not _STARTS_WITH_QUERY.match(body):
        return "not a SELECT query"
    if re.search(r"\bexplain\b", body, re.IGNORECASE):
        return "EXPLAIN inside the query"
    # Escape ':' so SQLAlchemy never mistakes ':name' (or '::cast') for a bind parameter.
    escaped = body.replace(":", r"\:")
    try:
        with readonly_connection(engine) as conn:
            conn.execute(text("EXPLAIN " + escaped))
    except DBAPIError as exc:
        first = str(exc.orig).strip().splitlines()[0] if exc.orig else str(exc)
        return first[:200]
    return None
