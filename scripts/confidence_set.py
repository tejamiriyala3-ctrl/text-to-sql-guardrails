"""Measure the Step 12 confidence bands on the labelled tuning set. Two phases:

  collect   (LIVE, resumable): for each labelled question run every signal on the reference SQL and
            on every broken copy whose result really differs, and save the raw signals to
            logs/confidence_records.json. Uses the free LLM quota only for signals not yet cached
            (verification: back-translation + judge; the second candidate is cached per question).
  evaluate  (free, offline): feed the SAME recorded signals through the SAME pure functions the
            pipeline uses (votes_from, combine) and report where correct and wrong answers land.

    python -u scripts/confidence_set.py                 # collect (resume) then evaluate
    python scripts/confidence_set.py --evaluate-only    # no LLM, no database

This is a TUNING set (12 questions, one author): it picks between rule variants. It does not
calibrate; that needs the golden set (Step 16) and user feedback (Step 15).
"""
from __future__ import annotations

import argparse
import json
from collections import Counter, defaultdict
from pathlib import Path

import yaml

from text2sql.confidence import (
    ConfidenceConfig, ConfidenceInputs, ConfidenceScorer, CoverageInfo, combine, load_confidence_config, votes_from,
)
from text2sql.sanity.models import SanityReport
from text2sql.validation import complexity, load_validation_config
from text2sql.validation.models import AgreementReport
from text2sql.verification.models import VerificationResult

RECORDS = "logs/confidence_records.json"
QUESTIONABLE = {"signups-2024"}      # its reference counts soft-deleted customers, against the semantic-layer convention


# ====================================================================== collect
def collect(path: str, max_items: int) -> None:
    from sqlalchemy import create_engine

    from text2sql.config import get_database_url
    from text2sql.execution import QueryFailed, execute_query
    from text2sql.generation import GenerationResult, build_generator
    from text2sql.generation.sql_analysis import analyze_sql
    from text2sql.guardrails import Guardrail
    from text2sql.llm import OpenRouterLLM
    from text2sql.prompt import load_semantic_layer
    from text2sql.sandbox import create_reader_engine
    from text2sql.sanity import SanityChecker
    from text2sql.schema import extract_schema
    from text2sql.validation import AlternativeGenerator, MultiQueryValidator
    from text2sql.verification import build_verifier
    from text2sql.verification.mutations import ALL_MUTATORS, mutate_sql

    schema = extract_schema(create_engine(get_database_url()))
    reader = create_reader_engine()
    layer = load_semantic_layer("config/semantic_layer.yaml")
    llm = OpenRouterLLM()
    generator = build_generator(reader, schema, llm)
    guard = Guardrail(schema, reader)
    sanity = SanityChecker(schema, layer)
    verifier = build_verifier(schema, llm)
    vcfg = load_validation_config()
    validator = MultiQueryValidator(AlternativeGenerator(generator, vcfg.alternative), guard, reader, sanity=sanity, config=vcfg)
    scorer = ConfidenceScorer(generator.schema_filter)

    done = {(r["id"], r["sql"]): r for r in json.loads(Path(path).read_text())} if Path(path).exists() else {}
    pairs = yaml.safe_load(open("config/verification_set.yaml"))["pairs"]
    items = []
    for p in pairs:
        ref = p["sql"].strip().rstrip(";")
        d = guard.check(ref, source="measure")
        ref_rows = json.dumps(execute_query(reader, d.sql_out, row_cap=1000).rows, default=str)
        label = "questionable" if p["id"] in QUESTIONABLE else "correct"
        items.append((p["id"], label, "-", p["question"], ref, ref_rows))
        for m in mutate_sql(ref, schema, list(ALL_MUTATORS)):
            dm = guard.check(m.sql, source="measure")
            if not dm.allowed:
                continue
            try:
                mex = execute_query(reader, dm.sql_out, row_cap=1000)
            except QueryFailed:
                continue
            if json.dumps(mex.rows, default=str) == ref_rows:
                continue                                              # not actually a wrong answer
            items.append((p["id"], "questionable" if p["id"] in QUESTIONABLE else "wrong", m.kind, p["question"], m.sql, ref_rows))
    items = items[:max_items]
    print(f"{len(items)} items ({sum(i[1]=='correct' for i in items)} correct, {sum(i[1]=='wrong' for i in items)} wrong, "
          f"{sum(i[1]=='questionable' for i in items)} questionable); {len(done)} already collected")

    failures = 0
    for pid, label, kind, question, sql, _ in items:
        if (pid, sql) in done:
            continue
        dec = guard.check(sql, source="measure")
        ex = execute_query(reader, dec.sql_out, row_cap=dec.row_cap or 1000)
        rep = sanity.check(dec.sql_out, ex.frame, row_count=ex.row_count, truncated=ex.truncated)
        ver = verifier.verify(question, sql)
        if ver.status == "unverified" and "unavailable" in ver.reason:
            failures += 1
            print(f"  [llm unavailable] {pid} {kind}")
            if failures >= 3:
                print("stopping: the LLM is rate-limited or out of quota. Rerun later; finished items are saved.")
                break
            continue
        failures = 0
        trigger = validator.should_run(sql, ver, rep)
        if trigger is None:
            agr = AgreementReport(status="skipped", reason="simple query")
        else:
            primary = GenerationResult(question=question, status="ok", sql=sql, model="meta/muse-ember-1.1:free")
            agr = validator.validate(question, primary=primary, primary_sql_out=dec.sql_out, primary_result=ex,
                                     request_id="measure", trigger=trigger)
        used = sorted(analyze_sql(sql, schema).tables)
        done[(pid, sql)] = dict(id=pid, label=label, kind=kind, question=question, sql=sql, tables_used=used,
                                verification=ver.model_dump(mode="json"), sanity=rep.model_dump(mode="json"),
                                agreement=agr.model_dump(mode="json"),
                                coverage=scorer.coverage(question, used).model_dump(mode="json"))
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        Path(path).write_text(json.dumps(list(done.values()), indent=1))
        print(f"  {label:12} {kind:14} {pid:26} ver={ver.status:9} agree={agr.status}")


