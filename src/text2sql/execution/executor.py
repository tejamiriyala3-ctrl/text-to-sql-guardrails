"""Run ONE already-approved SQL string in the sandbox and return a capped, typed result.

    sandboxed_connection(reader)  ->  BEGIN READ ONLY, SET LOCAL timeouts, ... ROLLBACK
    server-side cursor + fetchmany(cap + 1)  ->  at most cap+1 rows ever reach Python

Row cap: the guardrail rewrites a missing/oversized LIMIT to cap+1 (Step 8 revision of
Step 6). Receiving cap+1 rows therefore proves "more than cap rows matched": the result is
trimmed to cap and `truncated` is set. No second COUNT(*) query is needed.

This module does NOT check the SQL. It trusts its caller to pass `GuardrailDecision.sql_out`;
the database still enforces the sandbox if that trust is ever misplaced.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any

import pandas as pd
from sqlalchemy import text
from sqlalchemy.engine import Engine

from text2sql.execution.serialize import column_type, to_json_safe
from text2sql.sandbox import SandboxSettings, sandboxed_connection


@dataclass(frozen=True)
class ColumnInfo:
    name: str
    type: str


@dataclass
class ExecutionResult:
    columns: list[ColumnInfo]
    rows: list[list[Any]]        # JSON-safe values, built from the raw rows (not the DataFrame)
    frame: pd.DataFrame          # exact Python values (Decimal, date, ...), for Steps 10-11
    row_count: int
    truncated: bool
    elapsed_ms: float


class QueryFailed(Exception):
    """The database refused or failed the query. `kind` says why; see classify_db_error."""

    def __init__(self, kind: str, message: str, sqlstate: str | None, elapsed_ms: float):
        super().__init__(message)
        self.kind = kind
        self.message = message
        self.sqlstate = sqlstate
        self.elapsed_ms = elapsed_ms

    @property
    def repairable(self) -> bool:
        """Only mistakes in the SQL itself are worth asking the LLM to fix."""
        return self.kind == "sql_error"

    @property
    def security_signal(self) -> bool:
        """The guardrail allowed it but the database refused on privilege / read-only grounds:
        the two layers disagree, which someone should look at."""
        return self.kind in ("permission_denied", "read_only_violation")


def classify_db_error(exc: BaseException) -> tuple[str, str | None]:
    """Map a driver exception to (kind, sqlstate) using the PostgreSQL SQLSTATE code."""
    orig = getattr(exc, "orig", exc)
    state = getattr(orig, "sqlstate", None) or getattr(orig, "pgcode", None)
    if state in ("57014", "55P03"):          # query_canceled (statement_timeout), lock_not_available
        return "timeout", state
    if state == "42501":                     # insufficient_privilege
        return "permission_denied", state
    if state == "25006":                     # read_only_sql_transaction
        return "read_only_violation", state
    if state and (state.startswith("53") or state == "54001"):  # insufficient resources / too complex
        return "resource_limit", state
    if state and state[:2] in ("42", "22"):  # syntax/undefined column or function; bad data (1/0, bad cast)
        return "sql_error", state
    return "database_error", state


def _first_line(exc: BaseException, limit: int = 300) -> str:
    orig = getattr(exc, "orig", exc)
    lines = str(orig).strip().splitlines()
    return (lines[0] if lines else type(orig).__name__)[:limit]


def execute_query(engine: Engine, sql: str, *, row_cap: int,
                  settings: SandboxSettings | None = None) -> ExecutionResult:
    """Execute `sql` (must be single-statement, already guardrail-approved) and return the
    capped result. Raises QueryFailed for any database-side failure, including timeouts that
    surface while rows are being fetched."""
    if row_cap < 1:
        raise ValueError("row_cap must be >= 1")
    start = time.perf_counter()
    try:
        with sandboxed_connection(engine, settings) as conn:
            # Colons escaped so text() never mistakes ':abc' inside a literal for a bind parameter.
            result = conn.execute(text(sql.replace(":", r"\:")),
                                  execution_options={"stream_results": True})
            try:
                names = list(result.keys())
                raw = [list(r) for r in result.fetchmany(row_cap + 1)]
            finally:
                result.close()
    except Exception as exc:  # noqa: BLE001 - every failure becomes a typed QueryFailed
        kind, state = classify_db_error(exc)
        raise QueryFailed(kind, _first_line(exc), state, (time.perf_counter() - start) * 1000) from exc
    elapsed = (time.perf_counter() - start) * 1000

    truncated = len(raw) > row_cap
    raw = raw[:row_cap]
    columns = [ColumnInfo(n, column_type([r[i] for r in raw])) for i, n in enumerate(names)]
    frame = pd.DataFrame(raw, columns=names).convert_dtypes()  # keeps ints as ints despite NULLs
    return ExecutionResult(
        columns=columns,
        rows=[[to_json_safe(v) for v in r] for r in raw],
        frame=frame, row_count=len(raw), truncated=truncated, elapsed_ms=elapsed,
    )
