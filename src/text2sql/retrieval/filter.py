"""SchemaFilter: question -> the tables worth sending to the prompt builder.

Optimised for RECALL. A missing table guarantees a wrong query; an extra table only costs
tokens. Selection = lexical hits ∪ glossary hits ∪ semantic top-k ∪ semantic margin,
then a join-graph closure adds the bridge tables that connect them.
"""
from __future__ import annotations

import re
from collections import Counter, defaultdict
from typing import Literal

import numpy as np
from pydantic import BaseModel, ConfigDict

from text2sql.prompt.builder import PromptBuilder, PromptTooLarge
from text2sql.prompt.models import SemanticLayer
from text2sql.prompt.render import match_glossary
from text2sql.retrieval.documents import build_documents, humanize
from text2sql.retrieval.embedder import Embedder
from text2sql.retrieval.join_graph import JoinGraph
from text2sql.schema.models import SchemaInfo

Mode = Literal["auto", "always", "never"]

# Column names too generic to identify a table on their own.
_GENERIC_COLUMNS = {"id", "name", "status", "amount", "quantity", "created_at", "country"}


class FilterConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    # auto: filter only when the full schema does not fit the prompt budget (critique C12).
    mode: Mode = "auto"
    top_k: int = 4
    # Also keep any table whose semantic score is within this distance of the best one.
    # Relative, because absolute cosine values differ between embedding models.
    relative_margin: float = 0.03
    # The ONE absolute threshold: below it, with no lexical/glossary hit, the question is
    # treated as probably unrelated to this database. Model-specific: calibrated for
    # bge-small-en-v1.5 on config/table_recall_set.yaml; recalibrate if the model changes.
    off_topic_threshold: float = 0.57
    min_value_len: int = 3  # sample values shorter than this are not used for lexical hits
    use_join_hints: bool = True


class TableSelection(BaseModel):
    model_config = ConfigDict(frozen=True)

    tables: list[str]  # sorted; pass to PromptBuilder.build(question, tables=...)
    reasons: dict[str, list[str]]  # table -> why it was selected
    scores: dict[str, float]  # semantic score per table (empty when no filtering ran)
    mode: Mode
    filtered: bool  # False when the full schema was used
    fell_back: bool  # True when filtering ran but gave up and used the full schema
    low_confidence: bool  # nothing in the question clearly points at this schema
    best_score: float | None


def _singular(word: str) -> str:
    if word.endswith("ies"):
        return word[:-3] + "y"
    if word.endswith(("sses", "shes", "ches", "xes")):
        return word[:-2]
    if word.endswith("s") and not word.endswith("ss"):
        return word[:-1]
    return word


def _phrase_pattern(phrase: str) -> re.Pattern[str]:
    return re.compile(rf"\b{re.escape(phrase)}\b", re.IGNORECASE)


