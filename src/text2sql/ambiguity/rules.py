"""Deterministic checks that need no LLM call (free, instant, predictable)."""
from __future__ import annotations

import re
from dataclasses import dataclass

from text2sql.prompt.models import GlossaryTerm, Interpretation, SemanticLayer
from text2sql.schema.models import SchemaInfo

# When one of these appears, a money word like "sales" may mean a COUNT ("how many sales",
# "sales volume in units"), so the deterministic rule steps aside and the LLM decides.
COUNT_CUES = re.compile(r"\b(how many|number of|count|units?|quantity|volume)\b", re.IGNORECASE)
_YEAR = re.compile(r"\b(19\d{2}|20\d{2})\b")
# Must match the text produced by AmbiguityGate.resolve().
_CLARIFIED = re.compile(r"\[Clarified: use the '([^']+)' meaning")


def _has_phrase(text: str, phrase: str) -> bool:
    return re.search(rf"\b{re.escape(phrase)}\b", text, re.IGNORECASE) is not None


@dataclass(frozen=True)
class GlossaryFinding:
    term: GlossaryTerm
    matched_phrase: str
    chosen: list[Interpretation]  # interpretations the question already names
    count_cue: bool

    @property
    def unresolved(self) -> bool:
        """Ambiguous: no interpretation named, and not obviously a count question."""
        return not self.chosen and not self.count_cue


def find_ambiguous_terms(question: str, layer: SemanticLayer) -> list[GlossaryFinding]:
    findings = []
    for term in layer.glossary:
        if not term.is_ambiguous:
            continue
        phrase = next((p for p in [term.term, *term.synonyms] if _has_phrase(question, p)), None)
        if phrase is None:
            continue
        # An explicit clarification marker (written by AmbiguityGate.resolve) wins over
        # loose word matches: the chosen meaning's description may itself contain another
        # interpretation's label ("net: Charged amount minus refunds" mentions "charged").
        marked = _CLARIFIED.search(question)
        explicit = [i for i in term.interpretations if marked and i.label == marked.group(1)]
        chosen = explicit or [
            i for i in term.interpretations
            if any(_has_phrase(question, w) for w in [i.label, *i.aliases])
        ]
        findings.append(GlossaryFinding(term, phrase, chosen, bool(COUNT_CUES.search(question))))
    return findings


def data_year_range(schema: SchemaInfo) -> tuple[int, int] | None:
    """Earliest and latest year present in any non-sensitive date/time column."""
    years = [
        int(v[:4])
        for t in schema.tables for c in t.columns
        if c.kind == "temporal" and not c.sensitive
        for v in (c.min_value, c.max_value) if v
    ]
    return (min(years), max(years)) if years else None


def years_outside_data(question: str, schema: SchemaInfo) -> list[int]:
    """Explicit years in the question that no date column in the database covers."""
    span = data_year_range(schema)
    if span is None:
        return []
    lo, hi = span
    return sorted({int(y) for y in _YEAR.findall(question) if not lo <= int(y) <= hi})
