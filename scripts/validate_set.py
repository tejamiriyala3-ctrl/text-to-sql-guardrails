"""Measure Step 11 (multi-query validation). LIVE: one second-candidate generation per question
(~12 free-tier calls, cached on rerun). The mutant comparisons cost nothing.

    python -u scripts/validate_set.py [--avoid meta/muse-ember-1.1:free]

For each labelled question (config/verification_set.yaml):
  1. one independent second candidate is generated (a model other than --avoid is preferred);
  2. it is compared with the hand-written REFERENCE SQL: does the second candidate itself get it
     right? (agree = right; this is also the false-alarm rate on correct first queries);
  3. only for questions where the candidate matched the reference, each broken copy of the
     reference (the Step 9 and Step 10 mutations) plays the "first query": is it caught?
Detection is reported two ways: if the second query ALWAYS runs, and under the trigger rule
(complex SQL, or a sanity flag, which is free to compute; the verification-flag trigger is not
measured here).
"""
from __future__ import annotations

import argparse
import json
from collections import Counter, defaultdict
from pathlib import Path

import yaml
from sqlalchemy import create_engine

from text2sql.config import get_database_url
from text2sql.execution import QueryFailed, execute_query
from text2sql.generation import GenerationResult, build_generator
from text2sql.guardrails import Guardrail
from text2sql.llm import LLMError, OpenRouterLLM
from text2sql.prompt import load_semantic_layer
from text2sql.sandbox import create_reader_engine
from text2sql.sanity import SanityChecker
from text2sql.schema import extract_schema
from text2sql.validation import (
    AlternativeGenerator, MultiQueryValidator, ResultInput, compare_results, load_validation_config, shape,
)
from text2sql.verification.mutations import ALL_MUTATORS, mutate_sql


