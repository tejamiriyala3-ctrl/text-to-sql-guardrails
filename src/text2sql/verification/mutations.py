"""Controlled breakages of correct SQL, with known labels, for measuring the verifier.

Each mutation is the kind of mistake a model really makes: wrong year, flipped sort, a dropped
filter, a different aggregate, a different column, a different literal, a changed LIMIT, a lost
DISTINCT. A mutant is kept only if it is still valid SQL for this schema (parses, real tables and
columns), because a hallucination that fails to compile is caught by Step 5 and is not what the
verifier is for.

The generator is deterministic: same input, same mutants, in the same order.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

import sqlglot
from sqlglot import exp

from text2sql.generation.sql_analysis import DIALECT, analyze_sql
from text2sql.schema.models import SchemaInfo

_DATE = re.compile(r"^(\d{4})(-\d{2}-\d{2}.*)$")
_AGG_SWAPS = {exp.Avg: exp.Sum, exp.Sum: exp.Avg, exp.Min: exp.Max, exp.Max: exp.Min}


@dataclass(frozen=True)
class Mutation:
    kind: str
    sql: str


def _year_shift(root: exp.Expression, schema: SchemaInfo) -> bool:
    changed = False
    for lit in root.find_all(exp.Literal):
        m = _DATE.match(str(lit.this)) if lit.is_string else None
        if m:
            lit.set("this", f"{int(m.group(1)) + 1}{m.group(2)}")
            changed = True
    return changed


def _flip_order(root: exp.Expression, schema: SchemaInfo) -> bool:
    order = root.args.get("order")
    if order is None or not order.expressions:
        return False
    for o in order.expressions:
        o.set("desc", not o.args.get("desc"))
        o.set("nulls_first", None)
    return True


def _drop_filter(root: exp.Expression, schema: SchemaInfo) -> bool:
    where = root.args.get("where")
    if where is None:
        return False
    cond = where.this
    if isinstance(cond, exp.And):
        conjuncts = list(cond.flatten())
        if len(conjuncts) < 2:
            return False
        rest = conjuncts[:-1]
        new = rest[0]
        for c in rest[1:]:
            new = exp.And(this=new, expression=c)
        where.set("this", new)
    else:
        root.set("where", None)
    return True


def _swap_agg(root: exp.Expression, schema: SchemaInfo) -> bool:
    for agg in root.find_all(exp.Avg, exp.Sum, exp.Min, exp.Max):
        agg.replace(_AGG_SWAPS[type(agg)](this=agg.this.copy()))
        return True
    return False


def _change_limit(root: exp.Expression, schema: SchemaInfo) -> bool:
    limit = root.args.get("limit")
    if limit is None or not isinstance(limit.expression, exp.Literal):
        return False
    n = int(limit.expression.this)
    limit.set("expression", exp.Literal.number(n + 5 if n > 1 else 3))
    return True


def _tables_of(root: exp.Expression) -> list[str]:
    return [t.name for t in root.find_all(exp.Table)]


def _change_literal(root: exp.Expression, schema: SchemaInfo) -> bool:
    known = {t.name: t for t in schema.tables}
    tables = [known[n] for n in _tables_of(root) if n in known]
    for eq in root.find_all(exp.EQ):
        col, lit = eq.this, eq.expression
        if isinstance(col, exp.Lower):  # lower(status) = 'delivered'
            col = col.this
        if not (isinstance(col, exp.Column) and isinstance(lit, exp.Literal) and lit.is_string):
            continue
        for t in tables:
            try:
                info = t.column(col.name)
            except KeyError:
                continue
            others = [v for v in (info.sample_values or []) if v.lower() != str(lit.this).lower()
                      and v == v.lower()]
            if others:
                lit.set("this", sorted(others)[0])
                return True
    return False


def _numeric_columns(schema: SchemaInfo, table: str) -> list[str]:
    t = schema.table(table)
    fk_cols = {c for fk in t.foreign_keys for c in fk.columns}
    return [c.name for c in t.columns if c.kind == "numeric" and not c.is_primary_key
            and c.name not in fk_cols and not c.sensitive and c.name != "order_ref"]


def _swap_column(root: exp.Expression, schema: SchemaInfo) -> bool:
    known = {t.name for t in schema.tables}
    tables = [n for n in _tables_of(root) if n in known]
    for agg in root.find_all(exp.Avg, exp.Sum, exp.Min, exp.Max):
        col = agg.find(exp.Column)
        if col is None:
            continue
        for t in tables:
            names = _numeric_columns(schema, t)
            if col.name in names and len(names) > 1:
                alt = next(n for n in names if n != col.name)
                col.set("this", exp.to_identifier(alt))
                return True
    return False


def _drop_distinct(root: exp.Expression, schema: SchemaInfo) -> bool:
    for count in root.find_all(exp.Count):
        if isinstance(count.this, exp.Distinct):
            inner = count.this.expressions[0].copy() if count.this.expressions else None
            if inner is not None:
                count.set("this", inner)
                return True
    return False


MUTATORS = {
    "year_shift": _year_shift,
    "flip_order": _flip_order,
    "drop_filter": _drop_filter,
    "swap_agg": _swap_agg,
    "change_limit": _change_limit,
    "change_literal": _change_literal,
    "swap_column": _swap_column,
    "drop_distinct": _drop_distinct,
}


def mutate_sql(sql: str, schema: SchemaInfo, kinds: list[str] | None = None) -> list[Mutation]:
    """All valid mutants of `sql` (at most one per kind), in a fixed order."""
    out: list[Mutation] = []
    for kind in kinds or list(MUTATORS):
        root = sqlglot.parse_one(sql, read=DIALECT)
        if not MUTATORS[kind](root, schema):
            continue
        new = root.sql(dialect=DIALECT, comments=False)
        if new == sqlglot.parse_one(sql, read=DIALECT).sql(dialect=DIALECT, comments=False):
            continue
        if analyze_sql(new, schema).ok:
            out.append(Mutation(kind, new))
    return out
