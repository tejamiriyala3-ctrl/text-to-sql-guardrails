"""QueryPipeline: question in, QueryResponse out. Never raises for anything that can go wrong
at run time (it returns a typed outcome); every call writes exactly one audit line.

    triage + generate (Step 4/5)
      -> guardrail (Step 6)            -> blocked? stop.
      -> execute sql_out in sandbox (Step 7 + this step)
      -> database error that is the SQL's own fault? ONE repair, then the SAME path again
         (the repaired SQL is a new, untrusted string: it goes through the guardrail again)

Construction raises SandboxMisconfigured if any engine it was given is not the restricted
reader: a misconfigured deployment should not start, rather than answer questions unsafely.
"""
from __future__ import annotations

import hashlib
import json
import logging
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from sqlalchemy.engine import Engine

from text2sql.execution.executor import QueryFailed, execute_query
from text2sql.execution.models import Attempt, Column, ErrorInfo, QueryResponse, Timings
from text2sql.execution.plan import render_plan
from text2sql.generation import SQLGenerator
from text2sql.guardrails import AuditLog, Guardrail
from text2sql.llm.base import LLMError
from text2sql.sandbox import SandboxSettings, verify_sandbox
from text2sql.verification import VerificationResult

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class PipelineConfig:
    audit_log: str = "logs/query_audit.jsonl"
    max_execution_repairs: int = 1  # runtime SQL errors only; blocked/timeouts are never retried


