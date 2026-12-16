"""MultiQueryValidator: run an independent second query and compare it with the first.

    should_run(first SQL, verification, sanity)  -> a reason to run it, or None (skipped)
    validate(...)                                -> AgreementReport

Everything about the second query is untrusted, exactly like the first: it goes through the
guardrail and the sandboxed executor under its own audit label. Every failure becomes
`not_compared` with a reason, never an exception and never a pass.
"""
from __future__ import annotations

import logging
import time

from sqlalchemy.engine import Engine

from text2sql.execution.executor import ExecutionResult, QueryFailed, execute_query
from text2sql.generation.models import GenerationResult
from text2sql.guardrails import Guardrail
from text2sql.llm.base import LLMError
from text2sql.sandbox import SandboxSettings
from text2sql.validation.alternative import AlternativeGenerator
from text2sql.validation.compare import ResultInput, compare_results
from text2sql.validation.models import AgreementReport, ValidationConfig, load_validation_config
from text2sql.validation.structure import complexity, shape, signature

log = logging.getLogger(__name__)


class MultiQueryValidator:
    def __init__(self, alternative: AlternativeGenerator, guardrail: Guardrail, reader: Engine,
                 sandbox: SandboxSettings | None = None, sanity=None, config: ValidationConfig | None = None):
        self.config = config or load_validation_config()
        self.alternative, self.guardrail, self.reader = alternative, guardrail, reader
        self.sandbox, self.sanity = sandbox, sanity

    # ------------------------------------------------------------------ when
    def should_run(self, first_sql: str, verification=None, sanity=None) -> str | None:
        """The trigger rule. Returns why to run, or None to skip.

        Skip single-table lookups; run for complex queries; run when another signal is already
        suspicious. `unverified` is deliberately NOT a trigger: it usually means the LLM quota is
        gone, and a second generation would fail the same way."""
        if not self.config.enabled:
            return None
        kinds = [k for k in complexity(first_sql) if k in self.config.trigger.complexity]
        if kinds:
            return "complex query: " + ", ".join(kinds)
        if self.config.trigger.on_flagged_signals:
            if verification is not None and verification.status in ("partial", "diverged"):
                return f"verification is {verification.status}"
            if sanity is not None and sanity.flagged:
                return "result sanity checks flagged something"
        return None

    # ------------------------------------------------------------------ run
    def validate(self, question: str, *, primary: GenerationResult, primary_sql_out: str,
                 primary_result: ExecutionResult, request_id: str, trigger: str) -> AgreementReport:
        calls = 0

        def not_compared(reason: str, **extra) -> AgreementReport:
            return AgreementReport(status="not_compared", trigger=trigger, reason=reason, llm_calls=calls, **extra)

        try:
            alt = self.alternative.generate(question, primary)
        except LLMError as exc:
            return not_compared(f"the second query could not be generated ({str(exc)[:150]})")
        calls = alt.llm_calls
        extra = dict(alt_sql=alt.sql, alt_explanation=" ".join((alt.explanation or "").split())[:600], alt_model=alt.model,
                     same_model=bool(alt.model and alt.model == primary.model))
        if alt.status != "ok":
            return not_compared(f"the second query was not produced ({alt.status}: {alt.reason or 'no reason given'})", **extra)

        decision = self.guardrail.check(alt.sql, source="llm_alt", question=question, model=alt.model,
                                        request_id=request_id)
        if not decision.allowed:
            return not_compared("the guardrail blocked the second query: " + "; ".join(decision.blocked_reasons), **extra)
        extra["alt_sql_executed"] = decision.sql_out
        if decision.sql_out == primary_sql_out:
            return not_compared("not independent: the second query is identical to the first", **extra)

        cap = decision.row_cap or self.guardrail.config.row_limit.max_limit
        try:
            ex = execute_query(self.reader, decision.sql_out, row_cap=cap, settings=self.sandbox)
        except QueryFailed as fail:
            return not_compared(f"the second query failed to run ({fail.kind}): {fail.message}", **extra)

        alt_flagged = None
        if self.sanity is not None:
            try:
                alt_flagged = len(self.sanity.check(decision.sql_out, ex.frame, row_count=ex.row_count,
                                                    truncated=ex.truncated).findings)
            except Exception:  # noqa: BLE001 - informational only
                alt_flagged = None

        first_sql = primary.sql or ""
        ordered_a, limited_a = shape(first_sql)
        ordered_b, limited_b = shape(alt.sql or "")
        cmp = compare_results(ResultInput(primary_result.frame, ordered_a, limited_a, primary_result.truncated),
                              ResultInput(ex.frame, ordered_b, limited_b, ex.truncated), self.config.compare)
        extra |= dict(level=cmp.level, notes=cmp.notes, tie_risk=cmp.tie_risk, alt_columns=[c.name for c in ex.columns],
                      alt_row_count=ex.row_count, alt_sanity_flagged=alt_flagged,
                      same_structure=signature(first_sql) == signature(alt.sql or ""))
        if cmp.level == "not_compared":
            return not_compared(cmp.description, **extra)
        if cmp.level in ("exact", "equivalent"):
            return AgreementReport(status="agree", trigger=trigger, llm_calls=calls, **extra)
        status = "partial" if cmp.level == "partial" else "diverge"
        return AgreementReport(status=status, trigger=trigger, description=cmp.description,
                               alt_rows=ex.rows, llm_calls=calls, **extra)


def skipped_report(reason: str) -> AgreementReport:
    return AgreementReport(status="skipped", reason=reason)
