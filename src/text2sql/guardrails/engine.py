"""Guardrail engine: SQL in -> ALLOW (with the exact SQL to run) or BLOCK (with every reason).

    parse (fail closed) -> static rules (all run, all reasons collected)
      -> if nothing blocked: row-limit rewrite -> regenerate SQL from the checked tree
      -> cost rule (EXPLAIN on the regenerated SQL) -> decision -> audit log (always)

What runs later is `decision.sql_out`, regenerated from the tree that was checked, so the
approved text and the executed text cannot differ. Comments are dropped on regeneration.
"""
from __future__ import annotations

import hashlib
import json
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import sqlglot
from sqlalchemy import text
from sqlalchemy.engine import Engine
from sqlglot import exp
from sqlglot.errors import ParseError

from text2sql.generation.sql_analysis import DIALECT
from text2sql.guardrails.config import GuardrailConfig, load_guardrail_config
from text2sql.guardrails.rules import STATIC_RULES, RuleContext, RuleOutcome, rewritten_row_cap, row_limit
from text2sql.schema import readonly_connection
from text2sql.schema.models import SchemaInfo

MAX_SQL_CHARS = 20_000  # bounds parser work on hostile input


@dataclass(frozen=True)
class GuardrailDecision:
    allowed: bool
    sql_in: str
    sql_out: str | None  # the ONLY SQL that may be executed; None when blocked
    outcomes: list[RuleOutcome] = field(default_factory=list)
    plan: dict[str, float] | None = None  # cost estimates, when the cost rule ran
    # Step 8 additions (defaults keep the old positional constructors working):
    plan_tree: list | None = None  # the full EXPLAIN (FORMAT JSON) document, for the response
    row_cap: int | None = None  # set when the guardrail rewrote the LIMIT to row_cap + 1

    def _by(self, action: str) -> list[str]:
        return [f"{o.rule}: {o.message}" for o in self.outcomes if o.action == action]

    @property
    def blocked_reasons(self) -> list[str]:
        return self._by("block")

    @property
    def warnings(self) -> list[str]:
        return self._by("warn")

    @property
    def rewrites(self) -> list[str]:
        return self._by("rewrite")


class AuditLog:
    """Append-only JSON lines, one per decision (allowed AND blocked)."""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self._lock = threading.Lock()

    def write(self, record: dict[str, Any]) -> None:
        line = json.dumps(record, default=str)
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")

    def read(self) -> list[dict[str, Any]]:
        if not self.path.exists():
            return []
        return [json.loads(l) for l in self.path.read_text().splitlines() if l.strip()]


