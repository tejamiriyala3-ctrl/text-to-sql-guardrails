"""Guardrail policy model, loaded from config/guardrails.yaml and validated at startup."""
from __future__ import annotations

from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class FunctionDenylist(_Strict):
    enabled: bool = True
    names: list[str] = Field(default_factory=list)
    prefixes: list[str] = Field(default_factory=list)
    contains: list[str] = Field(default_factory=list)  # substring match, e.g. "_to_xml"


class SensitiveColumns(_Strict):
    enabled: bool = True
    action: Literal["block", "warn"] = "block"


class SubqueryDepth(_Strict):
    enabled: bool = True
    max_depth: int = 3


class Joins(_Strict):
    enabled: bool = True
    max_joins: int = 8
    block_cartesian: bool = True


class RowLimit(_Strict):
    enabled: bool = True
    default_limit: int = 1000
    max_limit: int = 1000


class Cost(_Strict):
    enabled: bool = True
    max_total_cost: float = 1_000_000
    max_node_rows: float = 5_000_000


class GuardrailConfig(_Strict):
    version: int = 1
    audit_log: str = "logs/guardrail_audit.jsonl"
    function_denylist: FunctionDenylist = FunctionDenylist()
    sensitive_columns: SensitiveColumns = SensitiveColumns()
    subquery_depth: SubqueryDepth = SubqueryDepth()
    joins: Joins = Joins()
    row_limit: RowLimit = RowLimit()
    cost: Cost = Cost()


def load_guardrail_config(path: str | Path = "config/guardrails.yaml") -> GuardrailConfig:
    with open(path, encoding="utf-8") as fh:
        return GuardrailConfig.model_validate(yaml.safe_load(fh) or {})
