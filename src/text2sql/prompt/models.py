"""Data models for the prompt constructor (Step 2).

Hand-edited YAML (semantic layer, few-shot examples) is validated by these models with
extra="forbid", so a misspelled key fails loudly instead of being silently ignored.
"""
from __future__ import annotations

from datetime import date
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

# Bump by hand whenever rendering logic changes, so logs and eval runs can tell prompts apart.
PROMPT_TEMPLATE_VERSION = "step2-v1"


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


# ------------------------------------------------------------------ semantic layer
class Interpretation(_Strict):
    """One possible meaning of an ambiguous business term (consumed by Step 4)."""

    label: str
    description: str
    sql_hint: str | None = None
    # Step 4: words that, when present in the question, already select this interpretation
    # ("net revenue" -> net). The label itself always counts.
    aliases: list[str] = Field(default_factory=list)
    # Step 4: a complete example query shown in the clarification request (EXPLAIN-checked).
    example_sql: str | None = None


class GlossaryTerm(_Strict):
    term: str
    synonyms: list[str] = Field(default_factory=list)
    # Exactly one of these two must be set:
    definition: str | None = None  # unambiguous -> rendered into the prompt
    interpretations: list[Interpretation] = Field(default_factory=list)  # ambiguous -> Step 4 only
    sql_hint: str | None = None
    references: list[str] = Field(default_factory=list)  # "table.column", validated against the schema

    @model_validator(mode="after")
    def _one_kind(self) -> "GlossaryTerm":
        if bool(self.definition) == bool(self.interpretations):
            raise ValueError(
                f"glossary term {self.term!r}: set exactly one of 'definition' or 'interpretations'"
            )
        return self

    @property
    def is_ambiguous(self) -> bool:
        return bool(self.interpretations)


class JoinHint(_Strict):
    """A relationship the database does not declare (no FK constraint)."""

    left: str  # "table.column"
    right: str  # "table.column"
    note: str | None = None


class SemanticLayer(_Strict):
    version: int
    conventions: list[str] = Field(default_factory=list)
    column_descriptions: dict[str, str] = Field(default_factory=dict)  # "table.column" -> text
    join_hints: list[JoinHint] = Field(default_factory=list)
    glossary: list[GlossaryTerm] = Field(default_factory=list)


class FewShotExample(_Strict):
    id: str
    question: str
    sql: str
    tables: list[str]
    provenance: Literal["hand_written", "feedback"] = "hand_written"
    notes: str | None = None


class FewShotFile(_Strict):
    version: int
    examples: list[FewShotExample]


# ------------------------------------------------------------------ config and output
class PromptConfig(_Strict):
    dialect: str = "PostgreSQL 16"
    # Decision (a): "today" is anchored to the data snapshot end, not the wall clock.
    as_of_date: date = date(2025, 12, 31)

    include_samples: bool = True
    include_ranges: bool = True  # min..max for date/time columns
    include_null_hints: bool = True
    null_hint_threshold: float = 0.5  # say "mostly NULL" at or above this fraction
    include_descriptions: bool = True
    include_join_hints: bool = True
    include_glossary: bool = True
    include_examples: bool = True
    max_examples: int = 4
    # Decision (b): off by default so the planted casing trap stays measurable (Step 17 ablation).
    include_casing_rule: bool = False

    token_budget: int = 8_000  # estimated tokens for the whole prompt
    max_question_chars: int = 1_000


class PromptMeta(_Strict):
    template_version: str
    # sha256 of system + stable sections (schema, relationships, examples). Same for every
    # question over the same tables and config: the part a provider cache could reuse.
    prefix_hash: str
    content_hash: str  # sha256 of system + full context incl. question-dependent glossary
    schema_fingerprint: str
    as_of_date: date
    tables: list[str]
    example_ids: list[str]
    glossary_terms: list[str]
    dropped_sections: list[str]  # what the budget trimmer removed, in order
    estimated_tokens: int  # rough: characters / 4


class Prompt(_Strict):
    system: str
    context: str  # stable material: schema, relationships, glossary, examples
    question_block: str  # always last; untrusted user input, delimited
    meta: PromptMeta

    def as_text(self) -> str:
        """Everything in order, for display and debugging."""
        return f"{self.system}\n\n{self.context}\n\n{self.question_block}"
