"""Step 8 tests: executor, serialisation, and the full pipeline (scripted FakeLLM, real database
as the sandbox reader). No network, no LLM quota. Every audit log points at tmp_path."""
from __future__ import annotations

import datetime as dt
import json
import math
import uuid
from decimal import Decimal

import pytest
from sqlalchemy import event

from text2sql.ambiguity import build_gate
from text2sql.execution import (
    PipelineConfig, QueryFailed, QueryPipeline, classify_db_error, column_type, execute_query,
    render_plan, to_json_safe,
)
from text2sql.execution import pipeline as pipeline_mod
from text2sql.generation import SQLGenerator
from text2sql.generation.models import GenerationResult
from text2sql.guardrails import AuditLog, Guardrail, GuardrailDecision
from text2sql.llm import FakeLLM, LLMError
from text2sql.prompt import PromptBuilder, load_examples, load_semantic_layer
from text2sql.sandbox import SandboxMisconfigured, SandboxSettings

COUNT = "SELECT COUNT(*) AS n FROM orders"
DIV0 = "SELECT id / (id - id) AS x FROM orders"          # data-dependent: only fails at run time
CROSS = "SELECT COUNT(*) AS n FROM orders a CROSS JOIN customers b"  # compiles; guardrail blocks it


def reply(sql="", cannot="", tables=("orders",)):
    return {"sql": sql, "explanation": "Test query.", "tables_used": list(tables), "columns_used": [],
            "self_confidence": 0.8, "assumptions": [], "cannot_answer": cannot}


# ================================================================== serialisation
@pytest.mark.parametrize("value, expected", [
    (Decimal("12.50"), 12.5), (Decimal("NaN"), "NaN"), (Decimal("-Infinity"), "-Infinity"),
    (float("nan"), "NaN"), (float("inf"), "Infinity"), (float("-inf"), "-Infinity"),
    (dt.date(2025, 3, 1), "2025-03-01"), (dt.datetime(2025, 3, 1, 12, 30), "2025-03-01T12:30:00"),
    (dt.time(8, 5), "08:05:00"), (dt.timedelta(days=2), "2 days, 0:00:00"),
    (uuid.UUID(int=1), "00000000-0000-0000-0000-000000000001"), (b"\x01\xff", "\\x01ff"),
    (True, True), (7, 7), ("x", "x"), (None, None),
    ([1, Decimal("2.5")], [1, 2.5]), ({"a": dt.date(2025, 1, 1)}, {"a": "2025-01-01"}),
])
def test_to_json_safe(value, expected):
    assert to_json_safe(value) == expected


def test_everything_serialises_without_nan():
    values = [float("nan"), float("inf"), Decimal("NaN"), Decimal("1.1"), dt.datetime.now(), uuid.uuid4(),
              b"ab", {"k": [float("nan")]}, object()]
    json.dumps([to_json_safe(v) for v in values], allow_nan=False)  # must not raise


def test_column_type_names():
    assert column_type([None, True]) == "boolean"      # bool is not reported as integer
    assert column_type([1]) == "integer" and column_type([Decimal("1")]) == "numeric"
    assert column_type([dt.datetime.now()]) == "timestamp" and column_type([dt.date.today()]) == "date"
    assert column_type([None, None]) == "unknown" and column_type([]) == "unknown"


def test_render_plan():
    tree = [{"Plan": {"Node Type": "Aggregate", "Startup Cost": 1, "Total Cost": 2.5, "Plan Rows": 1,
                      "Plans": [{"Node Type": "Seq Scan", "Relation Name": "orders",
                                 "Startup Cost": 0, "Total Cost": 1.5, "Plan Rows": 20000}]}}]
    out = render_plan(tree).splitlines()
    assert out[0].startswith("Aggregate") and out[1].lstrip().startswith("-> Seq Scan on orders")
    assert "rows=20000" in out[1]
    assert render_plan(None) is None and render_plan([]) is None


