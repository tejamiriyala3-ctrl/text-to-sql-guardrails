"""Are two query results the same answer?

Correct queries rarely return byte-identical output, so the comparison normalises first:
  - column aliases and column order do not matter (columns are matched by their VALUES)
  - row order matters only if BOTH queries have an ORDER BY; otherwise rows are compared as a multiset
  - numbers are equal within a tolerance, and a ROUND()ed value equals the value it rounds
  - a date equals the same day at midnight; NULL equals NULL; Decimal equals float
  - one side may have an extra helper column
  - a top-N list whose numbers match but whose labels differ is a TIE, not a contradiction

It deliberately does NOT call a subset or superset "partial agreement": a dropped filter returns a
superset of the right rows, and that is exactly the error this step exists to catch.
"""
from __future__ import annotations

import datetime as dt
import math
from collections import defaultdict
from dataclasses import dataclass, field
from decimal import ROUND_HALF_EVEN, ROUND_HALF_UP, Decimal
from typing import Any, Literal

import pandas as pd

from text2sql.validation.models import Compare

Level = Literal["exact", "equivalent", "partial", "different", "not_compared"]


@dataclass
class ResultInput:
    frame: pd.DataFrame
    ordered: bool            # the AUTHOR's SQL has an ORDER BY (not the guardrail's rewrite)
    limited: bool            # the AUTHOR's SQL has its own LIMIT
    truncated: bool = False  # cut at the row cap


@dataclass
class Comparison:
    level: Level
    description: str = ""
    notes: list[str] = field(default_factory=list)
    tie_risk: bool = False


# ------------------------------------------------------------------ normalisation
def norm(v: Any) -> Any:
    """One comparable Python value: None, bool, Decimal, datetime or str."""
    if v is None or v is pd.NA or v is pd.NaT:
        return None
    if hasattr(v, "item") and not isinstance(v, (str, bytes)):          # numpy scalar
        try:
            v = v.item()
        except (ValueError, AttributeError):
            pass
    if isinstance(v, float) and math.isnan(v):
        return None
    if isinstance(v, bool):
        return v
    if isinstance(v, int):
        return Decimal(v)
    if isinstance(v, float):
        return Decimal(repr(v)) if math.isfinite(v) else str(v)
    if isinstance(v, Decimal):
        return v if v.is_finite() else str(v)
    if isinstance(v, pd.Timestamp):
        v = v.to_pydatetime()
    if isinstance(v, dt.datetime):
        return v.replace(tzinfo=None)
    if isinstance(v, dt.date):
        return dt.datetime.combine(v, dt.time.min)
    return v if isinstance(v, str) else str(v)


def _decimals(d: Decimal) -> int:
    e = d.as_tuple().exponent
    return -e if isinstance(e, int) and e < 0 else 0


def num_eq(a: Decimal, b: Decimal, cfg: Compare) -> bool:
    if a == b:
        return True
    if abs(a - b) <= Decimal(str(cfg.abs_tolerance)) + Decimal(str(cfg.rel_tolerance)) * max(abs(a), abs(b)):
        return True
    for x, y in ((a, b), (b, a)):                       # is x the value y rounded to fewer decimals?
        dx = _decimals(x)
        if dx < _decimals(y):
            q = Decimal(1).scaleb(-dx)
            if any(y.quantize(q, rounding=mode) == x.quantize(q) for mode in (ROUND_HALF_UP, ROUND_HALF_EVEN)):
                return True
    return False


def cell_eq(a: Any, b: Any, cfg: Compare) -> bool:
    if a is None or b is None:
        return a is None and b is None
    if isinstance(a, Decimal) and isinstance(b, Decimal):
        return num_eq(a, b, cfg)
    return type(a) is type(b) and a == b


def _is_num(v: Any) -> bool:
    return isinstance(v, Decimal)


def _sortkey(v: Any) -> tuple:
    if v is None:
        return (0, 0)
    if isinstance(v, bool):
        return (3, int(v))
    if isinstance(v, Decimal):
        return (1, round(float(v), 6))
    if isinstance(v, dt.datetime):
        return (2, v.isoformat())
    return (4, str(v))


def _fmt(v: Any) -> str:
    if v is None:
        return "NULL"
    if isinstance(v, Decimal):
        return format(v.normalize(), "f") if v == v.to_integral_value() or abs(v) < 1e15 else str(v)
    if isinstance(v, dt.datetime):
        return v.date().isoformat() if v.time() == dt.time.min else v.isoformat(sep=" ")
    s = str(v)
    return s if len(s) <= 40 else s[:37] + "..."


def _fmt_row(row: tuple) -> str:
    return "(" + ", ".join(_fmt(v) for v in row) + ")"


# ------------------------------------------------------------------ the comparison
def _columns(frame: pd.DataFrame) -> list[list[Any]]:
    return [[norm(v) for v in frame.iloc[:, i].tolist()] for i in range(frame.shape[1])]


def _same_column(ca: list[Any], cb: list[Any], cfg: Compare) -> bool:
    """Equal as multisets of values (row order ignored), within tolerance."""
    if len(ca) != len(cb):
        return False
    sa, sb = sorted(ca, key=_sortkey), sorted(cb, key=_sortkey)
    return all(cell_eq(x, y, cfg) for x, y in zip(sa, sb))


def _match_columns(A: list[list[Any]], B: list[list[Any]], cfg: Compare) -> list[tuple[int, int]]:
    if len(A) == len(B) and all(_same_column(a, b, cfg) for a, b in zip(A, B)):
        return [(i, i) for i in range(len(A))]            # positions already line up
    pairs, used = [], set()
    for i, a in enumerate(A):
        for j, b in enumerate(B):
            if j not in used and _same_column(a, b, cfg):
                pairs.append((i, j))
                used.add(j)
                break
    return pairs


