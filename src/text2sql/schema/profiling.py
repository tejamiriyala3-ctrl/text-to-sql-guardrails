"""Per-column profiling: null fraction, min/max, and sample values for categorical columns.

Privacy rule enforced here: for a column marked sensitive we collect the null fraction
and nothing else. No samples, no min/max.

Cost note (honest limitation): the queries below return a bounded NUMBER OF ROWS, but they
still scan the table. On big tables that is why `max_profile_rows` exists: tables above it
are skipped entirely. Production systems would sample (TABLESAMPLE) or read planner stats.
"""
from __future__ import annotations

import datetime as dt
from decimal import Decimal
from typing import Any

from sqlalchemy import text
from sqlalchemy import types as sqltypes
from sqlalchemy.engine import Connection

from text2sql.config import ExtractorConfig
from text2sql.schema.models import ColumnInfo, ColumnKind


def classify_kind(sa_type: Any) -> ColumnKind:
    """Map a SQLAlchemy column type to a coarse family. Order matters: check the most
    specific families first."""
    if isinstance(sa_type, sqltypes.Boolean):
        return "boolean"
    if isinstance(sa_type, (sqltypes.Integer, sqltypes.Numeric)):  # Float is a Numeric
        return "numeric"
    if isinstance(sa_type, (sqltypes.Date, sqltypes.DateTime)):  # TIMESTAMP is a DateTime
        return "temporal"
    if isinstance(sa_type, sqltypes.String):  # Text and Enum are Strings
        return "text"
    return "other"


def _fmt(value: Any, max_len: int) -> str:
    """Render a database value as a short, stable string."""
    if isinstance(value, bool):
        s = "true" if value else "false"
    elif isinstance(value, Decimal):
        s = format(value, "f")
    elif isinstance(value, (dt.datetime, dt.date)):
        s = value.isoformat()
    else:
        s = str(value)
    return s if len(s) <= max_len else s[: max_len - 1] + "…"


def row_estimate(conn: Connection, schema: str, table: str) -> int | None:
    """Planner's row estimate from the catalog (instant, unlike COUNT(*)).
    Returns None when the table has never been analysed (Postgres stores -1)."""
    value = conn.execute(
        text(
            "SELECT c.reltuples::bigint FROM pg_class c "
            "JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE n.nspname = :schema AND c.relname = :table"
        ),
        {"schema": schema, "table": table},
    ).scalar()
    if value is None or value < 0:
        return None
    return int(value)


def profile_table(
    conn: Connection,
    schema: str,
    table: str,
    columns: list[ColumnInfo],
    config: ExtractorConfig,
) -> list[ColumnInfo]:
    """Return copies of `columns` filled in with profiling data."""
    if not columns:
        return columns
    q = conn.dialect.identifier_preparer.quote
    qualified = f"{q(schema)}.{q(table)}"

    # ---- Query 1: one scan per table gives null counts and min/max for every column ----
    select_parts = ["count(*) AS n"]
    for i, col in enumerate(columns):
        select_parts.append(f"count({q(col.name)}) AS nn_{i}")
        wants_range = col.kind in ("numeric", "temporal") and not col.sensitive
        if wants_range:
            select_parts.append(f"min({q(col.name)}) AS min_{i}")
            select_parts.append(f"max({q(col.name)}) AS max_{i}")
    row = conn.execute(text(f"SELECT {', '.join(select_parts)} FROM {qualified}")).mappings().one()
    total = row["n"]

    result: list[ColumnInfo] = []
    for i, col in enumerate(columns):
        update: dict[str, Any] = {}
        if total > 0:
            update["null_fraction"] = round(1 - row[f"nn_{i}"] / total, 6)
        if f"min_{i}" in row:
            lo, hi = row[f"min_{i}"], row[f"max_{i}"]
            update["min_value"] = None if lo is None else _fmt(lo, config.max_value_len)
            update["max_value"] = None if hi is None else _fmt(hi, config.max_value_len)

        # ---- Query 2 (per candidate column): top values, to detect categorical columns ----
        is_candidate = (
            col.kind in ("text", "boolean") and not col.sensitive and not col.is_primary_key
        )
        if is_candidate:
            limit = config.categorical_max_distinct + 1
            top = conn.execute(
                text(
                    f"SELECT {q(col.name)} AS v, count(*) AS c FROM {qualified} "
                    f"WHERE {q(col.name)} IS NOT NULL "
                    f"GROUP BY {q(col.name)} ORDER BY c DESC, v LIMIT :lim"
                ),
                {"lim": limit},
            ).all()
            if len(top) <= config.categorical_max_distinct:  # low cardinality -> categorical
                update["distinct_count"] = len(top)
                update["sample_values"] = [
                    _fmt(v, config.max_value_len) for v, _ in top[: config.sample_limit]
                ]
            # else: high cardinality (ids, names, free text). Leave samples as None.
        result.append(col.model_copy(update=update))
    return result
