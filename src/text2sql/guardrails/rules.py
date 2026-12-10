"""Guardrail rules. Each takes the parsed query (sqlglot AST) and returns RuleOutcomes.

Order of defence: allowlist of SHAPES first (one query, nothing that writes anywhere, only
known tables), denylists second (functions), then limits (depth, joins, rows, cost).
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from sqlglot import exp
from sqlglot.optimizer.qualify import qualify

from text2sql.generation.sql_analysis import DIALECT, schema_mapping
from text2sql.guardrails.config import GuardrailConfig
from text2sql.schema.models import SchemaInfo

Action = Literal["pass", "block", "warn", "rewrite"]

QUERY_ROOTS = (exp.Select, exp.Union, exp.Intersect, exp.Except)

# Node types that must not appear ANYWHERE in the tree (not just at the root): this is what
# catches "WITH d AS (DELETE ...) SELECT ...", SELECT ... INTO, FOR UPDATE/SHARE, and
# anything sqlglot could only parse as a raw Command (VACUUM, SET ROLE, LISTEN, ...).
# Looked up by name so the list survives sqlglot renaming a class between versions.
_FORBIDDEN_NAMES = [
    "Insert", "Update", "Delete", "Merge", "Create", "Drop", "Alter", "AlterTable",
    "TruncateTable", "Command", "Copy", "Grant", "Revoke", "Set", "Transaction", "Commit",
    "Rollback", "Into", "Lock", "LoadData", "Use", "Pragma", "Refresh", "Cache", "Uncache",
]
FORBIDDEN_NODES = tuple(t for n in _FORBIDDEN_NAMES if (t := getattr(exp, n, None)) is not None)

SYSTEM_SCHEMAS = {"pg_catalog", "information_schema", "pg_toast"}


@dataclass(frozen=True)
class RuleOutcome:
    rule: str
    action: Action
    message: str = ""


@dataclass(frozen=True)
class RuleContext:
    schema: SchemaInfo
    config: GuardrailConfig

    @property
    def known_tables(self) -> set[str]:
        return {t.name for t in self.schema.tables}

    @property
    def sensitive_columns(self) -> set[str]:
        return {f"{t.name}.{c.name}" for t in self.schema.tables for c in t.columns if c.sensitive}


def _ok(rule: str) -> list[RuleOutcome]:
    return [RuleOutcome(rule, "pass")]


def _cte_names(root: exp.Expression) -> set[str]:
    return {c.alias_or_name for c in root.find_all(exp.CTE)}


# ------------------------------------------------------------------ always-on rules
def structure(root: exp.Expression, ctx: RuleContext) -> list[RuleOutcome]:
    out = []
    if not isinstance(root, QUERY_ROOTS):
        out.append(RuleOutcome("structure", "block",
                               f"only read queries are allowed; got a {type(root).__name__.upper()} statement"))
    seen = sorted({type(n).__name__ for n in root.walk() if isinstance(n, FORBIDDEN_NODES)})
    if seen:
        out.append(RuleOutcome("structure", "block",
                               f"forbidden operation(s) inside the query: {', '.join(seen)}"))
    return out or _ok("structure")


def table_allowlist(root: exp.Expression, ctx: RuleContext) -> list[RuleOutcome]:
    """Only tables from the extracted application schema. Blocks system catalogs, other
    schemas and unknown tables (a user-edited query has not been through Step 5)."""
    out, ctes, known = [], _cte_names(root), ctx.known_tables
    for t in root.find_all(exp.Table):
        if not t.name:  # a table function such as generate_series(...): the function rule decides
            continue
        if t.name in ctes and not t.db:
            continue
        db = (t.db or "").lower()
        if t.catalog or db in SYSTEM_SCHEMAS or t.name.lower().startswith("pg_"):
            out.append(RuleOutcome("table_allowlist", "block", f"system catalog access: {t.sql()}"))
        elif db and db != ctx.schema.schema_name:
            out.append(RuleOutcome("table_allowlist", "block", f"schema not allowed: {t.sql()}"))
        elif t.name not in known:
            out.append(RuleOutcome("table_allowlist", "block", f"unknown table: {t.name}"))
    return out or _ok("table_allowlist")


# ------------------------------------------------------------------ configurable rules
def _func_name(f: exp.Func) -> str:
    return (f.name if isinstance(f, exp.Anonymous) else f.sql_name()).lower()


def function_denylist(root: exp.Expression, ctx: RuleContext) -> list[RuleOutcome]:
    cfg = ctx.config.function_denylist
    if not cfg.enabled:
        return _ok("function_denylist")
    names = {n.lower() for n in cfg.names}
    hits = sorted({
        name for f in root.find_all(exp.Func)
        if (name := _func_name(f)) in names
        or any(name.startswith(p) for p in cfg.prefixes)
        or any(c in name for c in cfg.contains)
    })
    if hits:
        return [RuleOutcome("function_denylist", "block", f"forbidden function(s): {', '.join(hits)}")]
    return _ok("function_denylist")


def sensitive_columns(root: exp.Expression, ctx: RuleContext) -> list[RuleOutcome]:
    """Personal-data columns may not appear in ANY select list (outer query, CTE or subquery;
    SELECT * is expanded first). Use in WHERE/JOIN is allowed (documented limitation)."""
    cfg = ctx.config.sensitive_columns
    if not cfg.enabled:
        return _ok("sensitive_columns")
    sensitive, hits = ctx.sensitive_columns, set()

    # Whole-row references. In PostgreSQL a table alias used as a VALUE is the entire row:
    # row_to_json(c), to_jsonb(c), json_agg(c), SELECT c, (c).email. After column
    # resolution these leave no Column node, so check the ORIGINAL tree: an unqualified
    # name equal to a table alias in scope. Blocked anywhere in the query (no legitimate
    # analytics needs a whole personal-data row).
    sensitive_tables = {ref.split(".")[0] for ref in sensitive}
    for sel in root.find_all(exp.Select):
        aliases = {t.alias_or_name: t.name for t in sel.find_all(exp.Table) if t.name}
        for col in sel.find_all(exp.Column):
            target = aliases.get(col.name)
            if not col.table and target in sensitive_tables:
                hits.add(f"{target}.* (whole-row reference '{col.name}')")
    try:
        q = qualify(root.copy(), schema=schema_mapping(ctx.schema), dialect=DIALECT,
                    validate_qualify_columns=True)
    except Exception as exc:  # noqa: BLE001 - cannot resolve -> cannot prove it's safe
        return [RuleOutcome("sensitive_columns", "block", f"could not resolve columns: {str(exc)[:120]}")]
    for sel in q.find_all(exp.Select):
        aliases = {t.alias_or_name: t.name for t in sel.find_all(exp.Table) if t.name}
        for proj in sel.expressions:
            for col in proj.find_all(exp.Column):
                ref = f"{aliases.get(col.table, col.table)}.{col.name}"
                if ref in sensitive:
                    hits.add(ref)
    if hits:
        return [RuleOutcome("sensitive_columns", cfg.action,
                            f"personal data in the result: {', '.join(sorted(hits))}")]
    return _ok("sensitive_columns")


def subquery_depth(root: exp.Expression, ctx: RuleContext) -> list[RuleOutcome]:
    cfg = ctx.config.subquery_depth
    if not cfg.enabled:
        return _ok("subquery_depth")
    deepest = 0
    for sel in root.find_all(exp.Select):
        depth, node = 0, sel.parent
        while node is not None:
            depth += isinstance(node, exp.Select)
            node = node.parent
        deepest = max(deepest, depth)
    if deepest > cfg.max_depth:
        return [RuleOutcome("subquery_depth", "block",
                            f"subqueries nested {deepest} levels deep (max {cfg.max_depth})")]
    return _ok("subquery_depth")


def _is_cartesian(sel: exp.Select, join: exp.Join) -> bool:
    if join.args.get("using"):
        return False
    if isinstance(join.this, exp.Lateral):
        return False
    on = join.args.get("on")
    if on is not None:
        # "ON true" / "ON 1 = 1" reference no columns: a cross join in disguise.
        return not any(True for _ in on.find_all(exp.Column))
    if (join.args.get("kind") or "").upper() == "CROSS":
        return True
    # Old-style comma join: fine if WHERE equates this table with an earlier one.
    right = join.this.alias_or_name
    where = sel.args.get("where")
    if where is None:
        return True
    for eq in where.find_all(exp.EQ):
        a, b = eq.left, eq.right
        if isinstance(a, exp.Column) and isinstance(b, exp.Column):
            tables = {a.table, b.table}
            if right in tables and len(tables) == 2:
                return False
    return True


def joins(root: exp.Expression, ctx: RuleContext) -> list[RuleOutcome]:
    cfg = ctx.config.joins
    if not cfg.enabled:
        return _ok("joins")
    out = []
    n = sum(1 for _ in root.find_all(exp.Join))
    if n > cfg.max_joins:
        out.append(RuleOutcome("joins", "block", f"{n} joins (max {cfg.max_joins})"))
    if cfg.block_cartesian:
        for sel in root.find_all(exp.Select):
            for j in sel.args.get("joins") or []:
                if _is_cartesian(sel, j):
                    out.append(RuleOutcome("joins", "block",
                                           f"join without a join condition (cross join): {j.this.sql()}"))
    return out or _ok("joins")


def _non_negative_int(value: exp.Expression | None) -> int | None:
    """The literal as a non-negative int, or None for anything else (1e3, 10.5, -5, '5',
    ALL, a subquery...). Anything that isn't a plain small integer gets clamped."""
    if not isinstance(value, exp.Literal) or value.is_string:
        return None
    try:
        n = int(value.this)
    except ValueError:
        return None
    return n if n >= 0 else None


