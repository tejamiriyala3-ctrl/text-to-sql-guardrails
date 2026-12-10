"""Data models for SQL-to-question verification (Step 9)."""
from __future__ import annotations

from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field

Status = Literal["aligned", "partial", "diverged", "unverified"]
Aspect = Literal["metric", "entity", "filter", "time_range", "grouping", "ordering", "limit", "other"]


# ------------------------------------------------------------------ what the LLM must return
class BackTranslation(BaseModel):
    """The blind reading of the SQL. Strict (every field required) like the other contracts."""

    model_config = ConfigDict(extra="forbid")

    question: str            # the business question this SQL answers, absolute dates only
    metric: str              # what is computed
    filters: list[str]       # every condition the SQL applies, in words
    grouping: list[str]
    ordering: str            # "" if none
    limit: str               # "" if none


class Mismatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    aspect: Aspect
    asked: str               # what the user's question says
    sql_does: str            # what the SQL does instead
    severity: Literal["minor", "major"]


class JudgeVerdict(BaseModel):
    model_config = ConfigDict(extra="forbid")

    verdict: Literal["aligned", "partial", "diverged"]
    mismatches: list[Mismatch]
    reason: str


# ------------------------------------------------------------------ what the verifier returns
class VerificationResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    status: Status
    score: float | None = None            # ordinal: 1.0 aligned, 0.5 partial, 0.0 diverged; None = unverified
    low_confidence: bool = False          # partial or diverged
    similarity: float | None = None       # cosine, question vs back-translation
    back_translation: BackTranslation | None = None
    conflicts: list[str] = []             # deterministic findings (question vs SQL)
    mismatches: list[Mismatch] = []       # the judge's findings
    judge_used: bool = False
    reason: str = ""
    llm_calls: int = 0
    models: list[str] = []                # which LLM answered each call

    @property
    def summary(self) -> str:
        parts = list(self.conflicts) + [f"{m.aspect}: asked {m.asked!r}, SQL {m.sql_does!r}"
                                        for m in self.mismatches if m.severity == "major"]
        return "; ".join(parts) or self.reason


# ------------------------------------------------------------------ config
class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Similarity(_Strict):
    aligned_min: float = Field(0.88, ge=0, le=1)
    diverged_max: float = Field(0.60, ge=0, le=1)


class Toggle(_Strict):
    enabled: bool = True


class VerifierConfig(_Strict):
    version: int = 1
    similarity: Similarity = Similarity()
    facts: Toggle = Toggle()
    judge: Toggle = Toggle()


def load_verifier_config(path: str | Path = "config/verification.yaml") -> VerifierConfig:
    with open(path, encoding="utf-8") as fh:
        cfg = VerifierConfig.model_validate(yaml.safe_load(fh) or {})
    if cfg.similarity.diverged_max >= cfg.similarity.aligned_min:
        raise ValueError("similarity.diverged_max must be below similarity.aligned_min")
    return cfg
