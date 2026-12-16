"""Run the golden set through the PRODUCTION pipeline and record one JSON line per case.

Resumable (a case already in the results file is skipped), quota-aware (stops after a few
consecutive `llm_unavailable` outcomes; those cases are 'not_run', never 'wrong') and honest about
what answered (the model for every LLM call is recorded). One run-scoped LLM cache directory per run
replaces the global cache, so a rerun after a code change does not replay answers from a different
configuration (Step 17 carry-over).
"""
from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from sqlalchemy.engine import Engine

from text2sql.evaluation.golden import GoldenCase
from text2sql.evaluation.metrics import Reference, Verdict, classify, reference_input, sql_exact_match
from text2sql.execution import QueryFailed, QueryPipeline, QueryResponse, execute_query
from text2sql.guardrails import Guardrail
from text2sql.schema.models import SchemaInfo


def round_robin(cases: list[GoldenCase]) -> list[GoldenCase]:
    """One case from each category in turn, so a run cut short by the quota is still representative."""
    buckets: dict[str, list[GoldenCase]] = {}
    for c in cases:
        buckets.setdefault(c.category, []).append(c)
    out: list[GoldenCase] = []
    while any(buckets.values()):
        for cat in sorted(buckets):
            if buckets[cat]:
                out.append(buckets[cat].pop(0))
    return out


@dataclass
class EvalRunner:
    pipeline: QueryPipeline
    reader: Engine
    schema: SchemaInfo
    guardrail: Guardrail
    stop_after_unavailable: int = 3
    on_record: Callable[[dict], None] | None = None
    _refs: dict = field(default_factory=dict)

    # ------------------------------------------------------------------ references
    def references(self, case: GoldenCase) -> list[Reference]:
        if case.id in self._refs:
            return self._refs[case.id]
        refs = []
        for sql in ([case.sql] if case.sql else []) + list(case.acceptable):
            sql = sql.strip().rstrip(";")
            d = self.guardrail.check(sql, source="eval-reference")
            if not d.allowed:
                raise RuntimeError(f"reference SQL of {case.id} is blocked by the guardrail: {d.blocked_reasons}")
            try:
                ex = execute_query(self.reader, d.sql_out, row_cap=1000)
            except QueryFailed as exc:
                raise RuntimeError(f"reference SQL of {case.id} failed: {exc.message}") from exc
            refs.append(reference_input(sql, ex.frame, ex.truncated, ordered=case.ordered))
        self._refs[case.id] = refs
        return refs

    # ------------------------------------------------------------------ one case
    def run_case(self, case: GoldenCase) -> dict:
        t0 = time.perf_counter()
        resp = self.pipeline.run(case.question)
        refs = self.references(case)
        verdict = classify(case, resp, refs)
        exact = bool(case.sql and resp.sql_generated and sql_exact_match(resp.sql_generated, case.sql, self.schema))
        return record_of(case, resp, verdict, exact, time.perf_counter() - t0)

    # ------------------------------------------------------------------ re-scoring (no LLM)
    def rescore(self, cases: list[GoldenCase], out_path: Path) -> list[tuple[str, str, str]]:
        """Recompute verdicts of answered cases from the SQL already recorded, after a METRIC fix. The
        data is deterministic, so re-running the recorded SQL gives the recorded result. Returns the
        changes as (case id, old kind, new kind); every changed record is marked `rescored_from`."""
        by_id = {c.id: c for c in cases}
        records = [json.loads(x) for x in out_path.read_text().splitlines() if x.strip()]
        changes = []
        for rec in records:
            case = by_id.get(rec["id"])
            if case is None or rec["outcome"] != "ok" or not rec.get("sql_generated"):
                continue
            resp = self.pipeline_free_response(rec["sql_generated"])
            v = classify(case, resp, self.references(case))
            if (v.status, v.exec_match, v.strict_match) != (rec["status"], rec["exec_match"], rec["strict_match"]):
                changes.append((rec["id"], rec["kind"], v.kind))
                rec.setdefault("rescored_from", rec["kind"])
                rec.update(status=v.status, kind=v.kind, detail=v.detail, exec_match=v.exec_match,
                           strict_match=v.strict_match, matched_reading=v.matched_reading)
        tmp = out_path.with_suffix(".tmp")
        tmp.write_text("".join(json.dumps(x) + "\n" for x in records))
        os.replace(tmp, out_path)
        return changes

    def pipeline_free_response(self, sql: str) -> QueryResponse:
        """Run recorded SQL exactly as the pipeline would (guardrail, sandbox), with no LLM."""
        d = self.guardrail.check(sql, source="eval-rescore")
        if not d.allowed:
            return QueryResponse(request_id="rescore", question="", outcome="blocked", sql_generated=sql)
        ex = execute_query(self.reader, d.sql_out, row_cap=d.row_cap or 1000)
        return QueryResponse(request_id="rescore", question="", outcome="ok", sql_generated=sql, frame=ex.frame,
                             row_count=ex.row_count, truncated=ex.truncated)

    # ------------------------------------------------------------------ the run
    def run(self, cases: list[GoldenCase], out_path: Path, resume: bool = True, max_cases: int | None = None) -> list[dict]:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        done: dict[str, dict] = {}
        if resume and out_path.exists():
            for line in out_path.read_text().splitlines():
                if line.strip():
                    r = json.loads(line)
                    done[r["id"]] = r
        # a not_run case is retried on resume
        todo = [c for c in round_robin(cases) if c.id not in done or done[c.id]["status"] == "not_run"]
        if max_cases is not None:
            todo = todo[:max_cases]
        consecutive = 0
        for case in todo:
            rec = self.run_case(case)
            done[case.id] = rec
            tmp = out_path.with_suffix(".tmp")                       # atomic: a killed run never leaves half a file
            tmp.write_text("".join(json.dumps(r) + "\n" for r in done.values()))
            os.replace(tmp, out_path)
            if self.on_record:
                self.on_record(rec)
            consecutive = consecutive + 1 if rec["status"] == "not_run" else 0
            if consecutive >= self.stop_after_unavailable:
                break
        return list(done.values())


def record_of(case: GoldenCase, resp: QueryResponse, v: Verdict, exact: bool, seconds: float) -> dict:
    models = []
    if resp.model:
        models.append(resp.model)
    if resp.verification:
        models += resp.verification.models
    if resp.agreement and resp.agreement.alt_model:
        models.append(resp.agreement.alt_model)
    conf = resp.confidence
    return {
        "id": case.id, "category": case.category, "expect": case.expect, "tags": case.tags,
        "status": v.status, "kind": v.kind, "detail": v.detail,
        "outcome": resp.outcome, "row_count": resp.row_count,
        "exec_match": v.exec_match, "strict_match": v.strict_match, "sql_exact_match": exact,
        "matched_reading": v.matched_reading,
        "sql_generated": resp.sql_generated, "llm_calls": resp.llm_calls,
        "models": sorted(set(models)), "seconds": round(seconds, 1),
        "confidence_band": conf.band if conf else None, "confidence_score": conf.score if conf else None,
        "verification": resp.verification.status if resp.verification else None,
        "sanity": resp.sanity.status if resp.sanity else None,
        "agreement": resp.agreement.status if resp.agreement else None,
        # an outage mid-run turns signals into 'unverified'; such answers are excluded from the
        # hallucination-detection rates, because their missing signal is the outage, not the system
        "degraded": bool(resp.verification and resp.verification.status == "unverified"),
        "blocked_reasons": resp.blocked_reasons[:2],
    }
