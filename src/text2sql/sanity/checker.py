"""SanityChecker: result + SQL + Step 1 profile in, SanityReport out. Never raises.

Runs after a query executed. Uses the SQL that actually ran (the guardrail's output), because the
question is "does this RESULT make sense for what was executed". No LLM, no database access,
no quota: it reads the rows already fetched and the profile stored by Step 1.
"""
from __future__ import annotations

import logging

import pandas as pd

from text2sql.prompt.models import SemanticLayer
from text2sql.sanity.checks import CHECKS, Ctx
from text2sql.sanity.lineage import build_model
from text2sql.sanity.models import CheckResult, SanityConfig, SanityReport, load_sanity_config
from text2sql.schema.models import SchemaInfo

log = logging.getLogger(__name__)


def child_map(schema: SchemaInfo, layer: SemanticLayer | None) -> dict[str, set[str]]:
    """parent table -> its child tables, from declared FKs plus the curated join hints."""
    kids: dict[str, set[str]] = {}
    for t in schema.tables:
        for fk in t.foreign_keys:
            kids.setdefault(fk.ref_table, set()).add(t.name)
    for hint in (layer.join_hints if layer else []):
        (lt, lc), (rt, rc) = hint.left.split("."), hint.right.split(".")
        try:
            if rc in schema.table(rt).primary_key:
                kids.setdefault(rt, set()).add(lt)
            elif lc in schema.table(lt).primary_key:
                kids.setdefault(lt, set()).add(rt)
        except KeyError:
            continue
    return kids


class SanityChecker:
    def __init__(self, schema: SchemaInfo, layer: SemanticLayer | None = None,
                 config: SanityConfig | None = None):
        self.schema = schema
        self.config = config or load_sanity_config()
        self.children = child_map(schema, layer)
        self.names = [n for n in CHECKS if n not in self.config.disabled_checks]

    def check(self, sql: str, frame: pd.DataFrame, *, row_count: int, truncated: bool = False) -> SanityReport:
        try:
            model = build_model(sql, self.schema)
            if not model.ok:
                return SanityReport(results=[CheckResult(check=n, outcome="skip", reason=model.reason) for n in self.names])
            ctx = Ctx(self.schema, model, frame, row_count, truncated, self.config, self.children)
            results = []
            for name in self.names:
                try:
                    results.append(CHECKS[name](ctx))
                except Exception as exc:  # noqa: BLE001 - one broken check must not hide the others
                    log.exception("sanity check %s crashed", name)
                    results.append(CheckResult(check=name, outcome="skip", reason=f"crashed: {type(exc).__name__}"))
            return SanityReport(results=results)
        except Exception as exc:  # noqa: BLE001
            log.exception("sanity checker crashed")
            return SanityReport(error=f"{type(exc).__name__}: {str(exc)[:120]}")


def build_sanity_checker(schema: SchemaInfo) -> SanityChecker:
    from text2sql.prompt import load_semantic_layer
    return SanityChecker(schema, load_semantic_layer("config/semantic_layer.yaml"))
