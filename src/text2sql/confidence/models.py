"""Data models for confidence scoring (Step 12)."""
from __future__ import annotations

from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field

Vote = Literal["strong_support", "weak_support", "neutral", "missing", "weak_contradicts", "contradicts"]
Band = Literal["high", "medium", "low", "unknown"]


class SignalVote(BaseModel):
    model_config = ConfigDict(frozen=True)

    signal: str      # verification | sanity | agreement | coverage | repairs | syntax
    vote: Vote
    detail: str = ""


class ConfidenceReport(BaseModel):
    """The answer to "how far should I trust this result?", with the evidence behind it.

    `score` is ORDINAL: it ranks answers (every high is above every medium is above every low) and
    must not be read as a probability. Nothing here has been calibrated against real outcomes yet."""

    model_config = ConfigDict(frozen=True)

    band: Band                      # unknown only if computing it crashed; never "high" by default
    score: float | None             # None when band is unknown
    reason: str                     # one line a person can act on
    signals: list[SignalVote] = []
    caps: list[str] = []            # why the band is not higher
    needs_agreement: bool = False   # the SQL was complex enough that a second query should have agreed
    self_confidence: float | None = None   # the model's own guess: recorded, never used (uncalibrated)


class CoverageInfo(BaseModel):
    model_config = ConfigDict(frozen=True)

    available: bool                       # False when no schema filter was configured
    used: list[str] = []                  # tables the SQL reads
    unexpected: list[str] = []            # used, but the question gives no reason to need them
    mentioned_unused: list[str] = []      # named in the question (lexically) but not read by the SQL

    @property
    def summary(self) -> str:
        if not self.available:
            return "no schema filter configured"
        bits = []
        if self.unexpected:
            bits.append(f"uses {', '.join(self.unexpected)} which the question does not point at")
        if self.mentioned_unused:
            bits.append(f"does not use {', '.join(self.mentioned_unused)}, which the question mentions")
        return "; ".join(bits) or "tables fit the question"


# ------------------------------------------------------------------ config
class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class ScoreConfig(_Strict):
    low: float = Field(0.10, ge=0, le=1)
    medium: float = Field(0.40, ge=0, le=1)
    high: float = Field(0.70, ge=0, le=1)
    support_step: float = Field(0.05, ge=0, le=0.1)
    max_supports: int = Field(4, ge=0, le=4)


class ConfidenceConfig(_Strict):
    version: int = 1
    verification_required_for_high: bool = True
    diverge: Literal["contradicts", "weak_then_escalate"] = "weak_then_escalate"
    complex_requires_agreement: bool = True
    coverage_votes: bool = False
    repair_penalty: bool = True
    score: ScoreConfig = ScoreConfig()


def load_confidence_config(path: str | Path = "config/confidence.yaml") -> ConfidenceConfig:
    with open(path, encoding="utf-8") as fh:
        cfg = ConfidenceConfig.model_validate(yaml.safe_load(fh) or {})
    s = cfg.score
    top = s.support_step * s.max_supports
    if not (s.low + top < s.medium and s.medium + top < s.high and s.high + top <= 1.0):
        raise ValueError("score bands overlap: raise the gaps or lower support_step * max_supports")
    return cfg
