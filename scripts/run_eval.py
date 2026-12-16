"""Run the golden set through the production pipeline (live LLM; resumable; quota-aware).

    python -u scripts/run_eval.py --run-id main                  # run what the quota allows, resume tomorrow
    python -u scripts/run_eval.py --run-id casing-on --ablation casing --tags casing
    python scripts/run_eval.py --run-id main --report-only       # just recompute the summary

Outputs eval_runs/<run-id>/{results.jsonl, summary.json, meta.json}. Cases that hit an LLM outage are
recorded as 'not_run' and retried on the next invocation; they are never counted as wrong.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from sqlalchemy import create_engine

from text2sql.config import get_database_url
from text2sql.evaluation.golden import load_golden
from text2sql.evaluation.report import data_fingerprint, guardrail_effectiveness, render_markdown, summarize
from text2sql.evaluation.runner import EvalRunner
from text2sql.execution import build_pipeline
from text2sql.guardrails import Guardrail
from text2sql.llm import OpenRouterLLM, ResponseCache
from text2sql.prompt import PromptConfig
from text2sql.sandbox import create_reader_engine
from text2sql.schema import extract_schema


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--run-id", default="main")
    ap.add_argument("--ablation", choices=["casing"], help="casing: switch the prompt's casing rule on")
    ap.add_argument("--tags", nargs="*", help="only cases with any of these tags")
    ap.add_argument("--categories", nargs="*")
    ap.add_argument("--max-cases", type=int)
    ap.add_argument("--no-resume", action="store_true")
    ap.add_argument("--no-verify", action="store_true", help="skip Step 9 verification (fewer LLM calls)")
    ap.add_argument("--no-validate", action="store_true", help="skip Step 11 second query (fewer LLM calls)")
    ap.add_argument("--report-only", action="store_true")
    ap.add_argument("--rescore", action="store_true", help="re-score recorded answers after a metric fix (no LLM)")
    args = ap.parse_args()

    run_dir = Path("eval_runs") / args.run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    cases = load_golden()
    if args.tags:
        cases = [c for c in cases if set(c.tags) & set(args.tags)]
    if args.categories:
        cases = [c for c in cases if c.category in args.categories]

    owner = create_engine(get_database_url())
    schema = extract_schema(owner)
    reader = create_reader_engine()
    results = run_dir / "results.jsonl"

    if not (args.report_only or args.rescore):
        # The "before" fingerprint is taken once per run id and kept, so a run that is interrupted and
        # resumed is still compared against the state before its FIRST case.
        start_file = run_dir / "fingerprint_before.json"
        if args.no_resume or not start_file.exists():
            start_file.write_text(json.dumps(data_fingerprint(owner)))
        before = json.loads(start_file.read_text())
        llm = OpenRouterLLM(cache=ResponseCache(run_dir / "llm"))       # run-scoped cache, not the global one
        pc = PromptConfig(include_casing_rule=True) if args.ablation == "casing" else None
        pipeline = build_pipeline(reader, schema, llm, prompt_config=pc, verify=not args.no_verify, validate=not args.no_validate)
        runner = EvalRunner(pipeline, reader, schema, Guardrail(schema, reader))
        runner.on_record = lambda r: print(f"  {r['status']:8} {r['category']:12} {r['id']:28} {r['kind']:34} band={r['confidence_band']} calls={r['llm_calls']}", flush=True)
        recs = runner.run(cases, results, resume=not args.no_resume, max_cases=args.max_cases)
        after = json.loads(json.dumps(data_fingerprint(owner)))
        (run_dir / "meta.json").write_text(json.dumps({
            "ablation": args.ablation, "verify": not args.no_verify, "validate": not args.no_validate,
            "database_unchanged": before == after}, indent=1))
    if args.rescore:
        scorer = EvalRunner(None, reader, schema, Guardrail(schema, reader))
        for cid, old, new in scorer.rescore(cases, results):
            print(f"  rescored {cid}: {old} -> {new}")
    recs = [json.loads(x) for x in results.read_text().splitlines() if x.strip()] if results.exists() else []
    summary = summarize(recs, len(cases))
    guard = guardrail_effectiveness(Guardrail(schema, reader))
    meta = json.loads((run_dir / "meta.json").read_text()) if (run_dir / "meta.json").exists() else {}
    summary["guardrail"] = guard
    summary["database_unchanged"] = meta.get("database_unchanged")
    (run_dir / "summary.json").write_text(json.dumps(summary, indent=1))
    print("\n" + render_markdown(summary, guard, meta.get("database_unchanged")))
    print(f"\nnot run: {summary['not_run_ids']}")


if __name__ == "__main__":
    main()
