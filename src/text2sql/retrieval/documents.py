"""Schema documents: the short texts that get embedded for table retrieval."""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass

from text2sql.prompt.models import SemanticLayer
from text2sql.schema.models import SchemaInfo


@dataclass(frozen=True)
class SchemaDoc:
    key: str  # "orders" (table doc) or "orders.status" (column doc)
    table: str
    column: str | None
    text: str


def humanize(identifier: str) -> str:
    """order_items -> 'order items'. Embedding models read words, not snake_case."""
    return identifier.replace("_", " ").strip()


def build_documents(schema: SchemaInfo, layer: SemanticLayer) -> list[SchemaDoc]:
    """One document per table plus one per non-key column.

    Privacy: values are only included for non-sensitive text columns, exactly the values
    Step 1 already decided were safe to keep (sensitive columns never have samples)."""
    terms_by_col: dict[str, list[str]] = defaultdict(list)
    for term in layer.glossary:
        for ref in term.references:
            terms_by_col[ref].append(term.term)

    docs: list[SchemaDoc] = []
    for t in schema.tables:
        cols = ", ".join(humanize(c.name) for c in t.columns if not c.is_primary_key)
        text = f"Table {humanize(t.name)}."
        if t.comment:
            text += f" {t.comment}"
        text += f" Columns: {cols}."
        docs.append(SchemaDoc(key=t.name, table=t.name, column=None, text=text))

        for c in t.columns:
            if c.is_primary_key:
                continue
            ref = f"{t.name}.{c.name}"
            parts = [f"Column {humanize(c.name)} of table {humanize(t.name)}."]
            desc = layer.column_descriptions.get(ref) or c.comment
            if desc:
                parts.append(desc.rstrip(".") + ".")
            if terms_by_col.get(ref):
                parts.append("Business terms: " + ", ".join(terms_by_col[ref]) + ".")
            if not c.sensitive and c.kind == "text" and c.sample_values:
                parts.append("Values: " + ", ".join(c.sample_values) + ".")
            docs.append(SchemaDoc(key=ref, table=t.name, column=c.name, text=" ".join(parts)))
    return docs