class Guardrail:
    def __init__(self, schema: SchemaInfo, engine: Engine | None,
                 config: GuardrailConfig | None = None, audit: AuditLog | None = None):
        self.config = config or load_guardrail_config()
        if self.config.cost.enabled and engine is None:
            raise ValueError("the cost rule needs a database engine (or disable it in the config)")
        self.ctx = RuleContext(schema=schema, config=self.config)
        self.engine = engine
        self.audit = audit or AuditLog(self.config.audit_log)

    # ------------------------------------------------------------------ public
    def check(self, sql: str, *, source: str = "llm", question: str | None = None,
              model: str | None = None, request_id: str | None = None) -> GuardrailDecision:
        decision = self._decide(sql)
        self.audit.write({
            "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "request_id": request_id, "source": source, "question": question, "model": model,
            "sql_sha256": hashlib.sha256(sql.encode()).hexdigest(),
            "sql_in": sql, "sql_out": decision.sql_out, "allowed": decision.allowed,
            "outcomes": [o.__dict__ for o in decision.outcomes if o.action != "pass"],
            "plan": decision.plan,
        })
        return decision

    # ------------------------------------------------------------------ internals
    def _decide(self, sql: str) -> GuardrailDecision:
        def blocked(*outcomes: RuleOutcome) -> GuardrailDecision:
            return GuardrailDecision(False, sql, None, list(outcomes))

        raw = sql.strip()
        if not raw:
            return blocked(RuleOutcome("parse", "block", "empty SQL"))
        if len(raw) > MAX_SQL_CHARS:
            return blocked(RuleOutcome("parse", "block", f"SQL longer than {MAX_SQL_CHARS} characters"))
        if "\x00" in raw:
            return blocked(RuleOutcome("parse", "block", "NUL byte in SQL"))
        try:
            statements = [s for s in sqlglot.parse(raw, read=DIALECT) if s is not None]
        except (ParseError, Exception) as exc:  # noqa: BLE001 - fail closed on anything
            return blocked(RuleOutcome("parse", "block", f"unparseable: {str(exc).splitlines()[0][:150]}"))
        if len(statements) != 1:
            return blocked(RuleOutcome("parse", "block",
                                       f"exactly one statement allowed, got {len(statements)}"))

        root = statements[0]
        while isinstance(root, exp.Subquery) and isinstance(root.this, exp.Expression) and not root.alias:
            root = root.this  # "(SELECT ...)" -> "SELECT ..."

        # Static rules: run ALL of them so the audit log shows every reason; a crashing
        # rule blocks (fail closed).
        outcomes: list[RuleOutcome] = []
        for rule in STATIC_RULES:
            try:
                outcomes += rule(root, self.ctx)
            except Exception as exc:  # noqa: BLE001
                outcomes.append(RuleOutcome(rule.__name__, "block", f"rule crashed: {type(exc).__name__}: {exc}"))
        if any(o.action == "block" for o in outcomes):
            return GuardrailDecision(False, sql, None, outcomes)

        # Rewrite on a copy, regenerate the exact SQL that will run (comments dropped), then
        # estimate cost. Fail closed here too: any exception is a block, never a crash.
        plan = plan_tree = row_cap = None
        try:
            checked = root.copy()
            limit_outcomes = row_limit(checked, self.ctx)
            outcomes += limit_outcomes
            if any(o.action == "rewrite" for o in limit_outcomes):
                row_cap = rewritten_row_cap(checked)
            sql_out = checked.sql(dialect=DIALECT, comments=False)
            if self.config.cost.enabled:
                cost_outcomes, plan, plan_tree = self._cost(sql_out)
                outcomes += cost_outcomes
        except Exception as exc:  # noqa: BLE001
            outcomes.append(RuleOutcome("post_check", "block",
                                        f"crashed after static rules: {type(exc).__name__}: {exc}"))
            return GuardrailDecision(False, sql, None, outcomes, plan)
        allowed = not any(o.action == "block" for o in outcomes)
        return GuardrailDecision(allowed, sql, sql_out if allowed else None, outcomes, plan,
                                 plan_tree if allowed else None, row_cap if allowed else None)

    def _cost(self, sql_out: str) -> tuple[list[RuleOutcome], dict[str, float] | None, list | None]:
        cfg = self.config.cost
        try:
            with readonly_connection(self.engine) as conn:
                raw = conn.execute(text("EXPLAIN (FORMAT JSON) " + sql_out.replace(":", r"\:"))).scalar()
        except Exception as exc:  # noqa: BLE001 - cannot estimate -> cannot prove it's safe
            first = str(getattr(exc, "orig", exc)).strip().splitlines()[0][:150]
            return [RuleOutcome("cost", "block", f"EXPLAIN failed: {first}")], None, None
        doc = raw if isinstance(raw, list) else json.loads(raw)
        root = doc[0]["Plan"]
        max_rows = 0.0
        stack = [root]
        while stack:
            node = stack.pop()
            max_rows = max(max_rows, float(node.get("Plan Rows", 0)))
            stack.extend(node.get("Plans", []))
        plan = {"total_cost": float(root["Total Cost"]), "max_node_rows": max_rows}
        out = []
        if plan["total_cost"] > cfg.max_total_cost:
            out.append(RuleOutcome("cost", "block",
                                   f"estimated cost {plan['total_cost']:,.0f} > {cfg.max_total_cost:,.0f}"))
        if max_rows > cfg.max_node_rows:
            out.append(RuleOutcome("cost", "block",
                                   f"estimated {max_rows:,.0f} rows in one plan step > {cfg.max_node_rows:,.0f}"))
        return out or [RuleOutcome("cost", "pass")], plan, doc
