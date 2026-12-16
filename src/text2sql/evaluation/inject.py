"""Show the hallucination detectors working on a KNOWN-bad query, honestly labelled.

A model that writes a wrong query is not something to wait for during a demo or a test. So this builds
the production pipeline but replaces ONLY the first query's author: the question and the (deliberately
wrong) SQL are injected, and everything downstream (guardrail, sandbox, sanity checks, blind
back-translation, the independent second query from a different model, the confidence band) is the
real thing. The response says `injected`; nothing here pretends the model made the mistake.
"""
from __future__ import annotations

from sqlalchemy.engine import Engine

from text2sql.confidence import build_confidence_scorer
from text2sql.execution import QueryPipeline
from text2sql.generation import SQLGenerator, build_generator
from text2sql.guardrails import Guardrail
from text2sql.llm import FakeLLM
from text2sql.sanity import build_sanity_checker
from text2sql.schema.models import SchemaInfo
from text2sql.validation import AlternativeGenerator, MultiQueryValidator, load_validation_config
from text2sql.verification import build_verifier


def injected_pipeline(reader: Engine, schema: SchemaInfo, llm, wrong_sql: str, *, author_model: str = "injected/demo") -> QueryPipeline:
    """`llm` answers verification and the second query; the first query is `wrong_sql`, attributed to `author_model`."""
    real = build_generator(reader, schema, llm)                       # real prompts, real second-query author
    author = FakeLLM(lambda purpose, system, user: {
        "sql": wrong_sql, "explanation": "(injected for the demonstration)", "tables_used": [], "columns_used": [],
        "self_confidence": 0.9, "assumptions": [], "cannot_answer": ""}, model=author_model)
    first = SQLGenerator(author, real.builder, reader, schema, schema_filter=real.schema_filter)   # no triage gate: injected
    guard = Guardrail(schema, reader)
    sanity = build_sanity_checker(schema)
    vcfg = load_validation_config()
    validator = MultiQueryValidator(AlternativeGenerator(real, vcfg.alternative), guard, reader, sanity=sanity, config=vcfg)
    return QueryPipeline(first, guard, reader, verifier=build_verifier(schema, llm), sanity=sanity, validator=validator,
                         confidence=build_confidence_scorer(real))
