"""Turn the feedback stored by the API into REVIEW files (Step 15). Never edits a live file.

    python scripts/export_feedback.py [--db data/app.db] [--out config/feedback]

    incorrect results -> eval_candidates.yaml   (to become golden-set cases once a reference SQL is written and verified)
    correct results   -> few_shot_candidates.yaml (only if they re-pass every check; see text2sql.feedback)
    everything else   -> rejected.yaml, with the reason

config/few_shot_examples.yaml and config/golden_set.yaml are changed by a person, by hand.
"""
from __future__ import annotations

import argparse

from sqlalchemy import create_engine

from text2sql.ambiguity import check_example_sql
from text2sql.api.store import HistoryStore
from text2sql.config import get_database_url
from text2sql.feedback import build_candidates, write_candidates
from text2sql.guardrails import Guardrail
from text2sql.evaluation.golden import normalise_question
from text2sql.prompt import load_examples
from text2sql.sandbox import create_reader_engine
from text2sql.schema import extract_schema


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--db", default="data/app.db")
    ap.add_argument("--out", default="config/feedback")
    args = ap.parse_args()
    schema = extract_schema(create_engine(get_database_url()))
    reader = create_reader_engine()
    store = HistoryStore(args.db)
    records = store.all_feedback()
    existing = {normalise_question(e.question) for e in load_examples("config/few_shot_examples.yaml")}
    cands = build_candidates(records, schema, Guardrail(schema, reader), lambda sql: check_example_sql(reader, sql), existing)
    paths = write_candidates(cands, args.out)
    print(f"{len(records)} feedback records -> {len(cands.eval_cases)} eval candidates, {len(cands.few_shot)} few-shot candidates, "
          f"{len(cands.rejected)} rejected")
    for q, why in cands.rejected:
        print(f"  rejected {q}: {why}")
    print("wrote: " + ", ".join(str(p) for p in paths.values()))


if __name__ == "__main__":
    main()
