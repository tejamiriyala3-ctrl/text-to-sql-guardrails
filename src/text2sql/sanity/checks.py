"""The checks. Each takes a Ctx and returns ONE CheckResult: pass, flag (with findings) or skip.

A check passes only if it actually examined something that could have flagged. "Not applicable"
is a skip, and skips are excluded from the pass rate: a check that did not run proves nothing.

Findings are either
    impossible   cannot be right for this data (an average above the column's maximum)
    suspicious   usually wrong, occasionally legitimate (a case-sensitive filter, an empty result)
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Callable

import pandas as pd
from sqlglot import exp

from text2sql.sanity.lineage import Output, QueryModel
from text2sql.sanity.models import CheckResult, Finding, SanityConfig
from text2sql.schema.models import ColumnInfo, SchemaInfo

_PCT_NAME = re.compile(r"(pct|percent|percentage)", re.I)


@dataclass
class Ctx:
    schema: SchemaInfo
    model: QueryModel
    frame: pd.DataFrame
    row_count: int
    truncated: bool
    cfg: SanityConfig
    children: dict[str, set[str]]       # parent table -> tables with a (declared or hinted) FK to it

    def ancestors(self, tables: set[str]) -> set[str]:
        """Every table reachable by following foreign keys UP from `tables` (their parents, grandparents...)."""
        parents: dict[str, set[str]] = {}
        for parent, kids in self.children.items():
            for kid in kids:
                parents.setdefault(kid, set()).add(parent)
        seen, stack = set(), list(tables)
        while stack:
            for p in parents.get(stack.pop(), ()):
                if p not in seen:
                    seen.add(p)
                    stack.append(p)
        return seen

    def profile(self, table: str | None, column: str | None) -> ColumnInfo | None:
        if not table or not column:
            return None
        try:
            col = self.schema.table(table).column(column)
        except KeyError:
            return None
        return None if col.sensitive else col

    def aligned(self) -> bool:
        return self.frame.shape[1] == len(self.model.outputs)

    def values(self, out: Output) -> list[Any]:
        return [v for v in self.frame.iloc[:, out.index].tolist() if not _is_null(v)]


# ------------------------------------------------------------------ helpers
def _is_null(v: Any) -> bool:
    try:
        return bool(pd.isna(v))
    except (TypeError, ValueError):
        return False


def _dec(v: Any) -> Decimal | None:
    if v is None or isinstance(v, bool) or _is_null(v):
        return None
    try:
        d = Decimal(str(v))
    except (InvalidOperation, ValueError):
        return None
    return d if d.is_finite() else None


def _ts(v: str | None) -> datetime | None:
    try:
        return datetime.fromisoformat(v) if v else None
    except ValueError:
        return None


def _lit(node: exp.Expression) -> tuple[str, Any] | None:
    """('str'|'date'|'num', value) for a literal, a CAST/DATE literal, or a negative number."""
    if isinstance(node, exp.Neg) and isinstance(node.this, exp.Literal) and not node.this.is_string:
        d = _dec(f"-{node.this.this}")
        return ("num", d) if d is not None else None
    if isinstance(node, exp.Cast) and isinstance(node.this, exp.Literal) and node.this.is_string:
        t = _ts(str(node.this.this))
        return ("date", t) if t else None
    if isinstance(node, exp.Literal):
        if node.is_string:
            return ("str", str(node.this))
        d = _dec(node.this)
        return ("num", d) if d is not None else None
    return None


def _colref(node: exp.Expression, m: QueryModel) -> tuple[str, str, str | None] | None:
    """(table, column, wrapper) where wrapper is None or 'lower'."""
    wrapper = None
    if isinstance(node, exp.Lower):
        wrapper, node = "lower", node.this
    if isinstance(node, exp.Column) and node.table in m.alias_to_table:
        return m.alias_to_table[node.table], node.name, wrapper
    return None


def _decs(values) -> list[Decimal]:
    return [d for d in (_dec(v) for v in values) if d is not None]


def _result(check: str, findings: list[Finding], examined: bool, skip_reason: str = "") -> CheckResult:
    if not examined:
        return CheckResult(check=check, outcome="skip", reason=skip_reason)
    return CheckResult(check=check, outcome="flag" if findings else "pass", findings=findings)


# ------------------------------------------------------------------ result-based checks
def aggregate_in_range(c: Ctx) -> CheckResult:
    name, findings, examined = "aggregate_in_range", [], False
    if not c.aligned():
        return _result(name, [], False, "output columns could not be matched to the result")
    for o in c.model.outputs:
        if o.kind != "agg" or o.func not in ("avg", "min", "max", "sum") or not o.table:
            continue
        col = c.profile(o.table, o.column)
        lo, hi = (_dec(col.min_value), _dec(col.max_value)) if col and col.kind == "numeric" else (None, None)
        if lo is None or hi is None:
            continue
        tol = Decimal("0.5") * Decimal(10) ** -(o.round_digits or 0) if o.round_digits is not None else Decimal(0)
        for v in _decs(c.values(o)):
            examined = True
            if o.func in ("avg", "min", "max") and not (lo - tol <= v <= hi + tol):
                findings.append(Finding(check=name, kind="impossible", evidence={"value": float(v), "min": float(lo), "max": float(hi)},
                    message=f"{o.func.upper()}({o.table}.{o.column}) returned {v}, but every value in that column "
                            f"lies between {lo} and {hi}, so no average, minimum or maximum can fall outside it"))
            if o.func == "sum" and lo >= 0 and v < -tol:
                findings.append(Finding(check=name, kind="impossible", evidence={"value": float(v)},
                    message=f"SUM({o.table}.{o.column}) returned {v}, but the column is never negative"))
    return _result(name, findings, examined, "no AVG/MIN/MAX/SUM over a profiled numeric column")


def count_within_table(c: Ctx) -> CheckResult:
    name, findings, examined = "count_within_table", [], False
    if not c.aligned():
        return _result(name, [], False, "output columns could not be matched to the result")
    for o in c.model.outputs:
        if o.kind != "agg" or o.func != "count":
            continue
        tables = sorted(o.arg_tables) if (o.arg_tables and not o.star) else c.model.tables
        sizes = [c.schema.table(t).row_estimate for t in tables if t in {x.name for x in c.schema.tables}]
        if not sizes or any(s is None for s in sizes):
            continue
        limit = max(sizes)
        if o.distinct and o.table:                      # COUNT(DISTINCT col) is also bounded by the values col can take
            col = c.profile(o.table, o.column)
            lo_, hi_ = (_dec(col.min_value), _dec(col.max_value)) if col else (None, None)
            if col and col.distinct_count is not None:
                limit = min(limit, col.distinct_count)
            elif col and col.type.upper().startswith(("INT", "BIGINT", "SMALLINT")) and lo_ is not None and hi_ is not None:
                limit = min(limit, int(hi_ - lo_) + 1)
        bound = limit * Decimal(str(c.cfg.count_vs_table.tolerance))
        for v in _decs(c.values(o)):
            examined = True
            if v > bound:
                single = len(c.model.tables) == 1
                findings.append(Finding(check=name, kind="impossible" if single else "suspicious",
                    evidence={"value": float(v), "upper_bound": limit},
                    message=f"COUNT returned {v:,}, more than the {limit:,} {'distinct values' if o.distinct else 'rows'} possible here"
                            + ("" if single else "; a join is probably multiplying rows (fan-out) or lacks a join condition")))
    return _result(name, findings, examined, "no COUNT in the output")


def empty_result(c: Ctx) -> CheckResult:
    name = "empty_result"
    outs = c.model.outputs
    if c.model.has_aggregate and not c.model.has_group and outs and all(o.kind == "agg" for o in outs) and c.aligned() and c.row_count == 1:
        vals = [c.frame.iloc[0, o.index] for o in outs]
        empty = all(_is_null(v) or (o.func == "count" and _dec(v) == 0) for v, o in zip(vals, outs))
    else:
        empty = c.row_count == 0
    if empty:
        return CheckResult(check=name, outcome="flag", findings=[Finding(
            check=name, kind="suspicious", evidence={},
            message="no rows matched. That may be the right answer, but check the filter values and the date range")])
    return CheckResult(check=name, outcome="pass")


def null_heavy_columns(c: Ctx) -> CheckResult:
    name, findings, examined = "null_heavy_columns", [], False
    cfg = c.cfg.null_heavy
    if not c.aligned():
        return _result(name, [], False, "output columns could not be matched to the result")
    if c.row_count < cfg.min_rows:
        return _result(name, [], False, f"fewer than {cfg.min_rows} result rows")
    for o in c.model.outputs:
        col = c.profile(o.table, o.column) if o.kind == "column" else None
        if col is None or col.null_fraction is None:
            continue
        examined = True
        frac = float(c.frame.iloc[:, o.index].isna().mean())
        if frac >= cfg.min_fraction and frac - col.null_fraction >= cfg.min_excess:
            findings.append(Finding(check=name, kind="suspicious", evidence={"result_null_fraction": round(frac, 3), "column_null_fraction": col.null_fraction},
                message=f"{frac:.0%} of {o.table}.{o.column} is NULL in this result, against {col.null_fraction:.0%} in the table"
                        f"{' (first rows only)' if c.truncated else ''}; an outer join with no matching rows can do this"))
    return _result(name, findings, examined, "no plain profiled column in the output")


def duplicate_rows(c: Ctx) -> CheckResult:
    name = "duplicate_rows"
    m = c.model
    if m.has_aggregate or m.has_group or m.has_distinct or c.row_count < 2 or not c.aligned():
        return _result(name, [], False, "only for plain row listings with at least 2 rows")
    keys = [o for o in m.outputs if o.kind == "column" and o.column in c.schema.table(o.table).primary_key]
    if not keys:
        return _result(name, [], False, "no primary key in the output, so repeated rows are normal")
    n = int(c.frame.duplicated().sum())
    findings = [Finding(check=name, kind="suspicious", evidence={"duplicate_rows": n},
                message=f"{n} row(s) are exact copies of another row although the output includes the primary key "
                        f"{keys[0].table}.{keys[0].column}; a join is multiplying rows")] if n else []
    return _result(name, findings, True)


def percentage_range(c: Ctx) -> CheckResult:
    name, findings, examined = "percentage_range", [], False
    if not c.aligned():
        return _result(name, [], False, "output columns could not be matched to the result")
    tol = Decimal(str(c.cfg.percentage_tolerance))
    for o in c.model.outputs:
        if not _PCT_NAME.search(o.alias):
            continue
        for v in _decs(c.values(o)):
            examined = True
            if v < -tol or v > 100 + tol:
                findings.append(Finding(check=name, kind="impossible", evidence={"value": float(v)},
                    message=f"{o.alias} is {v}, but a percentage must be between 0 and 100"))
    return _result(name, findings, examined, "no percentage-named column")


# ------------------------------------------------------------------ SQL + profile checks (no result needed)
def _conditions(m: QueryModel) -> list[tuple[exp.Expression, bool]]:
    """Every equality-style condition in the query with a flag: True when it is a top-level AND-ed
    WHERE condition (a hard requirement on every row), False when it sits inside OR / CASE / FILTER /
    HAVING, where a value that never occurs makes the query suspicious but not provably empty."""
    top = {id(c) for c in m.conjuncts}
    out = [(c, True) for c in m.conjuncts]
    for node in m.root.find_all(exp.EQ, exp.In, exp.ILike):
        if id(node) not in top:
            out.append((node, False))
    return out


def _filtered_literals(c: Ctx) -> dict[tuple[str, str], set[str]]:
    """Every string each column is compared with, anywhere in the query. `status IN ('delivered',
    'Delivered')`, or the two OR-ed, covers both spellings, so neither one "misses" the other."""
    out: dict[tuple[str, str], set[str]] = {}
    for node in c.model.root.find_all(exp.EQ, exp.In):
        sides = [(node.this, node.expression), (node.expression, node.this)] if isinstance(node, exp.EQ) \
            else [(node.this, e) for e in node.expressions]
        for a, b in sides:
            ref, lit = _colref(a, c.model), _lit(b) if b is not None else None
            if ref and ref[2] is None and lit and lit[0] == "str":
                out.setdefault((ref[0], ref[1]), set()).add(lit[1])
    return out


def filter_values_known(c: Ctx) -> CheckResult:
    name, findings, examined = "filter_values_known", [], False
    covered = _filtered_literals(c)
    for cond, strict in _conditions(c.model):
        ref, lits = None, []
        if isinstance(cond, exp.EQ):
            for a, b in ((cond.this, cond.expression), (cond.expression, cond.this)):
                if _colref(a, c.model) and _lit(b) and _lit(b)[0] == "str":
                    ref, lits = _colref(a, c.model), [_lit(b)[1]]
        elif isinstance(cond, exp.In) and cond.expressions and not cond.args.get("query"):
            ref = _colref(cond.this, c.model)
            lits = [x[1] for x in map(_lit, cond.expressions) if x and x[0] == "str"]
            if len(lits) != len(cond.expressions):
                continue
        elif isinstance(cond, exp.ILike) and isinstance(cond.expression, exp.Literal) and cond.expression.is_string \
                and not re.search(r"[%_]", str(cond.expression.this)):
            r = _colref(cond.this, c.model)
            ref, lits = ((r[0], r[1], "lower") if r else None), [str(cond.expression.this).lower()]
        if not ref or not lits:
            continue
        table, column, wrapper = ref
        col = c.profile(table, column)
        if col is None or col.kind != "text" or not col.sample_values or col.distinct_count != len(col.sample_values):
            continue          # value list missing or incomplete (more distinct values than were sampled)
        known = set(col.sample_values)
        examined = True
        never = "impossible" if strict else "suspicious"   # outside the top-level AND chain, "never matches" is not proof
        for lit in lits:
            if wrapper == "lower":
                if lit not in {k.lower() for k in known}:     # a literal with capitals can never be in this set
                    findings.append(Finding(check=name, kind=never, evidence={"literal": lit},
                        message=f"{table}.{column} never contains '{lit}' once lowercased"
                                f"{' (lower() never returns capitals)' if lit != lit.lower() else ''}; "
                                f"its values are: {', '.join(sorted(known))}"))
            elif lit not in known:
                variants = sorted(k for k in known if k.lower() == lit.lower())
                findings.append(Finding(check=name, kind=never, evidence={"literal": lit},
                    message=f"{table}.{column} never contains '{lit}'" +
                            (f" (it contains {', '.join(repr(v) for v in variants)}; compare with lower())" if variants
                             else f"; its values are: {', '.join(sorted(known))}")))
            else:
                variants = sorted(k for k in known if k != lit and k.lower() == lit.lower()
                                  and k not in covered.get((table, column), set()))
                if variants:
                    findings.append(Finding(check=name, kind="suspicious", evidence={"literal": lit, "variants": variants},
                        message=f"{table}.{column} = '{lit}' is case-sensitive, but the column also contains "
                                f"{', '.join(repr(v) for v in variants)}; those rows are missed (use lower({column}))"))
    return _result(name, findings, examined, "no equality filter on a column with a fully known value list")


def filter_range_in_data(c: Ctx) -> CheckResult:
    name, findings, examined = "filter_range_in_data", [], False
    flip = {exp.GT: exp.LT, exp.GTE: exp.LTE, exp.LT: exp.GT, exp.LTE: exp.GTE, exp.EQ: exp.EQ}
    for cond in c.model.conjuncts:
        checks: list[tuple[tuple[str, str, str | None], type, tuple[str, Any]]] = []
        if isinstance(cond, (exp.GT, exp.GTE, exp.LT, exp.LTE, exp.EQ)):
            for a, b, op in ((cond.this, cond.expression, type(cond)), (cond.expression, cond.this, flip[type(cond)])):
                if _colref(a, c.model) and _lit(b) and _lit(b)[0] in ("num", "date", "str"):
                    checks.append((_colref(a, c.model), op, _lit(b)))
        elif isinstance(cond, exp.Between) and _colref(cond.this, c.model):
            lo, hi = _lit(cond.args["low"]), _lit(cond.args["high"])
            if lo and hi and lo[0] == hi[0]:
                checks += [(_colref(cond.this, c.model), exp.GTE, lo), (_colref(cond.this, c.model), exp.LTE, hi)]
        for (table, column, wrapper), op, (kind, value) in checks:
            col = c.profile(table, column)
            if col is None or wrapper:
                continue
            if kind == "str":                                   # a bare '2026-01-01' string compared with a date column
                if col.kind != "temporal" or _ts(value) is None:
                    continue
                kind, value = "date", _ts(value)
            if kind == "num" and col.kind == "numeric":
                lo, hi = _dec(col.min_value), _dec(col.max_value)
            elif kind == "date" and col.kind == "temporal":
                lo, hi = _ts(col.min_value), _ts(col.max_value)
            else:
                continue
            if lo is None or hi is None:
                continue
            examined = True
            # exact: ">= x" is empty only if x > max, but "> x" is already empty when x >= max (same for < and min)
            beyond_top = (op in (exp.GTE, exp.EQ) and value > hi) or (op is exp.GT and value >= hi)
            beyond_bottom = (op in (exp.LTE, exp.EQ) and value < lo) or (op is exp.LT and value <= lo)
            if beyond_top or beyond_bottom:
                findings.append(Finding(check=name, kind="impossible", evidence={"column": f"{table}.{column}"},
                    message=f"no row of {table}.{column} can match this filter: it asks for values "
                            f"{'above' if beyond_top else 'below'} {value.date() if kind == 'date' and value.time() == datetime.min.time() else value}, "
                            f"but the data spans {col.min_value} to {col.max_value}"))
    return _result(name, findings, examined, "no comparison of a profiled numeric/date column with a literal")


def fan_out_risk(c: Ctx) -> CheckResult:
    """SUM/AVG/COUNT(column) repeats a row once per match when the query also joins a table that can
    have many rows for it: a CHILD of the aggregated table, or a sibling child of a shared parent
    (order_items and payments both hang off orders). Joined PARENTS and grandparents are safe (many
    reviews per product, one product per review). COUNT(DISTINCT ...) is the fix, so it is exempt;
    COUNT(*) is exempt because it counts the joined grain, which may be exactly what was asked
    (that confusion is for the Step 9 verifier, which can read the question)."""
    name, findings, examined = "fan_out_risk", [], False
    m = c.model
    if len(m.tables) < 2:
        return _result(name, [], False, "no join")
    for o in m.outputs:
        if o.kind != "agg" or o.star or o.distinct or o.func not in ("sum", "avg", "count") or not o.arg_tables:
            continue
        examined = True
        risky = sorted(set(m.tables) - o.arg_tables - c.ancestors(o.arg_tables))
        if risky:
            anchor = sorted(o.arg_tables)[0]
            findings.append(Finding(check=name, kind="suspicious", evidence={"aggregated_table": anchor, "joined_tables": risky},
                message=f"{o.func.upper()} over {anchor} while also joining {', '.join(risky)}, which can have many rows per "
                        f"{anchor} row: each {anchor} row is counted once per match. "
                        f"Aggregate before joining, or use COUNT(DISTINCT ...)"))
    return _result(name, findings, examined, "no SUM/AVG/COUNT(column) in the output")


CHECKS: dict[str, Callable[[Ctx], CheckResult]] = {
    "filter_values_known": filter_values_known,
    "filter_range_in_data": filter_range_in_data,
    "aggregate_in_range": aggregate_in_range,
    "count_within_table": count_within_table,
    "fan_out_risk": fan_out_risk,
    "empty_result": empty_result,
    "null_heavy_columns": null_heavy_columns,
    "duplicate_rows": duplicate_rows,
    "percentage_range": percentage_range,
}
CHECK_NAMES = list(CHECKS)
