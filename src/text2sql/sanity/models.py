"""Data models for result sanity checking (Step 10)."""
from __future__ import annotations

from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, computed_field

Kind = Literal["impossible", "suspicious"]
Outcome = Literal["pass", "flag", "skip"]


class Finding(BaseModel):
    model_config = ConfigDict(frozen=True)

    check: str
    kind: Kind                 # impossible: cannot be right; suspicious: usually wrong, occasionally legitimate
    message: str               # plain English, specific
    evidence: dict[str, Any] = {}


class CheckResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    check: str
    outcome: Outcome           # skip = could not be evaluated; a skip is NOT a pass
    reason: str = ""           # why it was skipped
    findings: list[Finding] = []


class SanityReport(BaseModel):
    model_config = ConfigDict(frozen=True)

    results: list[CheckResult] = []
    error: str | None = None   # the whole checker failed (never raised to the caller)

    @property
    def findings(self) -> list[Finding]:
        out = [f for r in self.results for f in r.findings]
        return sorted(out, key=lambda f: f.kind != "impossible")   # impossible first

    @computed_field  # type: ignore[prop-decorator]
    @property
    def checks_run(self) -> int:
        return sum(r.outcome != "skip" for r in self.results)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def passed(self) -> int:
        return sum(r.outcome == "pass" for r in self.results)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def flagged(self) -> int:
        return sum(r.outcome == "flag" for r in self.results)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def skipped(self) -> int:
        return sum(r.outcome == "skip" for r in self.results)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def pass_rate(self) -> float | None:
        """passed / checks that actually ran. None when nothing ran: a missing signal, not a perfect one."""
        return None if self.checks_run == 0 else round(self.passed / self.checks_run, 4)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def status(self) -> Literal["clean", "flagged", "not_checked"]:
        if self.error or self.checks_run == 0:
            return "not_checked"
        return "flagged" if self.flagged else "clean"


# ------------------------------------------------------------------ config
class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class CountVsTable(_Strict):
    tolerance: float = Field(1.10, ge=1.0)


class NullHeavy(_Strict):
    min_rows: int = Field(20, ge=1)
    min_fraction: float = Field(0.50, ge=0, le=1)
    min_excess: float = Field(0.30, ge=0, le=1)


class SanityConfig(_Strict):
    version: int = 1
    count_vs_table: CountVsTable = CountVsTable()
    null_heavy: NullHeavy = NullHeavy()
    percentage_tolerance: float = Field(0.5, ge=0)
    disabled_checks: list[str] = []


def load_sanity_config(path: str | Path = "config/sanity.yaml") -> SanityConfig:
    with open(path, encoding="utf-8") as fh:
        return SanityConfig.model_validate(yaml.safe_load(fh) or {})
