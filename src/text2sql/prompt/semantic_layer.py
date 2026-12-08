"""Load the hand-curated YAML files and check every reference against the real schema."""
from __future__ import annotations

from pathlib import Path

import yaml

from text2sql.prompt.models import FewShotExample, FewShotFile, SemanticLayer
from text2sql.schema.models import SchemaInfo


def _read_yaml(path: str | Path) -> dict:
    # safe_load only builds plain data (dicts, lists, strings). yaml.load can construct
    # arbitrary Python objects from a crafted file, so it is never used.
    with open(path, encoding="utf-8") as fh:
        data = yaml.safe_load(fh)
    if not isinstance(data, dict):
        raise ValueError(f"{path}: expected a YAML mapping at the top level")
    return data


def load_semantic_layer(path: str | Path) -> SemanticLayer:
    return SemanticLayer.model_validate(_read_yaml(path))


def load_examples(path: str | Path) -> list[FewShotExample]:
    return list(FewShotFile.model_validate(_read_yaml(path)).examples)


def validate_against_schema(
    layer: SemanticLayer, examples: list[FewShotExample], schema: SchemaInfo
) -> None:
    """Raise ValueError listing EVERY bad reference (not just the first), so one edit
    session can fix them all."""
    columns = {f"{t.name}.{c.name}" for t in schema.tables for c in t.columns}
    tables = {t.name for t in schema.tables}
    errors: list[str] = []

    def check_col(ref: str, where: str) -> None:
        if ref not in columns:
            errors.append(f"{where}: unknown column {ref!r}")

    for ref in layer.column_descriptions:
        check_col(ref, "column_descriptions")
    for i, hint in enumerate(layer.join_hints):
        check_col(hint.left, f"join_hints[{i}].left")
        check_col(hint.right, f"join_hints[{i}].right")
    for term in layer.glossary:
        for ref in term.references:
            check_col(ref, f"glossary[{term.term!r}]")
    seen_ids: set[str] = set()
    for ex in examples:
        if ex.id in seen_ids:
            errors.append(f"examples: duplicate id {ex.id!r}")
        seen_ids.add(ex.id)
        for t in ex.tables:
            if t not in tables:
                errors.append(f"examples[{ex.id}]: unknown table {t!r}")
    if errors:
        raise ValueError("Semantic layer does not match the schema:\n  " + "\n  ".join(errors))