# ====================================================================== evaluate
def rebuild(rec: dict) -> ConfidenceInputs:
    return ConfidenceInputs(
        question=rec["question"], sql=rec["sql"], tables_used=rec["tables_used"],
        verification=VerificationResult.model_validate(rec["verification"]),
        sanity=SanityReport.model_validate(rec["sanity"]),
        agreement=AgreementReport.model_validate(rec["agreement"]))


def band_of(rec: dict, cfg: ConfidenceConfig, trigger_kinds: list[str]) -> str:
    inp = rebuild(rec)
    needs = bool([k for k in complexity(inp.sql) if k in trigger_kinds])
    return combine(votes_from(inp, CoverageInfo.model_validate(rec["coverage"]), cfg), needs, cfg).band


def evaluate(path: str) -> None:
    recs = json.loads(Path(path).read_text())
    base = load_confidence_config()
    trig = load_validation_config().trigger.complexity
    by_label = defaultdict(list)
    for r in recs:
        by_label[r["label"]].append(r)
    print(f"=== {len(recs)} records: " + ", ".join(f"{k} {len(v)}" for k, v in by_label.items()) + " ===")

    variants = {
        f"shipped default (diverge={base.diverge})": base,
        "diverge=contradicts": base.model_copy(update={"diverge": "contradicts"}),
        "diverge=weak_then_escalate": base.model_copy(update={"diverge": "weak_then_escalate"}),
        "coverage votes on": base.model_copy(update={"coverage_votes": True}),
    }
    for name, cfg in variants.items():
        print(f"\n--- {name} ---")
        for label in ("correct", "wrong", "questionable"):
            rows = by_label.get(label, [])
            if not rows:
                continue
            c = Counter(band_of(r, cfg, trig) for r in rows)
            print(f"  {label:13} n={len(rows):3}  high {c['high']:3}  medium {c['medium']:3}  low {c['low']:3}")
        wrong = by_label.get("wrong", [])
        correct = by_label.get("correct", [])
        fh = [(r["id"], r["kind"]) for r in wrong if band_of(r, cfg, trig) == "high"]
        fl = [r["id"] for r in correct if band_of(r, cfg, trig) == "low"]
        print(f"  false-high (wrong answers marked HIGH): {len(fh)} of {len(wrong)}  {fh}")
        print(f"  false-low  (correct answers marked LOW): {len(fl)} of {len(correct)}  {fl}")
        if name.startswith("shipped default"):
            kinds = defaultdict(Counter)
            for r in wrong:
                kinds[r["kind"]][band_of(r, cfg, trig)] += 1
            for k in sorted(kinds):
                c = kinds[k]
                print(f"      {k:15} high {c['high']}  medium {c['medium']}  low {c['low']}")

    print("\n--- schema coverage (informational): unexpected tables ---")
    for label in ("correct", "wrong", "questionable"):
        rows = by_label.get(label, [])
        flagged = [r for r in rows if r["coverage"]["unexpected"]]
        print(f"  {label:13} {len(flagged)} of {len(rows)} have an unexpected table "
              f"{[(r['id'], r['kind'], r['coverage']['unexpected']) for r in flagged][:6]}")
    fan = [r for r in by_label.get('wrong', []) if r["kind"] == "fanout_join"]
    print(f"  fanout_join (its best case): {sum(bool(r['coverage']['unexpected']) for r in fan)} of {len(fan)} flagged")

    print("\n--- if every LLM signal is unavailable (quota out): best possible band ---")
    c = Counter()
    for r in recs:
        rr = dict(r)
        rr["verification"] = VerificationResult(status="unverified", reason="quota").model_dump(mode="json")
        rr["agreement"] = AgreementReport(status="not_compared", reason="quota").model_dump(mode="json")
        c[band_of(rr, base, trig)] += 1
    print(f"  {dict(c)}")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--evaluate-only", action="store_true")
    ap.add_argument("--records", default=RECORDS)
    ap.add_argument("--max-items", type=int, default=1000)
    args = ap.parse_args()
    if not args.evaluate_only:
        collect(args.records, args.max_items)
    if Path(args.records).exists():
        evaluate(args.records)


if __name__ == "__main__":
    main()
