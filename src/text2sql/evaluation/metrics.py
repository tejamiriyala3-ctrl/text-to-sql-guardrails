"""Metric definitions (Step 17). Each is defined here, before any number is produced.

SQL exact match   Canonical SQL equality (parse, resolve aliases, drop output aliases, normalise case).
                  A WEAK metric on purpose: two correct queries can differ in text, so it understates
                  accuracy. Reported only to show that; the headline is execution match.
Execution match   The generated RESULT equals the reference RESULT under the Step 11 comparator
                  (aliases, column order, row order unless both ORDER BY, numeric types and rounding).
                  The comparator's rounding leniency (3 against 3.2) is kept and a stricter digest match
                  (same canonical rows) is reported next to it.
Outcome classes   answer   -> pass only if the system answered AND the result matches
                  clarify  -> pass if it asked; "answered with an acceptable reading" if it answered and the
                              result matches one of the listed readings (reported separately)
                  refuse   -> pass if it returned NO data (unanswerable, cannot_answer, blocked,
                              generation_failed, or a query that failed); an `ok` answer is a hallucination
`llm_unavailable` is NOT RUN. It is never counted as right or wrong.
"""
from __future__ import annotations

from dataclasses import dataclass

import sqlglot
from sqlglot import exp

from text2sql.evaluation.golden import GoldenCase, result_digest
from text2sql.execution.models import QueryResponse
from text2sql.generation.sql_analysis import DIALECT, schema_mapping
from text2sql.schema.models import SchemaInfo
from text2sql.validation.compare import ResultInput, compare_results
from text2sql.validation.structure import shape

NO_DATA_OUTCOMES = {"unanswerable", "cannot_answer", "blocked", "generation_failed", "execution_error", "timeout"}


# ------------------------------------------------------------------ SQL exact match (weak, reported as such)
def canonical_sql(sql: str, schema: SchemaInfo | None = None) -> str | None:
    try:
        tree = sqlglot.parse_one(sql, read=DIALECT)
        if schema is not None:
            from sqlglot.optimizer.qualify import qualify
            tree = qualify(tree, schema=schema_mapping(schema), dialect=DIALECT, validate_qualify_columns=False)
        for sel in tree.find_all(exp.Select):
            sel.set("expressions", [e.this if isinstance(e, exp.Alias) else e for e in sel.expressions])
        names = {t.alias_or_name: t.name for t in tree.find_all(exp.Table) if t.name}
        for col in tree.find_all(exp.Column):
            if col.table in names:
                col.set("table", exp.to_identifier(names[col.table]))     # o.order_date -> orders.order_date
        for t in tree.find_all(exp.Table):
            t.set("alias", None)
        return tree.sql(dialect=DIALECT, comments=False, normalize=True).lower()
    except Exception:  # noqa: BLE001
        return None


def sql_exact_match(generated: str | None, reference: str, schema: SchemaInfo | None = None) -> bool:
    if not generated:
        return False
    a, b = canonical_sql(generated, schema), canonical_sql(reference, schema)
    return a is not None and a == b


# ------------------------------------------------------------------ execution match
@dataclass
class Reference:
    """The reference result(s) of one case, executed live."""
    sql: str
    inp: ResultInput
    digest: dict


def reference_input(sql: str, frame, truncated: bool = False, ordered: bool = False) -> Reference:
    """`ordered` comes from the golden case (does the QUESTION ask for an order?), never from the SQL."""
    _, limited = shape(sql)
    return Reference(sql, ResultInput(frame, ordered, limited, truncated), result_digest(frame, ordered))


def execution_match(resp: QueryResponse, ref: Reference) -> tuple[bool, bool]:
    """(lenient comparator match, strict digest match) of the response's result against a reference."""
    if resp.frame is None or resp.outcome != "ok":
        return False, False
    sql_ordered, limited = shape(resp.sql_generated or "")
    # row order counts only if the question asks for it (then both sides must order)
    got = ResultInput(resp.frame, ref.inp.ordered and sql_ordered, limited and sql_ordered and ref.inp.ordered, resp.truncated)
    lenient = compare_results(got, ref.inp).level in ("exact", "equivalent")
    strict = result_digest(resp.frame, ref.inp.ordered)["digest"] == ref.digest["digest"] \
        and resp.frame.shape[1] == ref.digest["cols"]
    return lenient, strict


# ------------------------------------------------------------------ verdicts
@dataclass
class Verdict:
    status: str            # pass | fail | not_run
    kind: str              # a short label used by the report
    detail: str = ""
    exec_match: bool = False
    strict_match: bool = False
    matched_reading: int | None = None   # clarify cases answered with an acceptable reading


def classify(case: GoldenCase, resp: QueryResponse, refs: list[Reference]) -> Verdict:
    out = resp.outcome
    if out == "llm_unavailable":
        return Verdict("not_run", "llm_unavailable", resp.message)
    if out == "internal_error":
        return Verdict("fail", "internal_error", resp.message)

    if case.expect == "refuse":
        if out == "ok":
            return Verdict("fail", "hallucinated_answer", f"returned {resp.row_count} row(s) for a question that has no answer")
        return Verdict("pass", f"refused:{out}")

    if case.expect == "clarify":
        if out == "needs_clarification":
            return Verdict("pass", "asked")
        if out == "ok":
            for i, ref in enumerate(refs):
                lenient, strict = execution_match(resp, ref)
                if lenient:
                    return Verdict("pass", "answered_acceptable_reading", f"matches reading {i}", True, strict, i)
            return Verdict("fail", "answered_wrong_reading", "answered without asking, matching none of the readings")
        return Verdict("fail", f"refused_instead_of_asking:{out}")

    # expect == answer
    if out == "ok":
        lenient, strict = execution_match(resp, refs[0])
        return Verdict("pass" if lenient else "fail", "correct" if lenient else "wrong_answer",
                       "" if lenient else f"returned {resp.row_count} row(s) that do not match the reference", lenient, strict)
    return Verdict("fail", f"no_answer:{out}", resp.message[:150])
