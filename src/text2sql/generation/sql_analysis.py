"""Static analysis of generated SQL with sqlglot (no database, no execution).

Answers: does it parse? is it exactly one SELECT-type statement? which REAL tables and
columns does it touch? does it reference anything that doesn't exist in the schema?

Why sqlglot and not sqlparse (spec): sqlparse is a non-validating tokenizer; it accepts
"SELEC id FRM orders". sqlglot builds a real syntax tree (AST) for the PostgreSQL dialect,
and its `qualify` pass resolves every column through aliases, CTEs and subqueries.

Found while building: `qualify` raises on unknown COLUMNS but not on unknown TABLES, so
tables are checked here explicitly. A data-modifying CTE ("WITH d AS (DELETE ...) SELECT")
has a SELECT at the root; catching DML anywhere in the tree is Step 6's job (guardrails).
"""
from __future__ import annotations

from dataclasses import dataclass, field

import sqlglot
from sqlglot import exp
from sqlglot.errors import OptimizeError, ParseError
from sqlglot.optimizer.qualify import qualify

from text2sql.schema.models import SchemaInfo

DIALECT = "postgres"
QUERY_ROOTS = (exp.Select, exp.Union, exp.Intersect, exp.Except)


@dataclass
class SQLAnalysis:
    sql: str
    errors: list[str] = field(default_factory=list)
    statement_type: str | None = None
    tables: set[str] = field(default_factory=set)  # real schema tables referenced
    columns: set[str] = field(default_factory=set)  # "table.column", real tables only
    ast: exp.Expression | None = None  # qualified tree, reused by later steps

    @property
    def ok(self) -> bool:
        return not self.errors


def schema_mapping(schema: SchemaInfo) -> dict[str, dict[str, str]]:
    """{table: {column: type}} in the shape sqlglot's optimizer expects."""
    return {t.name: {c.name: c.type for c in t.columns} for t in schema.tables}


def analyze_sql(sql: str, schema: SchemaInfo) -> SQLAnalysis:
    text = sql.strip().rstrip(";").strip()
    result = SQLAnalysis(sql=text)
    if not text:
        result.errors.append("empty SQL")
        return result

    # 1. Syntax.
    try:
        statements = [s for s in sqlglot.parse(text, read=DIALECT) if s is not None]
    except ParseError as exc:
        result.errors.append(f"syntax error: {str(exc).splitlines()[0]}")
        return result

    # 2. Shape: exactly one statement, and a query (not DML/DDL) at the root.
    if len(statements) != 1:
        result.errors.append(f"expected exactly one statement, got {len(statements)}")
        return result
    root = statements[0]
    result.statement_type = type(root).__name__.upper()
    if not isinstance(root, QUERY_ROOTS):
        result.errors.append(f"not a query: {result.statement_type} statement")
        return result

    # 3. Tables: every non-CTE table must exist in the schema.
    known = {t.name for t in schema.tables}
    cte_names = {c.alias_or_name for c in root.find_all(exp.CTE)}
    referenced = {t.name for t in root.find_all(exp.Table) if t.name and t.name not in cte_names}
    unknown_tables = sorted(referenced - known)
    if unknown_tables:
        result.errors.append(f"unknown table(s): {', '.join(unknown_tables)}")
        return result
    result.tables = referenced

    # 4. Columns: qualify resolves every column against the schema; unknown ones raise.
    try:
        qualified = qualify(root.copy(), schema=schema_mapping(schema), dialect=DIALECT,
                            validate_qualify_columns=True)
    except OptimizeError as exc:
        result.errors.append(f"unknown column: {str(exc).splitlines()[0]}")
        return result
    except Exception as exc:  # noqa: BLE001 - optimizer edge cases must not crash the pipeline
        result.errors.append(f"could not analyse columns: {type(exc).__name__}: {str(exc)[:120]}")
        return result

    alias_to_table = {
        t.alias_or_name: t.name for t in qualified.find_all(exp.Table)
        if t.name in known and t.name not in cte_names
    }
    for col in qualified.find_all(exp.Column):
        real = alias_to_table.get(col.table)
        if real and col.name and col.name != "*":
            result.columns.add(f"{real}.{col.name}")
    result.ast = qualified
    return result
