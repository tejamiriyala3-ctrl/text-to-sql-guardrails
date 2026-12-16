"""SQLGenerator: question -> validated (not executed) SQL.

    triage (Step 4) -> table selection (Step 3) -> prompt (Step 2) -> LLM (structured)
    -> checks: parse/shape/tables/columns (sqlglot) -> EXPLAIN (database)
    -> on failure: ONE repair call with the exact error -> GenerationResult

Execution happens later (Step 8), after guardrails (Step 6) and sandbox (Step 7).
"""
from __future__ import annotations

from sqlalchemy.engine import Engine

from text2sql.ambiguity.gate import AmbiguityGate
from text2sql.ambiguity.sql_check import check_example_sql
from text2sql.generation.models import Check, GeneratedSQL, GenerationResult
from text2sql.generation.sql_analysis import analyze_sql
from text2sql.llm.base import LLM
from text2sql.prompt.builder import PromptBuilder
from text2sql.retrieval.filter import SchemaFilter
from text2sql.schema.models import SchemaInfo

OUTPUT_INSTRUCTIONS = """Return your answer as JSON with these fields:
- sql: exactly one PostgreSQL SELECT statement (WITH ... SELECT allowed), no trailing semicolon. Empty string if you cannot answer.
- explanation: one or two plain-English sentences saying what the query computes.
- tables_used: the tables the query reads.
- columns_used: the columns the query reads, as "table.column".
- self_confidence: a number from 0 to 1, how sure you are that the query answers the question.
- assumptions: every interpretation choice you made that the question did not state (for example "excluded cancelled orders"). Empty list if none.
- cannot_answer: empty string if the query answers the question; otherwise one sentence explaining why the database cannot answer it (and leave sql empty)."""

REPAIR_INSTRUCTIONS = """Your previous query failed a check. Fix it and return the full JSON again.
Previous SQL:
{sql}
Problem:
{problem}"""


