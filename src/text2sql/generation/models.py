"""Data models for SQL generation (Step 5)."""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from text2sql.ambiguity.models import TriageResult


class GeneratedSQL(BaseModel):
    """The output contract the LLM must fill. Strict (no extras, every field required) so
    providers that enforce JSON schemas accept it. Empty string / empty list = 'none'."""

    model_config = ConfigDict(extra="forbid")

    sql: str  # one PostgreSQL SELECT; empty when cannot_answer is set
    explanation: str  # 1-2 plain-English sentences
    tables_used: list[str]
    columns_used: list[str]  # "table.column"
    self_confidence: float = Field(ge=0, le=1)  # recorded as a WEAK signal only
    assumptions: list[str]  # interpretation choices, e.g. "excluded cancelled orders"
    cannot_answer: str  # "" if answerable, otherwise the reason


class Check(BaseModel):
    model_config = ConfigDict(frozen=True)

    name: Literal["syntax_and_schema", "compiles"]
    passed: bool
    detail: str = ""


Status = Literal["ok", "invalid", "cannot_answer", "needs_clarification", "unanswerable"]


class GenerationResult(BaseModel):
    model_config = ConfigDict(frozen=True, arbitrary_types_allowed=True)

    question: str
    status: Status
    sql: str | None = None
    explanation: str | None = None
    assumptions: list[str] = []
    checks: list[Check] = []
    tables_in_sql: list[str] = []  # from the parsed SQL, not from the model's claim
    columns_in_sql: list[str] = []
    claimed_tables: list[str] = []  # what the model said it used
    self_report_mismatch: list[str] = []  # tables claimed-but-unused or used-but-unclaimed
    self_confidence: float | None = None  # model's own guess; uncalibrated (critique C7)
    repaired: bool = False  # True if the first SQL failed a check and the repair fixed it
    llm_calls: int = 0
    model: str | None = None
    reason: str | None = None  # for cannot_answer / invalid / unanswerable
    triage: TriageResult | None = None
