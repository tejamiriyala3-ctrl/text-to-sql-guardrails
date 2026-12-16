"""Request models for the HTTP API (responses are the pipeline's own QueryResponse, as JSON)."""
from __future__ import annotations

import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

SESSION_ID = re.compile(r"^[A-Za-z0-9_-]{8,64}$")


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class QueryRequest(_Strict):
    question: str = Field(min_length=1, max_length=1000)
    # Clarification round trip: answer an earlier `needs_clarification` by pointing at it and choosing
    # one of ITS options. The interpretation text is looked up server-side, never taken from the client.
    clarify_query_id: str | None = Field(default=None, max_length=64)
    choice: int | None = Field(default=None, ge=0, le=20)

    @field_validator("question")
    @classmethod
    def _not_blank(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("question is blank")
        return v


class SqlRequest(_Strict):
    sql: str = Field(min_length=1, max_length=20_000)
    question: str | None = Field(default=None, max_length=1000)   # the question this SQL was meant to answer


class FeedbackRequest(_Strict):
    query_id: str = Field(min_length=1, max_length=64)
    verdict: Literal["correct", "incorrect"]
    comment: str | None = Field(default=None, max_length=1000)
    corrected_sql: str | None = Field(default=None, max_length=20_000)   # stored as text, never executed by the API