def row_limit(root: exp.Expression, ctx: RuleContext) -> list[RuleOutcome]:
    """REWRITE rule: mutates `root` (the engine passes a copy). Adds a LIMIT when missing;
    clamps a larger LIMIT, LIMIT ALL, a non-literal LIMIT, or FETCH FIRST n.

    Step 8 revision: a rewritten LIMIT is cap + 1 (a sentinel), so the executor can tell
    "exactly cap rows matched" from "more than cap matched" without a second COUNT(*)
    query. A LIMIT the author wrote (<= max) is left alone: that is the question's own limit."""
    cfg = ctx.config.row_limit
    if not cfg.enabled:
        return _ok("row_limit")
    current = root.args.get("limit")
    if current is None:
        root.set("limit", exp.Limit(expression=exp.Literal.number(cfg.default_limit + 1)))
        return [RuleOutcome("row_limit", "rewrite",
                            f"added LIMIT {cfg.default_limit} (+1 to detect truncation)")]
    value = current.args.get("count") if isinstance(current, exp.Fetch) else current.expression
    n = _non_negative_int(value)
    if n is not None and n <= cfg.max_limit:
        return _ok("row_limit")
    root.set("limit", exp.Limit(expression=exp.Literal.number(cfg.max_limit + 1)))
    shown = value.sql() if value is not None else "?"
    return [RuleOutcome("row_limit", "rewrite",
                        f"clamped limit {shown} to {cfg.max_limit} (+1 to detect truncation)")]


def rewritten_row_cap(root: exp.Expression) -> int | None:
    """The cap enforced by a row_limit REWRITE (sentinel - 1), read back from the rewritten tree."""
    limit = root.args.get("limit")
    value = limit.expression if isinstance(limit, exp.Limit) else None
    n = _non_negative_int(value)
    return None if n is None or n < 1 else n - 1


STATIC_RULES = [structure, table_allowlist, function_denylist, sensitive_columns, subquery_depth, joins]