class QueryPipeline:
    def __init__(self, generator: SQLGenerator, guardrail: Guardrail, reader: Engine,
                 config: PipelineConfig | None = None, audit: AuditLog | None = None,
                 sandbox: SandboxSettings | None = None, verifier=None):
        seen: set[int] = set()
        for eng in (reader, guardrail.engine, generator.engine):
            if eng is not None and id(eng) not in seen:
                seen.add(id(eng))
                verify_sandbox(eng)
        self.generator, self.guardrail, self.reader = generator, guardrail, reader
        self.config = config or PipelineConfig()
        self.audit = audit or AuditLog(self.config.audit_log)
        self.sandbox = sandbox
        self.verifier = verifier  # Step 9; optional so the pipeline works (and is tested) without it

    # ------------------------------------------------------------------ public
    def run(self, question: str, *, already_clarified: bool = False) -> QueryResponse:
        rid = uuid.uuid4().hex[:12]
        t0 = time.perf_counter()
        d = _Draft(rid, question)
        try:
            self._run(d, already_clarified)
        except LLMError as exc:
            d.finish("llm_unavailable", f"The language model could not be reached: {str(exc)[:250]}")
        except Exception as exc:  # noqa: BLE001 - the contract is "never raises"
            log.exception("pipeline internal error (request %s)", rid)
            d.finish("internal_error", f"Internal error ({type(exc).__name__}). See the audit log.")
            d.internal_error_type = type(exc).__name__
        d.timings["total_ms"] = (time.perf_counter() - t0) * 1000
        response = d.response()
        try:
            self.audit.write(d.audit_record(response))
        except Exception as exc:  # noqa: BLE001 - an unwritable audit must be visible, not fatal
            log.error("audit write failed: %s", exc)
            response = response.model_copy(update={"warnings": [*response.warnings, "audit log write failed"]})
        return response

    def clarify(self, question: str, interpretation) -> QueryResponse:
        """Continue after `needs_clarification`: the user picked one of the offered readings."""
        return self.run(self.generator.gate.resolve(question, interpretation), already_clarified=True)

    # ------------------------------------------------------------------ internals
    def _run(self, d: "_Draft", already_clarified: bool) -> None:
        gen = d.timed("generation_ms", lambda: self.generator.generate(d.question, already_clarified=already_clarified))
        d.note_generation(gen)
        if gen.status == "needs_clarification":
            d.clarification = list(gen.triage.interpretations) if gen.triage else []
            return d.finish("needs_clarification", gen.reason or "The question has more than one valid reading.")
        if gen.status == "unanswerable":
            return d.finish("unanswerable", gen.reason or "The database cannot answer this question.")
        if gen.status == "cannot_answer":
            return d.finish("cannot_answer", gen.reason or "The model could not answer this question.")
        if gen.status == "invalid":
            d.sql_generated = gen.sql
            return d.finish("generation_failed", f"No valid SQL after repair: {gen.reason}")

        d.sql_generated = gen.sql
        source = "generated"
        repairs_left = self.config.max_execution_repairs
        while True:
            decision = d.timed("guardrail_ms", lambda: self.guardrail.check(
                gen.sql, source="llm" if source == "generated" else "llm_repair",
                question=d.question, model=gen.model, request_id=d.request_id))
            if not decision.allowed:
                d.attempts.append(Attempt(sql=gen.sql, source=source, result="blocked"))
                d.blocked_reasons = decision.blocked_reasons
                return d.finish("blocked", "The guardrail blocked this query: " + "; ".join(decision.blocked_reasons))
            d.warnings += decision.warnings  # rewrites (e.g. an added LIMIT) are in the audit log, not noise for the user
            d.plan, d.plan_tree = decision.plan, decision.plan_tree
            d.sql_executed = decision.sql_out
            cap = decision.row_cap or self.guardrail.config.row_limit.max_limit
            d.row_cap = cap

            try:
                ex = d.timed("execution_ms", lambda: execute_query(
                    self.reader, decision.sql_out, row_cap=cap, settings=self.sandbox))
            except QueryFailed as fail:
                d.attempts.append(Attempt(sql=decision.sql_out, source=source, result=fail.kind))
                d.error = ErrorInfo(kind=fail.kind, message=fail.message, sqlstate=fail.sqlstate,
                                    security_signal=fail.security_signal)
                if fail.security_signal:
                    log.warning("guardrail/database disagreement (request %s): %s", d.request_id, fail.message)
                if fail.repairable and repairs_left > 0:
                    repairs_left -= 1
                    try:
                        fixed = d.timed("generation_ms", lambda: self.generator.repair(d.question, gen, fail.message))
                    except LLMError:
                        fixed = None
                    d.llm_calls += fixed.llm_calls if fixed else 0
                    if fixed is not None and fixed.status == "ok":
                        gen, source = fixed, "repaired"
                        d.repaired_after_error = True
                        d.model = gen.model
                        d.sql_generated = gen.sql
                        d.error = None
                        continue
                if fail.kind == "timeout":
                    return d.finish("timeout", "The query took too long and was stopped: " + fail.message)
                return d.finish("execution_error", f"The database could not run the query ({fail.kind}): {fail.message}")

            d.attempts.append(Attempt(sql=decision.sql_out, source=source, result="ok"))
            d.error = None
            d.result = ex
            if ex.truncated:
                d.warnings.append(f"Only the first {cap} rows are shown; more rows matched.")
            d.explanation, d.assumptions = gen.explanation, gen.assumptions
            if self.verifier is not None:
                self._verify(d, gen)
            return d.finish("ok", f"{ex.row_count} row(s)" + (" (truncated)" if ex.truncated else ""))


    def _verify(self, d: "_Draft", gen) -> None:
        """Step 9 signal. Runs only for queries that executed, verifies the MODEL's SQL (not the
        guardrail's rewrite), and can never change the outcome or raise: a failed check is
        reported as 'unverified', which must not read as a pass."""
        try:
            res = d.timed("verification_ms", lambda: self.verifier.verify(
                d.question, gen.sql, assumptions=gen.assumptions))
        except Exception as exc:  # noqa: BLE001
            log.exception("verification crashed (request %s)", d.request_id)
            res = VerificationResult(status="unverified", reason=f"verification failed ({type(exc).__name__})")
        d.verification = res
        d.llm_calls += res.llm_calls
        if res.status == "unverified":
            d.warnings.append("This answer could not be checked against your question: " + res.reason)
        elif res.low_confidence:
            d.warnings.append("The SQL may not answer your question as asked: " + (res.summary or res.reason))


