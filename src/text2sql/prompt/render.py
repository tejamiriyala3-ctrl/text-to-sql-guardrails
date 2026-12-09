"""Pure rendering functions: SchemaInfo / SemanticLayer -> prompt text.

No I/O and no randomness, so the same inputs always produce the same bytes.
"""
from __future__ import annotations

import re

from text2sql.prompt.models import FewShotExample, GlossaryTerm, PromptConfig, SemanticLayer
from text2sql.schema.models import ColumnInfo, SchemaInfo, TableInfo

_TYPE_ALIASES = {
    "timestamp without time zone": "timestamp",
    "timestamp with time zone": "timestamptz",
}


def _one_line(text: str) -> str:
    """Collapse newlines so untrusted text (comments, samples) cannot start new prompt lines."""
    return " ".join(text.split())


def _sql_literal(value: str, kind: str) -> str:
    if kind == "boolean":
        return value  # true / false
    return "'" + _one_line(value).replace("'", "''") + "'"


def column_notes(
    table: TableInfo, col: ColumnInfo, layer: SemanticLayer, cfg: PromptConfig
) -> list[str]:
    """The pieces of the trailing `-- ...` comment for one column."""
    notes: list[str] = []
    if cfg.include_descriptions:
        # Curated semantic-layer text wins over the database comment.
        desc = layer.column_descriptions.get(f"{table.name}.{col.name}") or col.comment
        if desc:
            notes.append(_one_line(desc).rstrip("."))
    if col.sensitive:
        notes.append("sensitive; values withheld")
        return notes  # never any values, ranges or samples for sensitive columns
    if cfg.include_samples and col.sample_values:
        shown = ", ".join(_sql_literal(v, col.kind) for v in col.sample_values)
        more = (col.distinct_count or 0) - len(col.sample_values)
        notes.append(f"values: {shown}" + (f" (+{more} more)" if more > 0 else ""))
    if cfg.include_ranges and col.kind == "temporal" and col.min_value and col.max_value:
        notes.append(f"range {col.min_value[:10]} .. {col.max_value[:10]}")
    if (
        cfg.include_null_hints
        and col.null_fraction is not None
        and col.null_fraction >= cfg.null_hint_threshold
    ):
        notes.append(f"mostly NULL ({col.null_fraction:.0%})")
    return notes


def render_table(table: TableInfo, layer: SemanticLayer, cfg: PromptConfig) -> str:
    """DDL-style text for one table. Relationships are NOT inlined (REFERENCES); they are
    listed once in <relationships> so declared FKs and curated hints live in one place."""
    header = []
    if cfg.include_descriptions and table.comment:
        header.append(f"-- {_one_line(table.comment)}")
    if table.row_estimate is not None:
        header.append(f"-- about {table.row_estimate:,} rows")

    lines = []
    for i, col in enumerate(table.columns):
        typ = _TYPE_ALIASES.get(col.type.lower(), col.type.lower())
        line = f"  {col.name} {typ}"
        if col.is_primary_key:
            line += " PRIMARY KEY"
        elif not col.nullable:
            line += " NOT NULL"
        if i < len(table.columns) - 1:
            line += ","
        notes = column_notes(table, col, layer, cfg)
        if notes:
            line += "  -- " + "; ".join(notes)
        lines.append(line)
    return "\n".join(header + [f"CREATE TABLE {table.name} ("] + lines + [");"])


def render_schema(
    schema: SchemaInfo, tables: list[str], layer: SemanticLayer, cfg: PromptConfig
) -> str:
    return "\n\n".join(render_table(schema.table(t), layer, cfg) for t in tables)


def render_relationships(
    schema: SchemaInfo, tables: list[str], layer: SemanticLayer, cfg: PromptConfig
) -> str:
    """Declared FKs plus curated hints, each labelled, only when BOTH ends are in the prompt."""
    included = set(tables)
    lines: list[str] = []
    for t in tables:
        for fk in schema.table(t).foreign_keys:
            if fk.ref_table not in included:
                continue
            pairs = zip(fk.columns, fk.ref_columns)
            joined = " AND ".join(f"{t}.{c} = {fk.ref_table}.{r}" for c, r in pairs)
            lines.append(f"{joined}  [declared]")
    if cfg.include_join_hints:
        for hint in layer.join_hints:
            lt, rt = hint.left.split(".")[0], hint.right.split(".")[0]
            if lt in included and rt in included:
                note = f": {_one_line(hint.note)}" if hint.note else ""
                lines.append(f"{hint.left} = {hint.right}  [hint{note}]")
    return "\n".join(lines)


def match_glossary(
    question: str, terms: list[GlossaryTerm], include_ambiguous: bool = False
) -> list[GlossaryTerm]:
    """Terms whose name or synonym appears as a whole word in the question.
    By default ambiguous terms (interpretations) are skipped: the prompt must not pick a
    meaning (Step 4 owns that). Table selection (Step 3) passes include_ambiguous=True,
    because every interpretation's tables must be available to whoever resolves it."""
    hits = []
    for term in terms:
        if term.is_ambiguous and not include_ambiguous:
            continue
        for phrase in [term.term, *term.synonyms]:
            if re.search(rf"\b{re.escape(phrase)}\b", question, flags=re.IGNORECASE):
                hits.append(term)
                break
    return hits


def render_glossary(terms: list[GlossaryTerm]) -> str:
    lines = []
    for t in terms:
        line = f"- {t.term}: {_one_line(t.definition or '')}"
        if t.sql_hint:
            line += f" SQL: {t.sql_hint}"
        lines.append(line)
    return "\n".join(lines)


def select_examples(
    examples: list[FewShotExample], tables: list[str], limit: int
) -> list[FewShotExample]:
    """Keep an example only if every table it uses is in the prompt; otherwise the model
    would be shown SQL over a table it was told does not exist."""
    included = set(tables)
    return [ex for ex in examples if set(ex.tables) <= included][:limit]


def render_examples(examples: list[FewShotExample]) -> str:
    return "\n\n".join(
        f"Question: {_one_line(ex.question)}\nSQL:\n{ex.sql.strip()}" for ex in examples
    )