class SchemaFilter:
    def __init__(
        self,
        schema: SchemaInfo,
        layer: SemanticLayer,
        embedder: Embedder,
        builder: PromptBuilder | None = None,
        config: FilterConfig | None = None,
    ):
        self.schema = schema
        self.layer = layer
        self.embedder = embedder
        self.builder = builder  # needed for mode="auto" (does the full schema fit?)
        self.config = config or FilterConfig()
        if self.config.mode == "auto" and builder is None:
            raise ValueError("mode='auto' needs a PromptBuilder to measure the full prompt")

        self.all_tables = sorted(t.name for t in schema.tables)
        self.docs = build_documents(schema, layer)
        self.doc_vectors = embedder.embed_documents([d.text for d in self.docs])
        self.doc_tables = [d.table for d in self.docs]
        self.graph = JoinGraph(schema, layer, use_hints=self.config.use_join_hints)
        self.lexicon = self._build_lexicon()

    # ------------------------------------------------------------------ setup
    def _build_lexicon(self) -> list[tuple[re.Pattern[str], str, str]]:
        """(pattern, table, label) triples for exact mentions in the question."""
        entries: list[tuple[re.Pattern[str], str, str]] = []
        col_owner = Counter(c.name for t in self.schema.tables for c in t.columns)
        for t in self.schema.tables:
            words = humanize(t.name).split()
            forms = {t.name, " ".join(words), " ".join(words[:-1] + [_singular(words[-1])])}
            for form in sorted(forms):
                entries.append((_phrase_pattern(form), t.name, f"table name '{form}'"))
            for c in t.columns:
                # A column name identifies a table only if no other table has it.
                distinctive = (
                    col_owner[c.name] == 1
                    and c.name not in _GENERIC_COLUMNS
                    and not c.name.endswith(("_id", "_ref"))
                )
                if distinctive:
                    entries.append((_phrase_pattern(humanize(c.name)), t.name, f"column '{c.name}'"))
                if not c.sensitive and c.kind == "text" and c.sample_values:
                    for v in c.sample_values:
                        if len(v) >= self.config.min_value_len and not v.endswith("…"):
                            entries.append((_phrase_pattern(v), t.name, f"value '{v}' in {c.name}"))
        return entries

    # ------------------------------------------------------------------ public
    def evidence(self, question: str) -> tuple[dict[str, list[str]], dict[str, float], list[str], float]:
        """Why each table looks relevant to the question: (reasons, semantic scores, tables ranked
        best first, best score). Independent of mode and of whether the full schema fits, so
        later steps (Step 12 schema coverage) can ask "which tables does this question point at?"
        without re-deriving it. `select` is built on it and behaves exactly as before."""
        reasons: dict[str, list[str]] = defaultdict(list)

        # 1. Lexical: exact mentions of table names, distinctive columns, sample values.
        for pattern, table, label in self.lexicon:
            if pattern.search(question):
                reasons[table].append(f"lexical: {label}")

        # 2. Glossary, INCLUDING ambiguous terms: every interpretation's tables must be
        #    available, otherwise Step 4 could only ever offer the interpretations we kept.
        for term in match_glossary(question, list(self.layer.glossary), include_ambiguous=True):
            for ref in term.references:
                reasons[ref.split(".")[0]].append(f"glossary: '{term.term}'")

        # 3. Semantic: table score = best of its table doc and its column docs.
        q = self.embedder.embed_query(question)
        sims = self.doc_vectors @ q
        scores: dict[str, float] = {}
        for table, sim in zip(self.doc_tables, sims):
            scores[table] = max(scores.get(table, -1.0), float(sim))
        ranked = sorted(scores, key=lambda t: (-scores[t], t))
        best = scores[ranked[0]]
        for i, table in enumerate(ranked):
            if i < self.config.top_k:
                reasons[table].append(f"semantic: top-{self.config.top_k} ({scores[table]:.3f})")
            elif scores[table] >= best - self.config.relative_margin:
                reasons[table].append(f"semantic: within margin ({scores[table]:.3f})")
        return reasons, scores, ranked, best

    def select(self, question: str) -> TableSelection:
        mode = self.config.mode
        if mode == "never":
            return self._full(mode, filtered=False)

        # Scoring always runs in auto/always mode, even when the full schema will be sent:
        # the low_confidence / best_score signal is useful downstream (Step 4: "is this
        # question even about this database?") and costs one query embedding.
        reasons, scores, ranked, best = self.evidence(question)

        # 4. Off-topic guard: no exact evidence and weak similarity -> don't guess a subset.
        exact_evidence = any(
            r.startswith(("lexical", "glossary")) for rs in reasons.values() for r in rs
        )
        low_confidence = not exact_evidence and best < self.config.off_topic_threshold
        rounded = {t: round(s, 4) for t, s in scores.items()}
        signal = {"scores": rounded, "best_score": round(best, 4)}

        # auto: the full schema fits, so send all of it (filtering could only lose recall),
        # but keep the confidence signal.
        if mode == "auto" and self._full_schema_fits(question):
            return self._full(mode, filtered=False, low_confidence=low_confidence).model_copy(update=signal)

        # Off-topic in "always" mode: don't guess a subset, fall back to the full schema.
        # (In auto mode we only get here when the full schema does NOT fit, so we must
        # still send a subset; it is flagged low_confidence.)
        if low_confidence and mode == "always":
            full = self._full(mode, filtered=True, fell_back=True, low_confidence=True)
            return full.model_copy(update=signal)

        # 5. Bridge closure: add the tables that connect the selected ones.
        for table in sorted(self.graph.bridge_tables(set(reasons))):
            reasons[table].append("bridge: connects selected tables")

        return TableSelection(
            tables=sorted(reasons),
            reasons={t: reasons[t] for t in sorted(reasons)},
            scores=rounded,
            mode=mode,
            filtered=True,
            fell_back=False,
            low_confidence=low_confidence,
            best_score=round(best, 4),
        )

    # ------------------------------------------------------------------ helpers
    def _full_schema_fits(self, question: str) -> bool:
        """True if the unfiltered prompt fits WITHOUT the builder trimming anything."""
        if self.builder is None:
            return False
        try:
            return not self.builder.build(question).meta.dropped_sections
        except PromptTooLarge:
            return False

    def _full(self, mode: Mode, filtered: bool, fell_back: bool = False,
              low_confidence: bool = False) -> TableSelection:
        label = "full-schema: fell back" if fell_back else "full-schema: fits the budget"
        return TableSelection(
            tables=self.all_tables,
            reasons={t: [label] for t in self.all_tables},
            scores={},
            mode=mode,
            filtered=filtered,
            fell_back=fell_back,
            low_confidence=low_confidence,
            best_score=None,
        )