# ================================================================== executor
def test_executor_returns_typed_capped_result(reader):
    r = execute_query(reader, "SELECT id, status, total_amount, order_date FROM orders ORDER BY id LIMIT 3",
                      row_cap=10)
    assert [(c.name, c.type) for c in r.columns] == [("id", "integer"), ("status", "text"),
                                                    ("total_amount", "numeric"), ("order_date", "timestamp")]
    assert r.row_count == 3 and not r.truncated and len(r.rows) == 3
    assert isinstance(r.frame.loc[0, "total_amount"], Decimal)       # exact value kept in the frame
    assert isinstance(r.rows[0][2], float) and isinstance(r.rows[0][3], str)  # JSON-safe in the rows
    json.dumps(r.rows, allow_nan=False)
    assert r.elapsed_ms > 0


def test_nulls_do_not_turn_integers_into_floats(reader):
    r = execute_query(reader, "SELECT CASE WHEN id = 1 THEN NULL ELSE id END AS v FROM orders ORDER BY id LIMIT 3",
                      row_cap=10)
    assert r.rows == [[None], [2], [3]]                 # JSON side: still integers
    assert str(r.frame["v"].dtype) == "Int64"           # frame side: not float64 (2.0, 3.0)


def test_duplicate_column_names_survive(reader):
    r = execute_query(reader, "SELECT a.id, b.id FROM orders a JOIN orders b ON a.id = b.id ORDER BY a.id LIMIT 2",
                      row_cap=10)
    assert [c.name for c in r.columns] == ["id", "id"]
    assert r.rows == [[1, 1], [2, 2]] and r.frame.shape == (2, 2)


@pytest.mark.parametrize("sql, cap, rows, truncated", [
    ("SELECT id FROM orders ORDER BY id LIMIT 1001", 1000, 1000, True),   # sentinel row arrived
    ("SELECT id FROM orders ORDER BY id LIMIT 1000", 1000, 1000, False),  # exactly the cap: not truncated
    ("SELECT id FROM orders ORDER BY id LIMIT 5", 1000, 5, False),
    ("SELECT id FROM orders ORDER BY id", 1000, 1000, True),              # backstop: no LIMIT at all
])
def test_cap_and_truncation(reader, sql, cap, rows, truncated):
    r = execute_query(reader, sql, row_cap=cap)
    assert (r.row_count, r.truncated) == (rows, truncated)
    assert len(r.rows) == len(r.frame) == rows


def test_empty_result_keeps_its_columns(reader):
    r = execute_query(reader, "SELECT id, status FROM orders WHERE id < 0", row_cap=10)
    assert r.row_count == 0 and [c.name for c in r.columns] == ["id", "status"]
    assert [c.type for c in r.columns] == ["unknown", "unknown"] and r.frame.shape == (0, 2)


def test_literals_with_colons_and_percents_run_verbatim(reader):
    r = execute_query(reader, "SELECT ':abc' AS a, 'x%y' AS b, '12:30'::text AS c", row_cap=5)
    assert r.rows == [[":abc", "x%y", "12:30"]]


def test_row_cap_must_be_positive(reader):
    with pytest.raises(ValueError):
        execute_query(reader, "SELECT 1", row_cap=0)


@pytest.mark.parametrize("sql, kind, repairable", [
    (DIV0, "sql_error", True),
    ("SELECT nope FROM orders", "sql_error", True),
    ("SELECT email FROM customers", "permission_denied", False),
    ("SELECT nextval('orders_id_seq')", "permission_denied", False),
    ("SELECT pg_sleep(1)", "permission_denied", False),
])
def test_database_errors_are_classified(reader, sql, kind, repairable):
    with pytest.raises(QueryFailed) as exc:
        execute_query(reader, sql, row_cap=10)
    assert exc.value.kind == kind and exc.value.repairable is repairable
    assert exc.value.sqlstate and exc.value.elapsed_ms >= 0


