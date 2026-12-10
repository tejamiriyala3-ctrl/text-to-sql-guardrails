"""Deterministic checks of the user's question against the SQL (no LLM, no database).

These catch the mistakes an embedding cannot see: "2025" and "2024" embed almost identically.
A finding is a CONFLICT, not a verdict: the verifier asks the judge to confirm it, because
the check only understands plain date literals, EXTRACT(YEAR ...), LIMIT and ORDER BY. A
query that expresses its period some other way (to_char, date_trunc) can be flagged wrongly;
the judge sees the flag and decides.

What is checked, only when the question states it:
    years / months / quarters  vs the periods the SQL's date comparisons cover
    "top 5", "3 lowest"        vs LIMIT
    most/highest/top vs least/lowest/bottom   vs the direction of the first ORDER BY key
"""
from __future__ import annotations

import calendar
import re
from dataclasses import dataclass, field
from datetime import date, timedelta

import sqlglot
from sqlglot import exp

from text2sql.generation.sql_analysis import DIALECT, QUERY_ROOTS

_MONTHS = {name: i for i, name in enumerate(calendar.month_name) if name}
_MONTH_ABBR = {name: i for i, name in enumerate(calendar.month_abbr) if name and name != "May"}
_NUMBER_WORDS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7,
                 "eight": 8, "nine": 9, "ten": 10, "twenty": 20}
_NUM = r"(\d+|" + "|".join(_NUMBER_WORDS) + r")"
_HIGH = {"most", "highest", "top", "largest", "biggest", "best", "greatest", "maximum", "latest",
         "newest", "longest"}
_LOW = {"least", "lowest", "fewest", "smallest", "worst", "cheapest", "minimum", "bottom", "oldest",
        "earliest", "shortest", "fastest", "quickest", "slowest"}
_RANK_WORDS = r"(?:most|least|highest|lowest|largest|smallest|best|worst|top|biggest|cheapest|expensive|" \
              r"recent|latest|newest|oldest|earliest|fewest|bottom)"
_OPEN_ENDED = re.compile(r"\b(since|after|before|until|till|from|starting|through|between|prior|earlier|later|onward|onwards)\b", re.I)
_DATE_LIT = re.compile(r"^(\d{4})-(\d{2})-(\d{2})")


# ------------------------------------------------------------------ question side
@dataclass(frozen=True)
class QuestionFacts:
    years: frozenset[int]
    months: frozenset[int]        # month numbers named in the question
    quarters: frozenset[int]
    limit: int | None
    direction: str | None         # "high", "low" or None (absent or contradictory)


def _to_int(token: str) -> int:
    return int(token) if token.isdigit() else _NUMBER_WORDS[token.lower()]


def question_facts(question: str) -> QuestionFacts:
    years = frozenset(int(y) for y in re.findall(r"\b((?:19|20)\d{2})\b", question))
    months = {n for name, n in _MONTHS.items() if re.search(rf"\b{name}\b", question)}  # case-sensitive: "May"
    months |= {n for name, n in _MONTH_ABBR.items() if re.search(rf"\b{name}\b\.?", question)}
    quarters = frozenset(int(q) for q in re.findall(r"\bQ([1-4])\b", question))

    limit = None
    m = (re.search(rf"\b(?:top|first|bottom)\s+{_NUM}\b", question, re.I)
         or re.search(rf"\b{_NUM}\s+(?:\w+\s+)?{_RANK_WORDS}\b", question, re.I))
    if m:
        limit = _to_int(m.group(1))

    words = {w.lower() for w in re.findall(r"[A-Za-z]+", question)}
    high, low = bool(words & _HIGH), bool(words & _LOW)
    direction = "high" if high and not low else "low" if low and not high else None
    return QuestionFacts(years, frozenset(months), quarters, limit, direction)


# ------------------------------------------------------------------ SQL side
@dataclass
class SQLFacts:
    closed_periods: list[tuple[date, date]] = field(default_factory=list)  # [start, end_exclusive)
    years_eq: set[int] = field(default_factory=set)     # EXTRACT(YEAR FROM x) = n
    months_eq: set[int] = field(default_factory=set)    # EXTRACT(MONTH FROM x) = n
    open_date_bounds: bool = False                      # a date comparison with only one bound
    any_date_literal: bool = False
    limits: set[int] = field(default_factory=set)
    order_desc: bool | None = None                      # direction of the first ORDER BY key

    @property
    def has_period_info(self) -> bool:
        return bool(self.closed_periods or self.years_eq or self.months_eq)


def _date_of(node: exp.Expression) -> date | None:
    """A date literal on one side of a comparison (bare, or wrapped in CAST / DATE '...')."""
    if node.find(exp.Column):
        return None
    for lit in ([node] if isinstance(node, exp.Literal) else []) + list(node.find_all(exp.Literal)):
        m = _DATE_LIT.match(str(lit.this)) if lit.is_string else None
        if m:
            try:
                return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
            except ValueError:
                return None
    return None


def _col_key(node: exp.Expression) -> str | None:
    col = node.find(exp.Column)
    return f"{col.table}.{col.name}" if col is not None else None


