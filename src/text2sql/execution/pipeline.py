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
from text2sql.confidence.models import ConfidenceReport
from text2sql.sandbox import SandboxSettings, verify_sandbox
from text2sql.sanity import SanityReport
from text2sql.validation.models import AgreementReport
from text2sql.verification import VerificationResult

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class PipelineConfig:
    audit_log: str = "logs/query_audit.jsonl"
    max_execution_repairs: int = 1  # runtime SQL errors only; blocked/timeouts are never retried


class QueryPipeline:
    def __init__(self, generator: SQLGenerator, guardrail: Guardrail, reader: Engine,
                 config: PipelineConfig | None = None, audit: AuditLog | None = None,
                 sandbox: SandboxSettings | None = None, verifier=None, sanity=None, validator=None, confidence=None):
        seen: set[int] = set()
        for eng in (reader, guardrail.engine, generator.engine, getattr(validator, "reader", None)):
            if eng is not None and id(eng) not in seen:
                seen.add(id(eng))
                verify_sandbox(eng)
        self.generator, self.guardrail, self.reader = generator, guardrail, reader
        self.config = config or PipelineConfig()
        self.audit = audit or AuditLog(self.config.audit_log)
        self.sandbox = sandbox
        self.verifier = verifier  # Step 9; optional so the pipeline works (and is tested) without it
        self.sanity = sanity      # Step 10; same
        self.validator = validator  # Step 11; same
        self.confidence = confidence  # Step 12; same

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
        return self._finalize(d, t0)

    def _finalize(self, d: "_Draft", t0: float) -> QueryResponse:
        d.timings["total_ms"] = (time.perf_counter() - t0) * 1000
        response = d.response()
        try:
            self.audit.write(d.audit_record(response))
        except Exception as exc:  # noqa: BLE001 - an unwritable audit must be visible, not fatal
            log.error("audit write failed: %s", exc)
            response = response.model_copy(update={"warnings": [*response.warnings, "audit log write failed"]})
        return response

    def run_user_sql(self, sql: str, question: str | None = None) -> QueryResponse:
        """Step 14: a person edited the SQL. It takes the SAME guardrail and sandbox as model SQL
        (audit source 'user'), but there is no generation, no repair, and no LLM-based signal, so the
        confidence can never be 'high' (nothing checked it against a question)."""
        rid = uuid.uuid4().hex[:12]
        t0 = time.perf_counter()
        d = _Draft(rid, question or "")
        d.source = "user"
        try:
            self._run_user(d, sql)
        except Exception as exc:  # noqa: BLE001 - never raises
            log.exception("pipeline internal error on user SQL (request %s)", rid)
            d.finish("internal_error", f"Internal error ({type(exc).__name__}). See the audit log.")
            d.internal_error_type = type(exc).__name__
        return self._finalize(d, t0)

    def _run_user(self, d: "_Draft", sql: str) -> None:
        d.sql_generated = sql.strip()
        decision = d.timed("guardrail_ms", lambda: self.guardrail.check(
            sql, source="user", question=d.question or None, request_id=d.request_id))
        if not decision.allowed:
            d.attempts.append(Attempt(sql=sql, source="generated", result="blocked"))
            d.blocked_reasons = decision.blocked_reasons
            return d.finish("blocked", "The guardrail blocked this query: " + "; ".join(decision.blocked_reasons))
        d.warnings += decision.warnings
        d.plan, d.plan_tree, d.sql_executed = decision.plan, decision.plan_tree, decision.sql_out
        cap = decision.row_cap or self.guardrail.config.row_limit.max_limit
        d.row_cap = cap
        try:
            ex = d.timed("execution_ms", lambda: execute_query(self.reader, decision.sql_out, row_cap=cap, settings=self.sandbox))
        except QueryFailed as fail:
            d.attempts.append(Attempt(sql=decision.sql_out, source="generated", result=fail.kind))
            d.error = ErrorInfo(kind=fail.kind, message=fail.message, sqlstate=fail.sqlstate, security_signal=fail.security_signal)
            if fail.kind == "timeout":
                return d.finish("timeout", "The query took too long and was stopped: " + fail.message)
            return d.finish("execution_error", f"The database could not run the query ({fail.kind}): {fail.message}")
        d.attempts.append(Attempt(sql=decision.sql_out, source="generated", result="ok"))
        d.result = ex
        if ex.truncated:
            d.warnings.append(f"Only the first {cap} rows are shown; more rows matched.")
        if self.sanity is not None:
            self._sanity(d, decision.sql_out, ex)
        if self.confidence is not None:
            from text2sql.confidence import ConfidenceInputs
            from text2sql.generation.sql_analysis import analyze_sql
            try:
                tables = sorted(analyze_sql(sql, self.generator.schema).tables)
                rep = self.confidence.score(ConfidenceInputs(question=d.question, sql=sql, tables_used=tables, sanity=d.sanity))
            except Exception as exc:  # noqa: BLE001
                rep = ConfidenceReport(band="unknown", score=None, reason=f"confidence could not be computed ({type(exc).__name__})")
            d.confidence = rep
            if rep.band == "low":
                d.warnings.insert(0, "Low confidence: " + rep.reason)
        d.finish("ok", f"{ex.row_count} row(s)" + (" (truncated)" if ex.truncated else ""))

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
            d.explanation = " ".join((gen.explanation or "").split())[:600]            # model text: one line, capped
            d.assumptions = [" ".join(a.split())[:240] for a in gen.assumptions[:8]]
            if self.sanity is not None:
                self._sanity(d, decision.sql_out, ex)
            if self.verifier is not None:
                self._verify(d, gen)
            if self.validator is not None:
                self._validate(d, gen, decision.sql_out, ex)
            if self.confidence is not None:
                self._confidence(d, gen)
            return d.finish("ok", f"{ex.row_count} row(s)" + (" (truncated)" if ex.truncated else ""))


    def _sanity(self, d: "_Draft", sql: str, ex) -> None:
        """Step 10 signal: checks the RESULT of the SQL that actually ran. No LLM, no database access.
        Can never change the outcome or raise; a crash is reported as 'not checked'."""
        try:
            report = d.timed("sanity_ms", lambda: self.sanity.check(
                sql, ex.frame, row_count=ex.row_count, truncated=ex.truncated))
        except Exception as exc:  # noqa: BLE001
            log.exception("sanity checks crashed (request %s)", d.request_id)
            report = SanityReport(error=f"{type(exc).__name__}")
        d.sanity = report
        if report.error:
            d.warnings.append("The result could not be checked for plausibility.")
        for f in report.findings:
            d.warnings.append(("Result looks impossible: " if f.kind == "impossible" else "Check this result: ") + f.message)

    def _confidence(self, d: "_Draft", gen) -> None:
        """Step 12: combine the signals into a band. Pure rules, no LLM; only for answers that exist
        (this runs on the ok path). Can never raise, and a failure is band 'unknown', never 'high'."""
        from text2sql.confidence import ConfidenceInputs
        try:
            rep = self.confidence.score(ConfidenceInputs(
                question=d.question, sql=gen.sql, tables_used=list(gen.tables_in_sql),
                verification=d.verification, sanity=d.sanity, agreement=d.agreement,
                repaired=gen.repaired, repaired_after_error=d.repaired_after_error,
                self_confidence=gen.self_confidence))
        except Exception as exc:  # noqa: BLE001
            log.exception("confidence crashed (request %s)", d.request_id)
            rep = ConfidenceReport(band="unknown", score=None, reason=f"confidence could not be computed ({type(exc).__name__})")
        d.confidence = rep
        if rep.band == "low":
            d.warnings.insert(0, "Low confidence: " + rep.reason)

    def _validate(self, d: "_Draft", gen, sql_out: str, ex) -> None:
        """Step 11 signal: an independent second query, only when the trigger rule says it is worth
        the extra LLM calls. Never changes the outcome or the primary fields, never raises: any
        failure is reported as 'not_compared', which is not agreement."""
        try:
            reason = self.validator.should_run(gen.sql, d.verification, d.sanity)
            if reason is None:
                d.agreement = AgreementReport(status="skipped", reason="simple query: a second query was not worth its cost")
                return
            report = d.timed("validation_ms", lambda: self.validator.validate(
                d.question, primary=gen, primary_sql_out=sql_out, primary_result=ex,
                request_id=d.request_id, trigger=reason))
        except Exception as exc:  # noqa: BLE001
            log.exception("multi-query validation crashed (request %s)", d.request_id)
            report = AgreementReport(status="not_compared", reason=f"validation failed ({type(exc).__name__})")
        d.agreement = report
        d.llm_calls += report.llm_calls
        if report.status == "diverge":
            d.warnings.append("A second, independently written query returned a different result: "
                              + report.description + ". Its result is in the response (agreement.alt_rows).")
        elif report.status == "partial":
            d.warnings.append("A second query agrees except where values tie: " + report.description)
        elif report.status == "not_compared" and report.trigger:
            d.warnings.append("A second query could not be compared: " + report.reason)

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
        self.source = "model"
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
        self.sanity: SanityReport | None = None
        self.agreement: AgreementReport | None = None
        self.confidence: ConfidenceReport | None = None
        self.timings = {"generation_ms": 0.0, "guardrail_ms": 0.0, "execution_ms": 0.0,
                        "sanity_ms": 0.0, "verification_ms": 0.0, "validation_ms": 0.0, "total_ms": 0.0}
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
            source=self.source,
            sql_generated=self.sql_generated, sql_executed=self.sql_executed,
            explanation=self.explanation, assumptions=self.assumptions, model=self.model,
            llm_calls=self.llm_calls, repaired_after_error=self.repaired_after_error, attempts=self.attempts,
            columns=[Column(name=c.name, type=c.type) for c in ex.columns] if ex else [],
            rows=ex.rows if ex else [], row_count=ex.row_count if ex else 0,
            truncated=ex.truncated if ex else False, row_cap=self.row_cap, frame=ex.frame if ex else None,
            plan=self.plan, plan_text=render_plan(self.plan_tree), plan_tree=self.plan_tree,
            warnings=self.warnings, blocked_reasons=self.blocked_reasons,
            clarification=self.clarification, error=self.error, verification=self.verification,
            sanity=self.sanity, agreement=self.agreement, confidence=self.confidence,
            timings=Timings(**{k: round(v, 1) for k, v in self.timings.items()}),
            result_sha256=digest,
        )

    def audit_record(self, r: QueryResponse) -> dict[str, Any]:
        """One line per request. Row DATA is deliberately not logged, only its size and hash."""
        return {
            "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "request_id": r.request_id, "source": r.source, "question": r.question, "outcome": r.outcome,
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
            "sanity": ({"status": sa.status, "checks_run": sa.checks_run, "passed": sa.passed, "flagged": sa.flagged,
                        "skipped": sa.skipped, "pass_rate": sa.pass_rate,
                        "findings": [{"check": f.check, "kind": f.kind, "message": f.message} for f in sa.findings],
                        "error": sa.error}
                       if (sa := r.sanity) else None),
            "agreement": ({"status": ag.status, "trigger": ag.trigger, "reason": ag.reason, "level": ag.level,
                           "description": ag.description, "tie_risk": ag.tie_risk, "same_model": ag.same_model,
                           "same_structure": ag.same_structure, "alt_model": ag.alt_model,
                           "alt_sql": ag.alt_sql, "alt_row_count": ag.alt_row_count, "llm_calls": ag.llm_calls}
                          if (ag := r.agreement) else None),
            "confidence": ({"band": cf.band, "score": cf.score, "reason": cf.reason, "caps": cf.caps,
                            "needs_agreement": cf.needs_agreement,
                            "signals": {sv.signal: sv.vote for sv in cf.signals}}
                           if (cf := r.confidence) else None),
            "timings": r.timings.model_dump(),
        }


def build_pipeline(reader: Engine, schema, llm, config: PipelineConfig | None = None,
                   verify: bool = True, sanity: bool = True, validate: bool = True,
                   confidence: bool = True, prompt_config=None) -> QueryPipeline:
    """Standard wiring. Everything that touches generated SQL uses the READER engine."""
    from text2sql.generation import build_generator
    from text2sql.sanity import build_sanity_checker
    from text2sql.verification import build_verifier

    generator = build_generator(reader, schema, llm, prompt_config)
    verifier = build_verifier(schema, llm) if verify else None
    checker = build_sanity_checker(schema) if sanity else None
    guardrail = Guardrail(schema, reader)
    validator = None
    if validate:
        from text2sql.validation import AlternativeGenerator, MultiQueryValidator, load_validation_config
        vcfg = load_validation_config()
        validator = MultiQueryValidator(AlternativeGenerator(generator, vcfg.alternative), guardrail, reader,
                                        sanity=checker, config=vcfg)
    scorer = None
    if confidence:
        from text2sql.confidence import build_confidence_scorer
        scorer = build_confidence_scorer(generator)
    return QueryPipeline(generator, guardrail, reader, config=config, verifier=verifier, sanity=checker,
                         validator=validator, confidence=scorer)