def test_timeout_is_classified_and_not_repairable(reader):
    with pytest.raises(QueryFailed) as exc:
        execute_query(reader, "SELECT COUNT(*) FROM order_items oi JOIN orders o ON o.id = oi.order_id",
                      row_cap=10, settings=SandboxSettings(statement_timeout_ms=1))
    assert exc.value.kind == "timeout" and exc.value.sqlstate == "57014" and not exc.value.repairable


@pytest.mark.parametrize("state, kind", [
    ("57014", "timeout"), ("55P03", "timeout"), ("42501", "permission_denied"),
    ("25006", "read_only_violation"), ("53400", "resource_limit"), ("53100", "resource_limit"),
    ("42703", "sql_error"), ("22012", "sql_error"), ("08006", "database_error"), (None, "database_error"),
])
def test_classify_db_error_table(state, kind):
    class Boom(Exception):
        sqlstate = state
    assert classify_db_error(Boom("x"))[0] == kind


def test_write_statements_fail_in_the_executor_even_without_the_guardrail(reader):
    """The server-side cursor wraps the text in DECLARE ... CURSOR FOR, so only a query can run;
    and the role and read-only transaction refuse anything else. A third, independent layer."""
    for sql in ["UPDATE orders SET status = 'x'", "DELETE FROM orders", "CREATE TABLE t (x int)",
                "WITH d AS (DELETE FROM orders RETURNING id) SELECT id FROM d"]:
        with pytest.raises(QueryFailed):
            execute_query(reader, sql, row_cap=5)


# ================================================================== pipeline
@pytest.fixture(scope="module")
def builder(schema):
    return PromptBuilder(schema, load_semantic_layer("config/semantic_layer.yaml"),
                         load_examples("config/few_shot_examples.yaml"))


class Spy:
    """Captures what reaches the database driver on the reader engine."""

    def __init__(self, engine):
        self.statements: list[str] = []
        self._engine = engine

        def listener(conn, cursor, statement, params, context, many):
            self.statements.append(statement)

        self._listener = listener
        event.listen(engine, "before_cursor_execute", listener)

    def close(self):
        event.remove(self._engine, "before_cursor_execute", self._listener)

    def data_statements(self):
        """Everything except the sandbox's own SET LOCAL lines and EXPLAIN planning calls."""
        return [s for s in self.statements if not s.startswith(("SET LOCAL", "EXPLAIN", "SELECT current_user"))]


@pytest.fixture()
def make(reader, schema, builder, tmp_path):
    spies = []

    def factory(responder, gate=False, **kw):
        fake = FakeLLM(responder if callable(responder) else (lambda p, s, u: responder[p]))
        gen = SQLGenerator(fake, builder, reader, schema,
                           gate=build_gate(reader, schema, fake, with_filter=False) if gate else None)
        guard = Guardrail(schema, reader, audit=AuditLog(tmp_path / "guard.jsonl"))
        pipe = QueryPipeline(gen, guard, reader, audit=AuditLog(tmp_path / "query.jsonl"), **kw)
        pipe.fake, pipe.tmp = fake, tmp_path
        return pipe

    yield factory
    for s in spies:
        s.close()


def audit_lines(pipe):
    return AuditLog(pipe.tmp / "query.jsonl").read()


def test_happy_path_packages_everything(make, reader):
    pipe = make({"generate_sql": reply(COUNT)})
    r = pipe.run("How many orders are there?")
    assert r.outcome == "ok" and r.llm_calls == 1 and not r.repaired_after_error
    assert r.sql_generated == COUNT and r.sql_executed.endswith("LIMIT 1001")   # guardrail's rewrite
    assert r.row_cap == 1000 and r.columns[0].name == "n" and r.rows == [[20000]]
    assert r.row_count == 1 and not r.truncated and r.frame.shape == (1, 1)
    assert r.plan["total_cost"] > 0 and "Aggregate" in r.plan_text and r.plan_text.startswith("Limit")
    assert r.warnings == []                      # an added LIMIT is not a user-facing warning
    t = r.timings
    assert t.generation_ms >= 0 and t.guardrail_ms > 0 and t.execution_ms > 0
    assert t.total_ms >= t.guardrail_ms + t.execution_ms
    assert len(r.result_sha256) == 64 and r.model == "fake/model"


