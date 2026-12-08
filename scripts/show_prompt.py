"""Print the prompt that would be sent for a question (no LLM call).

    python scripts/show_prompt.py "How many VIP customers ordered in 2025?"
    python scripts/show_prompt.py "..." --tables orders customers
    python scripts/show_prompt.py "..." --schema schema.json      # use a saved snapshot
"""
from __future__ import annotations

import argparse

from sqlalchemy import create_engine

from text2sql.config import get_database_url
from text2sql.prompt import PromptBuilder
from text2sql.schema import extract_schema, load_schema


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("question")
    parser.add_argument("--tables", nargs="*", default=None)
    parser.add_argument("--schema", help="path to schema.json (default: extract live)")
    args = parser.parse_args()

    schema = load_schema(args.schema) if args.schema else extract_schema(create_engine(get_database_url()))
    prompt = PromptBuilder.from_files(schema).build(args.question, tables=args.tables)
    print(prompt.as_text())
    print("\n" + "=" * 72)
    print(prompt.meta.model_dump_json(indent=2))


if __name__ == "__main__":
    main()
