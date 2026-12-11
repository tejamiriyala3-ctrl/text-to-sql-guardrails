"""What does each output column of this query come from?

Sanity checks need to know that column 2 of the result is AVG(orders.total_amount), or the bare
column shipments.delivered_at, before they can compare it with that column's profile. This module
reads that off the qualified syntax tree. Anything it cannot read confidently is marked "other":
the checks then SKIP (not applicable), they never guess.

Positions, not names, identify output columns: `SELECT a.id, b.id` has two columns called "id".
"""
from __future__ import annotations

from dataclasses import dataclass, field

from sqlglot import exp

from text2sql.generation.sql_analysis import analyze_sql
from text2sql.schema.models import SchemaInfo

_AGGS = {exp.Avg: "avg", exp.Sum: "sum", exp.Min: "min", exp.Max: "max", exp.Count: "count"}


@dataclass
class Output:
    index: int
    alias: str
    kind: str                       # "column" | "agg" | "other"
    func: str | None = None         # avg / sum / min / max / count
    distinct: bool = False
    star: bool = False              # COUNT(*)
    table: str | None = None        # real table of the single argument column
    column: str | None = None
    arg_tables: set[str] = field(default_factory=set)   # every real table the argument touches
    round_digits: int | None = None  # ROUND(..., n) wrapped around it


@dataclass
class QueryModel:
    ok: bool
    reason: str = ""
    root: exp.Select | None = None
    alias_to_table: dict[str, str] = field(default_factory=dict)
    tables: list[str] = field(default_factory=list)        # real tables in this query's own FROM/JOIN
    outputs: list[Output] = field(default_factory=list)
    conjuncts: list[exp.Expression] = field(default_factory=list)   # top-level AND-ed WHERE conditions
    has_group: bool = False
    has_distinct: bool = False

    @property
    def has_aggregate(self) -> bool:
        return any(o.kind == "agg" for o in self.outputs)


def _conjuncts(cond: exp.Expression | None) -> list[exp.Expression]:
    out, stack = [], [cond] if cond is not None else []
    while stack:
        node = stack.pop()
        while isinstance(node, exp.Paren):
            node = node.this
        if isinstance(node, exp.And):
            stack += [node.expression, node.this]
        else:
            out.append(node)
    return out


def build_model(sql: str, schema: SchemaInfo) -> QueryModel:
    analysis = analyze_sql(sql, schema)
    if not analysis.ok or analysis.ast is None:
        return QueryModel(False, "SQL could not be analysed: " + "; ".join(analysis.errors))
    root = analysis.ast
    while isinstance(root, exp.Subquery) and not root.alias:
        root = root.this
    if not isinstance(root, exp.Select):
        return QueryModel(False, "set operation (UNION/INTERSECT/EXCEPT): lineage not attempted")

    known = {t.name for t in schema.tables}
    alias_to_table = {}
    for t in root.find_all(exp.Table):
        if t.name in known and t.find_ancestor(exp.Select) is root:
            alias_to_table[t.alias_or_name] = t.name
    model = QueryModel(True, root=root, alias_to_table=alias_to_table,
                       tables=sorted(set(alias_to_table.values())),
                       conjuncts=_conjuncts(root.args["where"].this) if root.args.get("where") else [],
                       has_group=bool(root.args.get("group")), has_distinct=bool(root.args.get("distinct")))

    for i, e in enumerate(root.expressions):
        out = Output(i, e.alias_or_name or f"col{i}", "other")
        inner = e.this if isinstance(e, exp.Alias) else e
        while isinstance(inner, (exp.Cast, exp.Round)):
            if isinstance(inner, exp.Round):
                d = inner.args.get("decimals")
                out.round_digits = int(d.this) if isinstance(d, exp.Literal) and not d.is_string else 0
            inner = inner.this
        if isinstance(inner, exp.Column):
            tbl = alias_to_table.get(inner.table)
            if tbl:
                out.kind, out.table, out.column, out.arg_tables = "column", tbl, inner.name, {tbl}
        elif type(inner) in _AGGS:
            out.func = _AGGS[type(inner)]
            arg = inner.this
            if isinstance(arg, exp.Distinct):
                out.distinct, arg = True, (arg.expressions[0] if len(arg.expressions) == 1 else None)
            if isinstance(arg, exp.Star):
                out.star = True
            out.kind = "agg"
            if arg is not None:
                out.arg_tables = {alias_to_table[c.table] for c in arg.find_all(exp.Column)
                                  if c.table in alias_to_table}
                if isinstance(arg, exp.Column) and arg.table in alias_to_table:
                    out.table, out.column = alias_to_table[arg.table], arg.name
        model.outputs.append(out)
    return model