class _Draft:
    """Mutable accumulator for one request; becomes the frozen QueryResponse at the end."""

    def __init__(self, request_id: str, question: str):
        self.request_id, self.question = request_id, question
        self.outcome: str = "internal_error"
        self.message = ""
        self.sql_generated = self.sql_executed = None
        self.explanation = None
        self.assumptions: list[str] = []
        self.model: str | None = None
        self.llm_calls = 0
        self.repaired_after_error = False
        self.attempts: list[Attempt] = []
        self.result = None
        self.row_cap: int | None = None
        self.plan = self.plan_tree = None
        self.warnings: list[str] = []
        self.blocked_reasons: list[str] = []
        self.clarification: list = []
        self.error: ErrorInfo | None = None
        self.verification: VerificationResult | None = None
        self.timings = {"generation_ms": 0.0, "guardrail_ms": 0.0, "execution_ms": 0.0,
                        "verification_ms": 0.0, "total_ms": 0.0}
        self.internal_error_type: str | None = None

    def timed(self, key: str, fn):
        t = time.perf_counter()
        try:
            return fn()
        finally:
            self.timings[key] += (time.perf_counter() - t) * 1000

    def note_generation(self, gen) -> None:
        self.model, self.llm_calls = gen.model, gen.llm_calls

    def finish(self, outcome: str, message: str) -> None:
        self.outcome, self.message = outcome, message

    def response(self) -> QueryResponse:
        ex = self.result
        digest = None
        if ex is not None:
            payload = json.dumps([[c.name for c in ex.columns], ex.rows], separators=(",", ":"),
                                 allow_nan=False, default=str)
            digest = hashlib.sha256(payload.encode()).hexdigest()
        return QueryResponse(
            request_id=self.request_id, question=self.question, outcome=self.outcome, message=self.message,
            sql_generated=self.sql_generated, sql_executed=self.sql_executed,
            explanation=self.explanation, assumptions=self.assumptions, model=self.model,
            llm_calls=self.llm_calls, repaired_after_error=self.repaired_after_error, attempts=self.attempts,
            columns=[Column(name=c.name, type=c.type) for c in ex.columns] if ex else [],
            rows=ex.rows if ex else [], row_count=ex.row_count if ex else 0,
            truncated=ex.truncated if ex else False, row_cap=self.row_cap, frame=ex.frame if ex else None,
            plan=self.plan, plan_text=render_plan(self.plan_tree), plan_tree=self.plan_tree,
            warnings=self.warnings, blocked_reasons=self.blocked_reasons,
            clarification=self.clarification, error=self.error, verification=self.verification,
            timings=Timings(**{k: round(v, 1) for k, v in self.timings.items()}),
            result_sha256=digest,
        )

    def audit_record(self, r: QueryResponse) -> dict[str, Any]:
        """One line per request. Row DATA is deliberately not logged, only its size and hash."""
        return {
            "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "request_id": r.request_id, "question": r.question, "outcome": r.outcome,
            "message": r.message, "model": r.model, "llm_calls": r.llm_calls,
            "sql_generated": r.sql_generated, "sql_executed": r.sql_executed,
            "attempts": [a.model_dump() for a in r.attempts],
            "repaired_after_error": r.repaired_after_error,
            "row_count": r.row_count, "truncated": r.truncated, "row_cap": r.row_cap,
            "result_sha256": r.result_sha256, "plan": r.plan,
            "blocked_reasons": r.blocked_reasons,
            "error": r.error.model_dump() if r.error else None,
            "security_signal": bool(r.error and r.error.security_signal),
            "internal_error_type": self.internal_error_type,
            "verification": ({"status": v.status, "similarity": v.similarity, "judge_used": v.judge_used,
                              "conflicts": v.conflicts, "models": v.models, "reason": v.reason}
                             if (v := r.verification) else None),
            "timings": r.timings.model_dump(),
        }


def build_pipeline(reader: Engine, schema, llm, config: PipelineConfig | None = None,
                   verify: bool = True) -> QueryPipeline:
    """Standard wiring. Everything that touches generated SQL uses the READER engine."""
    from text2sql.generation import build_generator
    from text2sql.verification import build_verifier

    generator = build_generator(reader, schema, llm)
    verifier = build_verifier(schema, llm) if verify else None
    return QueryPipeline(generator, Guardrail(schema, reader), reader, config=config, verifier=verifier)