def _row_eq(ra: tuple, rb: tuple, cfg: Compare) -> bool:
    return all(cell_eq(x, y, cfg) for x, y in zip(ra, rb))


def _multiset_diff(ra: list[tuple], rb: list[tuple], cfg: Compare) -> tuple[list[tuple], list[tuple]]:
    """Rows only in A, rows only in B. Rows are bucketed by their non-numeric cells, then matched
    greedily within a bucket using the numeric tolerance."""
    def bucket(rows):
        d = defaultdict(list)
        for r in rows:
            d[tuple(None if _is_num(v) else v for v in r)].append(r)
        return d
    ba, bb = bucket(ra), bucket(rb)
    only_a, only_b = [], []
    for key in set(ba) | set(bb):
        left, right = list(ba.get(key, [])), list(bb.get(key, []))
        for r in left:
            hit = next((k for k, s in enumerate(right) if _row_eq(r, s, cfg)), None)
            if hit is None:
                only_a.append(r)
            else:
                right.pop(hit)
        only_b += right
    return only_a, only_b


def _delta(a: Any, b: Any) -> str:
    if _is_num(a) and _is_num(b) and a != 0:
        return f" ({(b - a) / abs(a) * 100:+.1f}%)"
    return ""


def compare_results(a: ResultInput, b: ResultInput, cfg: Compare | None = None) -> Comparison:
    cfg = cfg or Compare()
    if a.truncated or b.truncated:
        return Comparison("not_compared", "a result was cut at the row cap, so the full results cannot be compared")
    na, nb = len(a.frame), len(b.frame)
    if na == 0 and nb == 0:
        return Comparison("equivalent", notes=["both results are empty, which is weak evidence"])
    if na != nb:
        return Comparison("different", f"the first query returns {na} row(s), the second {nb}")

    A, B = _columns(a.frame), _columns(b.frame)
    pairs = _match_columns(A, B, cfg)
    ua = [i for i in range(len(A)) if i not in {p[0] for p in pairs}]
    ub = [j for j in range(len(B)) if j not in {p[1] for p in pairs}]
    if len(A) == len(B) and (ua or ub):
        # Same shape but a column differs: compare position by position so the difference can be
        # described ("770 against 1652"), instead of only saying that no columns match.
        pairs, ua, ub = [(i, i) for i in range(len(A))], [], []
    if not pairs:
        return Comparison("different", "no column of one result has the same values as a column of the other "
                          f"(first rows: {_fmt_row(tuple(c[0] for c in A))} against {_fmt_row(tuple(c[0] for c in B))})")
    names_a, names_b = [str(c) for c in a.frame.columns], [str(c) for c in b.frame.columns]
    if ua and ub:
        return Comparison("different", "column(s) "
                          f"{', '.join(names_a[i] for i in ua)} (first) and {', '.join(names_b[j] for j in ub)} "
                          "(second) have values with no counterpart in the other result")
    notes = []
    if ua:
        notes.append(f"extra column(s) in the first result: {', '.join(names_a[i] for i in ua)}")
    if ub:
        notes.append(f"extra column(s) in the second result: {', '.join(names_b[j] for j in ub)}")

    rows_a = [tuple(A[i][r] for i, _ in pairs) for r in range(na)]
    rows_b = [tuple(B[j][r] for _, j in pairs) for r in range(nb)]
    both_ordered = a.ordered and b.ordered
    if both_ordered:
        bad = [r for r in range(na) if not _row_eq(rows_a[r], rows_b[r], cfg)]
        only_a = [rows_a[r] for r in bad]
        only_b = [rows_b[r] for r in bad]
    else:
        only_a, only_b = _multiset_diff(rows_a, rows_b, cfg)

    if not only_a and not only_b:
        exact = (len(pairs) == len(A) == len(B) and names_a == names_b and all(
            x == y for ra, rb in zip(rows_a, rows_b) for x, y in zip(ra, rb)))
        return Comparison("exact" if exact and not notes else "equivalent", notes=notes)

    # ---- they differ
    arbitrary = (a.limited and not a.ordered) or (b.limited and not b.ordered)
    if arbitrary:
        return Comparison("not_compared", "a query has LIMIT without ORDER BY, which picks rows arbitrarily; "
                                          "differing rows prove nothing")
    if both_ordered and a.limited and b.limited:                       # top-N: are the NUMBERS the same?
        num_cols = [k for k in range(len(pairs)) if all(_is_num(r[k]) or r[k] is None for r in rows_a + rows_b)]
        if num_cols and len(num_cols) < len(pairs) and all(
                cell_eq(rows_a[r][k], rows_b[r][k], cfg) for r in range(na) for k in num_cols):
            return Comparison("partial", "the top-N values are identical but the labels differ where values tie "
                              f"(e.g. {_fmt_row(only_a[0])} against {_fmt_row(only_b[0])})", notes, tie_risk=True)

    if na == 1:
        ra, rb = rows_a[0], rows_b[0]
        k = next(k for k in range(len(ra)) if not cell_eq(ra[k], rb[k], cfg))
        return Comparison("different", f"the first query gives {_fmt(ra[k])}, the second {_fmt(rb[k])}{_delta(ra[k], rb[k])}", notes)
    shown_a = "; ".join(_fmt_row(r) for r in only_a[:3])
    shown_b = "; ".join(_fmt_row(r) for r in only_b[:3])
    return Comparison("different", f"{len(only_a)} row(s) of the first result have no match in the second "
                      f"(e.g. {shown_a}); {len(only_b)} row(s) of the second have none in the first (e.g. {shown_b})", notes)
