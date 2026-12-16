"""The response contract of the whole pipeline (what Step 13's API will return)."""
from __future__ import annotations

from typing import Any, Literal

import pandas as pd
from pydantic import BaseModel, ConfigDict, Field

from text2sql.ambiguity.models import InterpretationOption
from text2sql.confidence.models import ConfidenceReport
from text2sql.sanity.models import SanityReport
from text2sql.validation.models import AgreementReport
from text2sql.verification.models import VerificationResult

Outcome = Literal[
    "ok",
    "needs_clarification",   # the question has several valid readings; `clarification` lists them
    "unanswerable",          # the database cannot answer this kind of question
    "cannot_answer",         # the model declined (reason in `message`)
    "generation_failed",     # no valid SQL after the repair attempt
    "blocked",               # the guardrail refused the SQL (reasons in `blocked_reasons`)
    "timeout",               # the sandbox's statement/lock timeout stopped it
    "execution_error",       # the database failed the query (see `error`)
    "llm_unavailable",       # every free model failed, or the quota is exhausted
    "internal_error",        # a bug; the audit log has the exception type
]


class Column(BaseModel):
    model_config = ConfigDict(frozen=True)
    name: str
    type: str


class ErrorInfo(BaseModel):
    model_config = ConfigDict(frozen=True)
    kind: str                    # timeout | sql_error | resource_limit | permission_denied | ...
    message: str
    sqlstate: str | None = None
    security_signal: bool = False  # guardrail allowed it but the database refused on privilege grounds


class Timings(BaseModel):
    model_config = ConfigDict(frozen=True)
    generation_ms: float = 0.0
    guardrail_ms: float = 0.0
    execution_ms: float = 0.0
    sanity_ms: float = 0.0
    verification_ms: float = 0.0
    validation_ms: float = 0.0
    total_ms: float = 0.0


class Attempt(BaseModel):
    """One SQL string that went through guardrail (and maybe execution)."""
    model_config = ConfigDict(frozen=True)
    sql: str
    source: Literal["generated", "repaired"]
    result: str                  # ok | blocked | <error kind>


class QueryResponse(BaseModel):
    model_config = ConfigDict(frozen=True, arbitrary_types_allowed=True)

    request_id: str
    question: str
    outcome: Outcome
    message: str = ""

    # what ran
    source: Literal["model", "user"] = "model"   # "user": a person edited the SQL (Step 14); no generation, never 'high'
    sql_generated: str | None = None   # what the model wrote (after the Step 5 checks)
    sql_executed: str | None = None    # the guardrail's rewritten SQL: the only text that ran
    explanation: str | None = None
    assumptions: list[str] = []
    model: str | None = None
    llm_calls: int = 0
    repaired_after_error: bool = False
    attempts: list[Attempt] = []

    # the result
    columns: list[Column] = []
    rows: list[list[Any]] = []         # JSON-safe, capped
    row_count: int = 0
    truncated: bool = False            # True: more than `row_cap` rows matched
    row_cap: int | None = None
    frame: pd.DataFrame | None = Field(default=None, exclude=True)   # exact values, for Steps 10-11

    # the plan (estimate; EXPLAIN without ANALYZE)
    plan: dict[str, float] | None = None
    plan_text: str | None = None
    plan_tree: list | None = Field(default=None, exclude=True)

    # explanations for the user
    warnings: list[str] = []
    blocked_reasons: list[str] = []
    clarification: list[InterpretationOption] = []
    verification: VerificationResult | None = None   # Step 9: does the SQL answer the question?
    sanity: SanityReport | None = None               # Step 10: does the result make sense?
    agreement: AgreementReport | None = None         # Step 11: does an independent second query agree?
    confidence: ConfidenceReport | None = None       # Step 12: how far to trust this result (ok outcomes only)
    error: ErrorInfo | None = None

    timings: Timings = Timings()
    result_sha256: str | None = None   # hash of columns + rows; for "same answer twice" checks
