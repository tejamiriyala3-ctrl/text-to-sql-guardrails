"""Data models for multi-query validation (Step 11)."""
from __future__ import annotations

from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field

Status = Literal["agree", "partial", "diverge", "not_compared", "skipped"]


class AgreementReport(BaseModel):
    """What the second, independent query said about the first one's answer.

    agree         same data (after normalising aliases, order, rounding, extra helper columns)
    partial       same numbers, different labels at a top-N tie: not a contradiction
    diverge       different data: at least one query is wrong, or the question is ambiguous
    not_compared  the second query could not be run or compared (reason says why). NOT agreement.
    skipped       the trigger rule decided it was not worth the cost. NOT agreement.
    """

    model_config = ConfigDict(frozen=True)

    status: Status
    trigger: str = ""                   # why it ran ("complex query: join") when it ran
    reason: str = ""                    # why it was skipped / not compared
    level: str = ""                     # comparator level: exact | equivalent | partial | different
    description: str = ""               # plain-English difference, when diverged / partial
    notes: list[str] = []               # e.g. "extra column in the second result", "both results are empty"
    tie_risk: bool = False
    same_model: bool = False            # the chain fell back to the model that wrote the first query
    same_structure: bool = False        # same tables / joins / aggregates: less independent than it looks
    alt_sql: str | None = None
    alt_sql_executed: str | None = None
    alt_explanation: str | None = None
    alt_model: str | None = None
    alt_columns: list[str] = []
    alt_row_count: int | None = None
    alt_rows: list[list[Any]] = []      # filled only when status is diverge or partial
    alt_sanity_flagged: int | None = None   # how many sanity findings the second result has (None: not run)
    llm_calls: int = 0

    @property
    def supports_answer(self) -> bool:
        return self.status == "agree"


# ------------------------------------------------------------------ config
class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


COMPLEXITY_KINDS = ["join", "subquery", "cte", "set_operation", "window", "multiple_aggregates", "having"]


class Trigger(_Strict):
    complexity: list[str] = Field(default_factory=lambda: list(COMPLEXITY_KINDS))
    on_flagged_signals: bool = True


class Alternative(_Strict):
    avoid_same_model: bool = True
    include_examples: bool = True


class Compare(_Strict):
    rel_tolerance: float = Field(1e-6, ge=0)
    abs_tolerance: float = Field(1e-9, ge=0)


class ValidationConfig(_Strict):
    version: int = 1
    enabled: bool = True
    trigger: Trigger = Trigger()
    alternative: Alternative = Alternative()
    compare: Compare = Compare()


def load_validation_config(path: str | Path = "config/validation.yaml") -> ValidationConfig:
    with open(path, encoding="utf-8") as fh:
        cfg = ValidationConfig.model_validate(yaml.safe_load(fh) or {})
    unknown = set(cfg.trigger.complexity) - set(COMPLEXITY_KINDS)
    if unknown:
        raise ValueError(f"unknown complexity kinds: {sorted(unknown)}")
    return cfg