def test_response_is_json_safe_and_hides_the_frame(make):
    pipe = make({"generate_sql": reply("SELECT order_date, total_amount, NULL::int AS z FROM orders "
                                       "ORDER BY id LIMIT 3")})
    r = pipe.run("Show some orders")
    assert r.outcome == "ok"
    dumped = r.model_dump(mode="json")
    assert "frame" not in dumped and "plan_tree" not in dumped
    json.dumps(dumped, allow_nan=False)
    assert isinstance(dumped["rows"][0][0], str) and dumped["rows"][0][2] is None


def test_only_the_guardrails_sql_reaches_the_database(make, reader):
    """The model's SQL has a comment and no LIMIT; the database must receive the REWRITTEN text."""
    spy = Spy(reader)
    try:
        pipe = make({"generate_sql": reply("SELECT COUNT(*) AS n /* sneaky */ FROM orders")})
        r = pipe.run("How many orders?")
    finally:
        spy.close()
    assert r.outcome == "ok" and r.sql_executed.endswith("LIMIT 1001") and "sneaky" not in r.sql_executed
    ran = [s for s in spy.data_statements()]
    assert ran == [r.sql_executed]          # exactly one data statement, exactly the approved text
    assert not any("sneaky" in s for s in spy.statements if not s.startswith("EXPLAIN"))


def test_blocked_query_is_never_executed(make, reader, monkeypatch):
    calls = []
    monkeypatch.setattr(pipeline_mod, "execute_query", lambda *a, **k: calls.append(a))
    spy = Spy(reader)
    try:
        r = make({"generate_sql": reply(CROSS, tables=["orders", "customers"])}).run("count pairs")
    finally:
        spy.close()
    assert r.outcome == "blocked" and r.rows == [] and r.sql_executed is None and r.frame is None
    assert any("joins" in b for b in r.blocked_reasons)
    assert calls == [] and spy.data_statements() == []
    assert r.attempts[0].result == "blocked"


def test_runtime_error_gets_one_repair_and_the_repair_is_rechecked(make):
    pipe = make({"generate_sql": reply(DIV0), "repair_sql": reply(COUNT)})
    r = pipe.run("How many orders?")
    assert r.outcome == "ok" and r.repaired_after_error and r.llm_calls == 2
    assert [c["purpose"] for c in pipe.fake.calls] == ["generate_sql", "repair_sql"]
    assert "division by zero" in pipe.fake.calls[1]["user"]         # the exact database error is shown
    assert [(a.source, a.result) for a in r.attempts] == [("generated", "sql_error"), ("repaired", "ok")]
    assert r.sql_generated == COUNT and r.error is None
    guard_rows = AuditLog(pipe.tmp / "guard.jsonl").read()
    assert [g["source"] for g in guard_rows] == ["llm", "llm_repair"]
    assert {g["request_id"] for g in guard_rows} == {r.request_id}


def test_hostile_repair_is_blocked_not_executed(make, monkeypatch):
    """The repair reply is a SECOND untrusted string from the model; it must hit the guardrail."""
    ran = []
    real = pipeline_mod.execute_query
    monkeypatch.setattr(pipeline_mod, "execute_query", lambda *a, **k: (ran.append(a[1]), real(*a, **k))[1])
    pipe = make({"generate_sql": reply(DIV0), "repair_sql": reply(CROSS, tables=["orders", "customers"])})
    r = pipe.run("How many orders?")
    assert r.outcome == "blocked" and r.repaired_after_error
    assert [(a.source, a.result) for a in r.attempts] == [("generated", "sql_error"), ("repaired", "blocked")]
    assert len(ran) == 1 and "CROSS" not in ran[0].upper()           # only the first query ever ran


