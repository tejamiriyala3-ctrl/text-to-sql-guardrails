"""Show which tables the schema filter picks for a question, and why.

    python scripts/show_selection.py "How many PayPal payments were refunded?"
    python scripts/show_selection.py "..." --mode auto        # filter only if over budget
    python scripts/show_selection.py "..." --distractors      # add ~150 fake tables (scale demo)
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

from sqlalchemy import create_engine

from text2sql.config import get_database_url
from text2sql.prompt import PromptBuilder, load_examples, load_semantic_layer
from text2sql.retrieval import FilterConfig, SchemaFilter, default_embedder
from text2sql.schema import extract_schema


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("question")
    parser.add_argument("--mode", choices=["auto", "always", "never"], default="always")
    parser.add_argument("--distractors", action="store_true")
    args = parser.parse_args()

    schema = extract_schema(create_engine(get_database_url()))
    if args.distractors:
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        from tests.distractors import with_distractors

        schema = with_distractors(schema)
    layer = load_semantic_layer("config/semantic_layer.yaml")
    builder = PromptBuilder(schema, layer, load_examples("config/few_shot_examples.yaml"))
    flt = SchemaFilter(schema, layer, default_embedder(), builder=builder,
                       config=FilterConfig(mode=args.mode))
    sel = flt.select(args.question)

    print(f"schema: {len(schema.tables)} tables | mode={sel.mode} filtered={sel.filtered} "
          f"fell_back={sel.fell_back} low_confidence={sel.low_confidence} best={sel.best_score}")
    print(f"selected {len(sel.tables)}:")
    for t in sel.tables:
        print(f"  {t:<24} {'; '.join(sel.reasons[t])}")
    if sel.scores:
        top = sorted(sel.scores.items(), key=lambda kv: -kv[1])[:8]
        print("top semantic scores: " + ", ".join(f"{t}={s:.3f}" for t, s in top))
    prompt = builder.build(args.question, tables=sel.tables)
    print(f"prompt: ~{prompt.meta.estimated_tokens} tokens, examples={prompt.meta.example_ids}")


if __name__ == "__main__":
    main()
