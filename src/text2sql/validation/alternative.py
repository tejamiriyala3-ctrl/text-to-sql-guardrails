"""The second, independent SQL candidate.

Independence is the whole value of this step, and it is easy to lose:
  - the second call NEVER sees the first SQL (only the question and the same schema context);
  - it is told to use a structurally different approach;
  - it is steered to a different MODEL than the one that wrote the first query, because the LLM
    layer runs at temperature 0 and one model asked twice tends to repeat itself;
  - it reuses the primary's triage result: no second triage call, so it cannot pause the request
    to ask the user a question.
"""
from __future__ import annotations

from text2sql.generation.generator import SQLGenerator
from text2sql.generation.models import GenerationResult
from text2sql.llm.base import AvoidingLLM
from text2sql.prompt.builder import PromptBuilder
from text2sql.validation.models import Alternative

APPROACH = """Independent second attempt. Another analyst has already written a query for this same question, and yours will be compared with theirs, so it must reach the answer by a structurally different route; do not just reorder clauses.
Prefer a different way of combining or aggregating the tables than the most direct one. For example: aggregate each table in its own subquery or CTE before joining; use EXISTS or IN instead of a join; use conditional aggregation (FILTER) or a window function. Avoid joining detail rows before aggregating them.
It must still answer exactly the question asked and follow every rule and convention above."""


class AlternativeGenerator:
    def __init__(self, generator: SQLGenerator, config: Alternative | None = None):
        self.config = config or Alternative()
        builder = generator.builder
        if not self.config.include_examples:
            builder = PromptBuilder(builder.schema, builder.layer, builder.examples,
                                    builder.config.model_copy(update={"include_examples": False}))
        self.llm, self.builder = generator.llm, builder
        self.engine, self.schema, self.schema_filter = generator.engine, generator.schema, generator.schema_filter

    def generate(self, question: str, primary: GenerationResult) -> GenerationResult:
        avoid = {primary.model} if (self.config.avoid_same_model and primary.model) else set()
        gen = SQLGenerator(AvoidingLLM(self.llm, avoid), self.builder, self.engine, self.schema,
                           schema_filter=self.schema_filter, gate=None)
        return gen.alternative(question, primary.triage, APPROACH)