def test_repair_is_attempted_once_only(make):
    pipe = make({"generate_sql": reply(DIV0), "repair_sql": reply("SELECT id / (id - id) AS y FROM orders")})
    r = pipe.run("q")
    assert r.outcome == "execution_error" and r.llm_calls == 2 and r.error.kind == "sql_error"
    assert [c["purpose"] for c in pipe.fake.calls] == ["generate_sql", "repair_sql"]


def test_repair_can_be_disabled(make):
    pipe = make({"generate_sql": reply(DIV0)}, config=PipelineConfig(max_execution_repairs=0))
    r = pipe.run("q")
    assert r.outcome == "execution_error" and r.llm_calls == 1 and not r.repaired_after_error


def test_llm_failure_during_repair_returns_the_original_error(make):
    def responder(purpose, system, user):
        if purpose == "repair_sql":
            raise LLMError("all models failed")
        return reply(DIV0)
    r = make(responder).run("q")
    assert r.outcome == "execution_error" and "division by zero" in r.message


def test_timeout_is_reported_and_never_retried(make):
    sql = "SELECT COUNT(*) AS n FROM order_items oi JOIN orders o ON o.id = oi.order_id"
    pipe = make({"generate_sql": reply(sql, tables=["order_items", "orders"])},
                sandbox=SandboxSettings(statement_timeout_ms=1))
    r = pipe.run("q")
    assert r.outcome == "timeout" and r.error.kind == "timeout" and r.llm_calls == 1
    assert [c["purpose"] for c in pipe.fake.calls] == ["generate_sql"]


def test_truncation_is_detected_and_reported(make):
    r = make({"generate_sql": reply("SELECT id FROM orders ORDER BY id")}).run("all order ids")
    assert r.outcome == "ok" and r.row_count == 1000 and r.truncated and r.row_cap == 1000
    assert any("more rows matched" in w for w in r.warnings)


def test_a_limit_the_question_asked_for_is_not_truncation(make):
    r = make({"generate_sql": reply("SELECT id FROM orders ORDER BY id LIMIT 1000")}).run("first 1000 ids")
    assert r.row_count == 1000 and not r.truncated and not any("more rows" in w for w in r.warnings)


def test_same_question_twice_gives_the_same_result(make):
    pipe = make({"generate_sql": reply("SELECT status, COUNT(*) AS n FROM orders GROUP BY status ORDER BY status")})
    a, b = pipe.run("orders by status"), pipe.run("orders by status")
    assert a.rows == b.rows and a.result_sha256 == b.result_sha256
    assert a.request_id != b.request_id


@pytest.mark.parametrize("responder, outcome", [
    ({"generate_sql": reply(cannot="Not in the data")}, "cannot_answer"),
    ({"generate_sql": reply("SELECT revenue FROM orders"), "repair_sql": reply("SELECT revenue FROM orders")},
     "generation_failed"),
])
def test_generation_outcomes_map_to_typed_outcomes(make, responder, outcome):
    r = make(responder).run("q")
    assert r.outcome == outcome and r.rows == [] and r.message


def test_unanswerable_and_clarification_flow(make):
    clear = {"status": "clear", "reason": "one reading", "interpretations": []}
    pipe = make({"triage": clear,
                 "generate_sql": reply("SELECT COUNT(*) AS n FROM orders WHERE order_date >= DATE '2025-10-01'")},
                gate=True)
    r = pipe.run("What was revenue last quarter?")   # glossary rule: ambiguous, no LLM call
    assert r.outcome == "needs_clarification" and len(r.clarification) >= 2 and r.sql_executed is None
    assert pipe.fake.calls == []
    done = pipe.clarify("What was revenue last quarter?", r.clarification[0])
    assert done.outcome == "ok" and done.rows
    assert pipe.run("What was net revenue in 2019?").outcome == "unanswerable"


def test_llm_outage_returns_a_response_not_an_exception(make):
    def down(purpose, system, user):
        raise LLMError("rate limited everywhere")
    pipe = make(down)
    r = pipe.run("q")
    assert r.outcome == "llm_unavailable" and "rate limited" in r.message
    assert [l["outcome"] for l in audit_lines(pipe)] == ["llm_unavailable"]


