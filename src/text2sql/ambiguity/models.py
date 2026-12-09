"""Data models for the triage gate (Step 4)."""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict

Status = Literal["clear", "ambiguous", "unanswerable"]
Source = Literal["glossary", "date_range", "llm"]


# ------------------------------------------------------------------ what the LLM must return
# Strict (extra="forbid", every field required, no defaults) so the same schema works with
# providers that enforce JSON schemas strictly.
class LLMInterpretation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    label: str
    description: str
    example_sql: str


class LLMTriage(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Status
    reason: str
    interpretations: list[LLMInterpretation]


# ------------------------------------------------------------------ what the gate returns
class InterpretationOption(BaseModel):
    model_config = ConfigDict(frozen=True)

    label: str
    description: str
    example_sql: str | None


class TriageResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    question: str
    status: Status
    reason: str
    source: Source
    interpretations: list[InterpretationOption]  # only when status == "ambiguous"
    # Interpretations removed because their example SQL did not compile: (label, why).
    dropped: list[tuple[str, str]] = []
    # Set when the gate answered "clear" on an assumption (e.g. only one valid reading left,
    # or the question was already clarified once and the model still wanted to ask).
    assumption: str | None = None
    # Ambiguous glossary terms the question already disambiguated ("net revenue" -> net).
    resolved_terms: dict[str, str] = {}
    model: str | None = None  # which LLM answered (None when no LLM was needed)
    cached: bool = False

    @property
    def needs_user(self) -> bool:
        return self.status == "ambiguous"