class SQLGenerator:
    def __init__(
        self,
        llm: LLM,
        builder: PromptBuilder,
        engine: Engine,
        schema: SchemaInfo,
        schema_filter: SchemaFilter | None = None,
        gate: AmbiguityGate | None = None,
        max_repairs: int = 1,
    ):
        self.llm = llm
        self.builder = builder
        self.engine = engine
        self.schema = schema
        self.schema_filter = schema_filter
        self.gate = gate
        self.max_repairs = max_repairs

    # ------------------------------------------------------------------ public
    def generate(self, question: str, already_clarified: bool = False) -> GenerationResult:
        triage = None
        if self.gate is not None:
            triage = self.gate.triage(question, already_clarified=already_clarified)
            if triage.status == "ambiguous":
                return GenerationResult(question=question, status="needs_clarification",
                                        reason=triage.reason, triage=triage)
            if triage.status == "unanswerable":
                return GenerationResult(question=question, status="unanswerable",
                                        reason=triage.reason, triage=triage)

        return self._run(question, triage)

    def repair(self, question: str, previous: GenerationResult, problem: str) -> GenerationResult:
        """Step 8: ONE repair call for an error that only the database could find (a runtime
        error such as division by zero). No new triage call, and no further repair rounds: the
        caller decides whether to retry at all. The repaired SQL is NOT trusted; the caller must
        send it through the guardrail again."""
        if not previous.sql:
            raise ValueError("nothing to repair: the previous result has no SQL")
        return self._run(question, previous.triage, repair_of=(previous.sql, problem))

    def alternative(self, question: str, triage, approach: str) -> GenerationResult:
        """Step 11: an independent second candidate. It reuses the primary's triage result (no new
        triage call, so it cannot pause the request for a clarification) and is told HOW to differ
        (`approach`), but never sees the first SQL."""
        return self._run(question, triage, approach=approach)

    # ------------------------------------------------------------------ internals
    def _run(self, question: str, triage, repair_of: tuple[str, str] | None = None,
             approach: str | None = None) -> GenerationResult:
        selection = self.schema_filter.select(question) if self.schema_filter else None
        prompt = self.builder.build(question, tables=selection.tables if selection else None)
        system = f"{prompt.system}\n\n{OUTPUT_INSTRUCTIONS}"
        base_user = f"{prompt.context}\n\n{prompt.question_block}"
        if triage and triage.assumption:
            base_user += f"\n\nNote: {triage.assumption}"
        if approach:
            base_user += f"\n\n{approach}"

        calls = 0
        user = base_user
        repaired = False
        max_repairs = self.max_repairs
        if repair_of is not None:  # the first call IS the repair; allow no further rounds
            user = base_user + "\n\n" + REPAIR_INSTRUCTIONS.format(sql=repair_of[0].strip(), problem=repair_of[1])
            max_repairs = 0
        while True:
            purpose = "repair_sql" if (calls > 0 or repair_of is not None) else ("alternative_sql" if approach else "generate_sql")
            result = self.llm.complete(purpose=purpose, system=system, user=user, schema=GeneratedSQL)
            calls += 1
            gen = result.value
            common = dict(question=question, explanation=gen.explanation,
                          assumptions=gen.assumptions, claimed_tables=sorted(gen.tables_used),
                          self_confidence=gen.self_confidence, llm_calls=calls,
                          model=result.model, triage=triage)

            if gen.cannot_answer.strip():
                return GenerationResult(status="cannot_answer", reason=gen.cannot_answer, **common)

            checks, analysis = self._check(gen.sql)
            failed = [c for c in checks if not c.passed]
            if not failed:
                used = sorted(analysis.tables)
                claimed = {t.lower().split(".")[-1] for t in gen.tables_used}  # "public.orders" -> orders
                mismatch = sorted(set(used) ^ claimed)
                return GenerationResult(
                    status="ok", sql=analysis.sql, checks=checks, tables_in_sql=used,
                    columns_in_sql=sorted(analysis.columns), self_report_mismatch=mismatch,
                    repaired=repaired or repair_of is not None, **common,
                )
            if calls > max_repairs:
                return GenerationResult(status="invalid", sql=gen.sql.strip(), checks=checks,
                                        reason="; ".join(c.detail for c in failed),
                                        repaired=False, **common)
            # Repair: same context, plus the failing SQL and the exact error.
            repaired = True
            user = base_user + "\n\n" + REPAIR_INSTRUCTIONS.format(
                sql=gen.sql.strip(), problem="; ".join(c.detail for c in failed))

    def _check(self, sql: str):
        """Static checks first (free, precise messages), then the database compile check."""
        analysis = analyze_sql(sql, self.schema)
        if not analysis.ok:
            return [Check(name="syntax_and_schema", passed=False, detail="; ".join(analysis.errors))], analysis
        checks = [Check(name="syntax_and_schema", passed=True)]
        problem = check_example_sql(self.engine, analysis.sql)
        checks.append(Check(name="compiles", passed=problem is None, detail=problem or ""))
        return checks, analysis


def build_generator(engine: Engine, schema: SchemaInfo, llm: LLM, prompt_config=None) -> SQLGenerator:
    """Standard wiring: generation prompt WITH few-shot examples; triage gate in front.
    `prompt_config` (Step 17) lets an ablation switch prompt sections, e.g. include_casing_rule."""
    from text2sql.ambiguity import build_gate
    from text2sql.prompt import load_examples, load_semantic_layer
    from text2sql.retrieval import SchemaFilter, default_embedder

    layer = load_semantic_layer("config/semantic_layer.yaml")
    builder = PromptBuilder(schema, layer, load_examples("config/few_shot_examples.yaml"), prompt_config)
    flt = SchemaFilter(schema, layer, default_embedder(), builder=builder)
    gate = build_gate(engine, schema, llm)
    return SQLGenerator(llm, builder, engine, schema, schema_filter=flt, gate=gate)