def test_internal_errors_become_a_response(make, monkeypatch):
    pipe = make({"generate_sql": reply(COUNT)})
    monkeypatch.setattr(pipe.guardrail, "check", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    r = pipe.run("q")
    assert r.outcome == "internal_error" and "boom" not in r.message   # details stay in the log
    assert audit_lines(pipe)[0]["internal_error_type"] == "RuntimeError"


def test_every_outcome_writes_exactly_one_audit_line(make):
    cases = [({"generate_sql": reply(COUNT)}, "ok"),
             ({"generate_sql": reply(CROSS, tables=["orders", "customers"])}, "blocked"),
             ({"generate_sql": reply(cannot="no")}, "cannot_answer"),
             ({"generate_sql": reply(DIV0), "repair_sql": reply(DIV0)}, "execution_error")]
    pipe = make(lambda p, s, u: None)
    for responder, outcome in cases:
        pipe.fake.responder = lambda p, s, u, rs=responder: rs[p]
        assert pipe.run("q").outcome == outcome
    lines = audit_lines(pipe)
    assert [l["outcome"] for l in lines] == [o for _, o in cases]
    assert len({l["request_id"] for l in lines}) == 4
    assert all("rows" not in l and "frame" not in l for l in lines)       # data is never logged
    assert lines[0]["row_count"] == 1 and len(lines[0]["result_sha256"]) == 64 and lines[0]["plan"]


def test_unwritable_audit_is_visible_not_fatal(make, reader, schema, builder, tmp_path):
    pipe = make({"generate_sql": reply(COUNT)})
    class Broken:
        def write(self, record):
            raise OSError("disk full")
    pipe.audit = Broken()
    r = pipe.run("q")
    assert r.outcome == "ok" and "audit log write failed" in r.warnings


# ---- the two layers disagreeing, and wiring safety
class StubGenerator:
    def __init__(self, engine, sql):
        self.engine, self.sql = engine, sql
        self.repairs = 0

    def generate(self, question, already_clarified=False):
        return GenerationResult(question=question, status="ok", sql=self.sql, llm_calls=1, model="stub")

    def repair(self, *a, **k):
        self.repairs += 1
        raise AssertionError("must not be asked to repair a permission error")


class StubGuardrail:
    """Allows anything: simulates a guardrail bug."""
    def __init__(self, engine, real):
        self.engine, self.config = engine, real.config

    def check(self, sql, **kw):
        return GuardrailDecision(True, sql, sql)


def test_a_guardrail_miss_is_caught_by_the_database_and_flagged(reader, schema, tmp_path):
    real = Guardrail(schema, reader, audit=AuditLog(tmp_path / "g.jsonl"))
    gen = StubGenerator(reader, "SELECT email FROM customers LIMIT 5")
    pipe = QueryPipeline(gen, StubGuardrail(reader, real), reader, audit=AuditLog(tmp_path / "query.jsonl"))
    r = pipe.run("emails please")
    assert r.outcome == "execution_error" and r.error.kind == "permission_denied"
    assert r.error.security_signal and r.rows == [] and gen.repairs == 0
    assert AuditLog(tmp_path / "query.jsonl").read()[0]["security_signal"] is True


def test_pipeline_refuses_a_privileged_engine(engine, reader, schema, builder, tmp_path):
    fake = FakeLLM(lambda p, s, u: reply(COUNT))
    with pytest.raises(SandboxMisconfigured):
        QueryPipeline(SQLGenerator(fake, builder, reader, schema),
                      Guardrail(schema, reader, audit=AuditLog(tmp_path / "g.jsonl")), engine)  # owner as reader
    with pytest.raises(SandboxMisconfigured):
        QueryPipeline(SQLGenerator(fake, builder, engine, schema),                       # owner in generator
                      Guardrail(schema, reader, audit=AuditLog(tmp_path / "g.jsonl")), reader)
