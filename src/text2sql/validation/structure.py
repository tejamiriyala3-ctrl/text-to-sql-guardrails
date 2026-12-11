"""Facts about a query's shape, read from its syntax tree (no database, no LLM)."""
from __future__ import annotations

import sqlglot
from sqlglot import exp

from text2sql.generation.sql_analysis import DIALECT


def _parse(sql: str) -> exp.Expression | None:
    try:
        return sqlglot.parse_one(sql, read=DIALECT)
    except Exception:  # noqa: BLE001
        return None


def _nested(select: exp.Select) -> bool:
    """True if this SELECT sits inside another query's body (a subquery), not a CTE definition,
    a UNION branch or a parenthesised top-level query."""
    p = select.parent
    while p is not None:
        if isinstance(p, exp.CTE):
            return False
        if isinstance(p, (exp.Select, exp.Subquery)) and not (isinstance(p, exp.Subquery) and p.parent is None):
            return True
        p = p.parent
    return False


def complexity(sql: str) -> list[str]:
    """Which 'complex' features the query has: join, subquery, cte, set_operation, window,
    multiple_aggregates, having. The trigger rule runs the second candidate only for these."""
    root = _parse(sql)
    if root is None:
        return []
    out = []
    if next(root.find_all(exp.Join), None) is not None:
        out.append("join")
    if any(_nested(s) for s in root.find_all(exp.Select)):
        out.append("subquery")
    if next(root.find_all(exp.With), None) is not None:
        out.append("cte")
    if isinstance(root, (exp.Union, exp.Intersect, exp.Except)) or next(root.find_all(exp.Union, exp.Intersect, exp.Except), None) is not None:
        out.append("set_operation")
    if next(root.find_all(exp.Window), None) is not None:
        out.append("window")
    if len(list(root.find_all(exp.AggFunc))) >= 2:
        out.append("multiple_aggregates")
    if next(root.find_all(exp.Having), None) is not None:
        out.append("having")
    return out


def shape(sql: str) -> tuple[bool, bool]:
    """(has ORDER BY, has its own LIMIT) at the top level of the AUTHOR's query."""
    root = _parse(sql)
    while isinstance(root, exp.Subquery):
        root = root.this
    if root is None:
        return False, False
    return bool(root.args.get("order")), bool(root.args.get("limit") or root.args.get("fetch"))


def signature(sql: str) -> tuple:
    """Coarse structural fingerprint: tables, join count, CTE/subquery use, aggregate kinds, grouping.
    Two queries with the same signature are less independent than their different text suggests."""
    root = _parse(sql)
    if root is None:
        return ()
    return (
        tuple(sorted({t.name for t in root.find_all(exp.Table)})),
        len(list(root.find_all(exp.Join))),
        next(root.find_all(exp.With), None) is not None,
        len(list(root.find_all(exp.Subquery))),
        tuple(sorted(type(a).__name__ for a in root.find_all(exp.AggFunc))),
        bool(root.args.get("group")),
    )