def run_sql(guard, reader, sql):
    d = guard.check(sql, source="measure")
    if not d.allowed:
        return None, "blocked: " + "; ".join(d.blocked_reasons)[:80]
    try:
        return execute_query(reader, d.sql_out, row_cap=d.row_cap or 1000), None
    except QueryFailed as exc:
        return None, f"{exc.kind}: {exc.message[:60]}"


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--avoid", default="meta/muse-ember-1.1:free")
    ap.add_argument("--no-examples", action="store_true", help="leave few-shot examples out of the second prompt")
    ap.add_argument("--out", default="logs/validate_set_results.json")
    ap.add_argument("--verification", default="logs/verify_set_results.json",
                    help="Step 9 results: lets the trigger also use a verification flag where the same SQL was verified")
    args = ap.parse_args()

    schema = extract_schema(create_engine(get_database_url()))
    reader = create_reader_engine()
    layer = load_semantic_layer("config/semantic_layer.yaml")
    cfg = load_validation_config()
    if args.no_examples:
        cfg = cfg.model_copy(update={"alternative": cfg.alternative.model_copy(update={"include_examples": False})})
    llm = OpenRouterLLM()
    generator = build_generator(reader, schema, llm)
    guard = Guardrail(schema, reader)
    sanity = SanityChecker(schema, layer)
    validator = MultiQueryValidator(AlternativeGenerator(generator, cfg.alternative), guard, reader, sanity=sanity, config=cfg)
    pairs = yaml.safe_load(open("config/verification_set.yaml"))["pairs"]
    ver = {}
    if Path(args.verification).exists():
        ver = {x["sql"].strip(): x["status"] for x in json.load(open(args.verification))}

    rows, stats = [], defaultdict(Counter)
    models = Counter()
    print(f"=== second candidates ({'no examples' if args.no_examples else 'with examples'}; avoiding {args.avoid}) ===")
    for p in pairs:
        ref_sql = p["sql"].strip().rstrip(";")
        primary = GenerationResult(question=p["question"], status="ok", sql=ref_sql, model=args.avoid)
        try:
            alt = validator.alternative.generate(p["question"], primary)
        except LLMError as exc:
            print(f"  {p['id']:28} LLM unavailable: {str(exc)[:80]}")
            rows.append(dict(id=p["id"], alt="llm_unavailable"))
            continue
        models[alt.model] += 1
        if alt.status != "ok":
            print(f"  {p['id']:28} no second query: {alt.status} {alt.reason}")
            rows.append(dict(id=p["id"], alt=alt.status, reason=alt.reason, model=alt.model))
            continue
        ref_ex, _ = run_sql(guard, reader, ref_sql)
        alt_ex, err = run_sql(guard, reader, alt.sql)
        if alt_ex is None:
            print(f"  {p['id']:28} second query unusable: {err}")
            rows.append(dict(id=p["id"], alt="failed", reason=err, model=alt.model, alt_sql=alt.sql))
            continue
        o_ref, l_ref = shape(ref_sql)
        o_alt, l_alt = shape(alt.sql)
        c = compare_results(ResultInput(ref_ex.frame, o_ref, l_ref, ref_ex.truncated),
                            ResultInput(alt_ex.frame, o_alt, l_alt, alt_ex.truncated), cfg.compare)
        right = c.level in ("exact", "equivalent")
        print(f"  {p['id']:28} {c.level:11} {alt.model}  {c.description[:90]}")
        rows.append(dict(id=p["id"], alt="ok", level=c.level, right=right, model=alt.model, alt_sql=alt.sql,
                         description=c.description, same_model=alt.model == args.avoid))
        if not right:
            continue
        # ---- detection: each broken copy of the reference is the "first query"
        ref_h = json.dumps(ref_ex.rows, default=str)
        for m in mutate_sql(ref_sql, schema, list(ALL_MUTATORS)):
            mex, _ = run_sql(guard, reader, m.sql)
            if mex is None or json.dumps(mex.rows, default=str) == ref_h:
                continue                              # failed to run, or not actually a wrong answer
            o_m, l_m = shape(m.sql)
            cm = compare_results(ResultInput(mex.frame, o_m, l_m, mex.truncated),
                                 ResultInput(alt_ex.frame, o_alt, l_alt, alt_ex.truncated), cfg.compare)
            detected = cm.level == "different"
            rep = sanity.check(m.sql, mex.frame, row_count=mex.row_count, truncated=mex.truncated)
            triggered = validator.should_run(m.sql, None, rep) is not None
            known = m.sql.strip() in ver                       # Step 9 also looked at this exact SQL
            via_ver = (not triggered) and known and ver[m.sql.strip()] in ("partial", "diverged")
            s = stats[m.kind]
            s["ver_known"] += known and not triggered
            s["triggered_with_verification"] += triggered or via_ver
            s["detected_with_verification"] += detected and (triggered or via_ver)
            s["mutants"] += 1
            s["detected_always"] += detected
            s["triggered"] += triggered
            s["detected_triggered"] += detected and triggered
            s["not_compared"] += cm.level == "not_compared"
            s["tie"] += cm.level == "partial"

    Path(args.out).parent.mkdir(parents=True, exist_ok=True)
    Path(args.out).write_text(json.dumps(rows, indent=2))
    ok = [r for r in rows if r.get("alt") == "ok"]
    right = [r for r in ok if r["right"]]
    print(f"\nsecond candidates produced and run: {len(ok)} of {len(pairs)}; matched the reference: {len(right)}")
    print(f"models that answered: {dict(models)}; fell back to the avoided model: {sum(r.get('same_model', False) for r in ok)}")
    print(f"wrong or different from the reference: {[(r['id'], r['level']) for r in ok if not r['right']]}")
    print(f"\n=== detection (only questions whose second query matched the reference) ===")
    print(f"{'kind':16}{'wrong answers':>14}{'caught (always run)':>21}{'trigger fires':>15}{'caught (trigger rule)':>23}{'tie/uncomparable':>18}")
    tot = Counter()
    for kind in ALL_MUTATORS:
        s = stats[kind]
        print(f"{kind:16}{s['mutants']:>14}{s['detected_always']:>21}{s['triggered']:>15}{s['detected_triggered']:>23}{s['tie'] + s['not_compared']:>18}")
        tot.update(s)
    print(f"{'TOTAL':16}{tot['mutants']:>14}{tot['detected_always']:>21}{tot['triggered']:>15}{tot['detected_triggered']:>23}")
    print(f"\nIf a Step 9 verification flag also triggers it (known for {tot['ver_known']} of the {tot['mutants'] - tot['triggered']} "
          f"mutants the other rules skip): trigger fires for {tot['triggered_with_verification']}, "
          f"catches {tot['detected_with_verification']} of {tot['mutants']}")


if __name__ == "__main__":
    main()