def sql_facts(sql: str) -> SQLFacts | None:
    """None if the SQL cannot be parsed to a query (the verifier then relies on the LLM only)."""
    try:
        root = sqlglot.parse_one(sql, read=DIALECT)
    except Exception:  # noqa: BLE001
        return None
    if not isinstance(root, QUERY_ROOTS) and not isinstance(root, exp.Subquery):
        return None
    f = SQLFacts()
    lowers: dict[str, list[date]] = {}
    uppers: dict[str, list[date]] = {}
    for node in root.find_all(exp.GTE, exp.GT, exp.LT, exp.LTE, exp.EQ, exp.Between):
        if isinstance(node, exp.Between):
            col, lo, hi = _col_key(node.this), _date_of(node.args["low"]), _date_of(node.args["high"])
            if col and lo and hi:
                f.any_date_literal = True
                f.closed_periods.append((lo, hi + timedelta(days=1)))
            continue
        left, right = node.this, node.expression
        # EXTRACT(YEAR/MONTH FROM col) = n
        for a, b in ((left, right), (right, left)):
            if isinstance(a, exp.Extract) and isinstance(node, exp.EQ) and isinstance(b, exp.Literal) and not b.is_string:
                unit = str(a.this.name if hasattr(a.this, "name") else a.this).upper()
                if unit == "YEAR":
                    f.years_eq.add(int(b.this))
                elif unit == "MONTH":
                    f.months_eq.add(int(b.this))
        for a, b, flipped in ((left, right, False), (right, left, True)):
            col, d = _col_key(a), _date_of(b)
            if col is None or d is None or isinstance(a, exp.Extract):
                continue
            f.any_date_literal = True
            kind = type(node)
            if flipped:  # literal on the left: swap the direction
                kind = {exp.GTE: exp.LTE, exp.GT: exp.LT, exp.LTE: exp.GTE, exp.LT: exp.GT}.get(kind, kind)
            if kind is exp.EQ:
                f.closed_periods.append((d, d + timedelta(days=1)))
            elif kind in (exp.GTE, exp.GT):
                lowers.setdefault(col, []).append(d if kind is exp.GTE else d + timedelta(days=1))
            else:  # LT / LTE: exclusive end
                uppers.setdefault(col, []).append(d if kind is exp.LT else d + timedelta(days=1))
            break
    for col in set(lowers) | set(uppers):
        if col in lowers and col in uppers:
            f.closed_periods.append((max(lowers[col]), min(uppers[col])))
        else:
            f.open_date_bounds = True
    for lim in root.find_all(exp.Limit):
        v = lim.expression
        if isinstance(v, exp.Literal) and not v.is_string and str(v.this).isdigit():
            f.limits.add(int(v.this))
    order = root.args.get("order")
    if order is not None and order.expressions:
        first = order.expressions[0]
        f.order_desc = bool(first.args.get("desc"))
    return f


def _covered_months(f: SQLFacts) -> set[tuple[int, int]]:
    out: set[tuple[int, int]] = set()
    for start, end in f.closed_periods:
        d = date(start.year, start.month, 1)
        stop = end - timedelta(days=1)
        n = 0
        while d <= stop and n < 600:
            out.add((d.year, d.month))
            d = date(d.year + (d.month == 12), d.month % 12 + 1, 1)
            n += 1
    return out


def _fmt_months(months: set[tuple[int, int]]) -> str:
    ys = sorted({y for y, _ in months})
    parts = []
    for y in ys:
        ms = sorted(m for yy, m in months if yy == y)
        parts.append(str(y) if len(ms) == 12 else f"{y}: {', '.join(calendar.month_abbr[m] for m in ms)}")
    return "; ".join(parts) or "nothing"


# ------------------------------------------------------------------ comparison
def check_facts(question: str, sql: str) -> list[str]:
    """Conflicts between what the question states and what the SQL does. Empty list = none found
    (which is NOT a verdict that they agree)."""
    q = question_facts(question)
    s = sql_facts(sql)
    if s is None:
        return []
    out: list[str] = []

    # ---- period
    q_months_any = set(q.months)
    for qt in q.quarters:
        q_months_any |= set(range(3 * qt - 2, 3 * qt + 1))
    if q.years or q_months_any:
        covered = _covered_months(s)
        year_hits = {y for y, _ in covered} | s.years_eq
        month_hits = {m for _, m in covered} | s.months_eq
        if not s.has_period_info:
            if not s.any_date_literal and not s.open_date_bounds:
                what = ", ".join(map(str, sorted(q.years))) or "a month or quarter"
                out.append(f"the question names {what} but the SQL has no date filter")
            elif s.open_date_bounds and not _OPEN_ENDED.search(question):
                # e.g. "in 2025" answered with order_date >= '2025-01-01' and no upper bound: the
                # classic result of a dropped filter. "since 2025" / "after March" legitimately has one.
                out.append("the question names a period but the SQL bounds the date on one side only")
        else:
            if q.years and (covered or s.years_eq):
                if q.years != year_hits:
                    out.append(f"the question says {', '.join(map(str, sorted(q.years)))}, "
                               f"the SQL covers {', '.join(map(str, sorted(year_hits)))}")
                elif not q_months_any and covered and not s.years_eq:
                    expected = {(y, m) for y in q.years for m in range(1, 13)}
                    if covered != expected:
                        out.append(f"the question says {', '.join(map(str, sorted(q.years)))} (the whole year), "
                                   f"the SQL covers {_fmt_months(covered)}")
            if q_months_any and (covered or s.months_eq) and q_months_any != month_hits:
                names = ", ".join(calendar.month_abbr[m] for m in sorted(q_months_any))
                have = ", ".join(calendar.month_abbr[m] for m in sorted(month_hits))
                out.append(f"the question names {names}, the SQL covers {have}")

    # ---- limit
    if q.limit is not None and q.limit not in s.limits:
        have = f"LIMIT {', '.join(map(str, sorted(s.limits)))}" if s.limits else "no LIMIT"
        out.append(f"the question asks for {q.limit} rows, the SQL has {have}")

    # ---- ranking direction
    if q.direction and s.order_desc is not None:
        if q.direction == "high" and not s.order_desc:
            out.append("the question asks for the highest/most, the SQL sorts ascending")
        if q.direction == "low" and s.order_desc:
            out.append("the question asks for the lowest/least, the SQL sorts descending")
    return out
