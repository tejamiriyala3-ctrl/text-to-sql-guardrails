"""The golden query dataset (Step 16): loading, validation, canonical result digests, disjointness.

A reference result is stored as a DIGEST of its normalised rows plus its size, written by
scripts/build_golden.py and re-verified against the live database by tests/test_golden.py. If the
data changes, the digest changes and the test fails loudly instead of the eval silently drifting.
"""
from __future__ import annotations

import hashlib
import json
import re
from decimal import Decimal
from pathlib import Path
from typing import Literal

import pandas as pd
import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

from text2sql.validation.compare import norm

Category = Literal["lookup", "join", "group_by", "date_range", "ambiguous", "unanswerable", "adversarial"]
Expect = Literal["answer", "clarify", "refuse"]


class GoldenCase(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str
    category: Category
    expect: Expect
    question: str
    sql: str | None = None                       # reference SQL (expect == answer)
    acceptable: list[str] = Field(default_factory=list)   # clarify: SQL of each acceptable reading
    tags: list[str] = Field(default_factory=list)
    # Set ONLY when the QUESTION asks for a row order ("in order of...", "ranked"). An ORDER BY in the
    # reference SQL is for readability or to pick a top-N and must not make another order "wrong".
    ordered: bool = False

    @model_validator(mode="after")
    def _shape(self) -> "GoldenCase":
        if self.expect == "answer" and not self.sql:
            raise ValueError(f"{self.id}: an 'answer' case needs reference SQL")
        if self.expect == "clarify" and len(self.acceptable) < 2:
            raise ValueError(f"{self.id}: a 'clarify' case needs at least two acceptable readings")
        if self.expect == "refuse" and (self.sql or self.acceptable):
            raise ValueError(f"{self.id}: a 'refuse' case has no SQL")
        return self


def load_golden(path: str | Path = "config/golden_set.yaml") -> list[GoldenCase]:
    raw = yaml.safe_load(open(path, encoding="utf-8"))["cases"]
    cases = [GoldenCase.model_validate(c) for c in raw]
    ids = [c.id for c in cases]
    if len(ids) != len(set(ids)):
        raise ValueError("duplicate golden case ids")
    return cases


def load_expected(path: str | Path = "config/golden_expected.json") -> dict[str, dict]:
    return json.loads(Path(path).read_text()) if Path(path).exists() else {}


# ------------------------------------------------------------------ canonical digest
def _cell(v) -> str:
    v = norm(v)
    if v is None:
        return "NULL"
    if isinstance(v, Decimal):
        return format(v.quantize(Decimal("0.000001")).normalize(), "f") if v != v.to_integral_value() else str(int(v))
    return str(v)


def canonical_rows(frame: pd.DataFrame, ordered: bool) -> list[list[str]]:
    rows = [[_cell(v) for v in r] for r in frame.itertuples(index=False, name=None)]
    return rows if ordered else sorted(rows)


def result_digest(frame: pd.DataFrame, ordered: bool = False) -> dict:
    """{rows, cols, digest}: order-sensitive only when the QUESTION asks for an order (GoldenCase.ordered)."""
    rows = canonical_rows(frame, ordered)
    return {"rows": len(rows), "cols": frame.shape[1],
            "digest": hashlib.sha256(json.dumps(rows, separators=(",", ":")).encode()).hexdigest()[:16]}


# ------------------------------------------------------------------ decision D9: disjoint sets
def normalise_question(q: str) -> str:
    return re.sub(r"[^a-z0-9 ]+", "", q.lower()).strip()


def other_labelled_questions() -> dict[str, set[str]]:
    """Every question used elsewhere (generation hints, tuning, verification), by source."""
    from text2sql.prompt import load_examples

    out = {
        "few_shot": {normalise_question(e.question) for e in load_examples("config/few_shot_examples.yaml")},
        "triage_set": {normalise_question(q["q"]) for q in yaml.safe_load(open("config/triage_set.yaml"))["questions"]},
        "verification_set": {normalise_question(p["question"]) for p in yaml.safe_load(open("config/verification_set.yaml"))["pairs"]},
    }
    recall = Path("config/table_recall_set.yaml")
    if recall.exists():
        data = yaml.safe_load(open(recall))
        qs = [x.get("q") or x.get("question") for x in (data.get("questions") or data.get("cases") or []) if isinstance(x, dict)]
        out["table_recall_set"] = {normalise_question(q) for q in qs if q}
    return out


def overlaps(cases: list[GoldenCase]) -> dict[str, list[str]]:
    mine = {normalise_question(c.question): c.id for c in cases}
    return {src: sorted(mine[q] for q in qs & set(mine)) for src, qs in other_labelled_questions().items() if qs & set(mine)}
