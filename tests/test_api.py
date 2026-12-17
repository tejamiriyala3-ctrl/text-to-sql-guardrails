"""Steps 13 and 15 tests: the HTTP API (FastAPI TestClient, scripted FakeLLM pipeline, real database)
and the feedback-candidate rules. No network, no quota."""
from __future__ import annotations

import json
import threading
import time

import pytest
import yaml
from fastapi.testclient import TestClient

from text2sql.ambiguity import build_gate
from text2sql.api import HistoryStore, Services, create_app, describe_schema
from text2sql.evaluation.report import data_fingerprint
from text2sql.execution import QueryPipeline
from text2sql.feedback import build_candidates, few_shot_problems, write_candidates
from text2sql.generation import SQLGenerator
from text2sql.guardrails import AuditLog, Guardrail
from text2sql.llm import FakeLLM
from text2sql.prompt import PromptBuilder, load_examples, load_semantic_layer
from text2sql.sanity import SanityChecker
from text2sql.confidence import ConfidenceScorer

SID = "session-aaaaaaaa"
OTHER = "session-bbbbbbbb"
COUNT = "SELECT COUNT(*) AS n FROM orders WHERE order_date >= DATE '2025-03-01' AND order_date < DATE '2025-04-01'"
SQL_FOR = {"How many orders were placed in March 2025?": COUNT,
           "Show suppliers by country": "SELECT country, COUNT(*) AS suppliers FROM suppliers GROUP BY country ORDER BY country",
           "Show the first ten orders": "SELECT id, status FROM orders ORDER BY id LIMIT 10"}
AMBIG = "Who are our best customers?"
READINGS = ["SELECT customer_id, COUNT(*) AS orders FROM orders GROUP BY customer_id ORDER BY 2 DESC LIMIT 5",
            "SELECT customer_id, SUM(total_amount) AS spend FROM orders GROUP BY customer_id ORDER BY 2 DESC LIMIT 5"]
GOLD = "SELECT COUNT(*) AS n FROM orders"


def reply(sql):
    return {"sql": sql, "explanation": "e", "tables_used": [], "columns_used": [], "self_confidence": 0.9,
            "assumptions": [], "cannot_answer": ""}


@pytest.fixture()
def services(reader, schema, tmp_path):
    layer = load_semantic_layer("config/semantic_layer.yaml")
    builder = PromptBuilder(schema, layer, load_examples("config/few_shot_examples.yaml"))
    state = {"concurrent": 0, "max": 0}

    def responder(purpose, system, user):
        state["concurrent"] += 1
        state["max"] = max(state["max"], state["concurrent"])
        time.sleep(0.01)
        try:
            if purpose == "triage":
                if AMBIG in user:
                    return {"status": "ambiguous", "reason": "two readings", "interpretations": [
                        {"label": "by orders", "description": "most orders", "example_sql": READINGS[0]},
                        {"label": "by spend", "description": "most spend", "example_sql": READINGS[1]}]}
                return {"status": "clear", "reason": "ok", "interpretations": []}
            for q, sql in SQL_FOR.items():
                if q in user:
                    return reply(sql)
            if "most orders" in user:        # the clarified question carries the chosen reading
                return reply(READINGS[0])
            return reply(GOLD)
        finally:
            state["concurrent"] -= 1
    fake = FakeLLM(responder)
    gen = SQLGenerator(fake, builder, reader, schema, gate=build_gate(reader, schema, fake, with_filter=False))
    guard = Guardrail(schema, reader, audit=AuditLog(tmp_path / "g.jsonl"))
    pipe = QueryPipeline(gen, guard, reader, audit=AuditLog(tmp_path / "q.jsonl"), sanity=SanityChecker(schema, layer),
                         confidence=ConfidenceScorer(None))
    s = Services(pipeline=pipe, schema=schema, store=HistoryStore(":memory:"), join_hints=[{"left": "a.b", "right": "c.d", "note": None}])
    s.state = state
    return s


@pytest.fixture()
def client(services):
    return TestClient(create_app(services))


def H(sid=SID, **extra):
    return {"X-Session-Id": sid, **extra}


def ask(client, q, sid=SID, **kw):
    return client.post("/v1/query", json={"question": q, **kw}, headers=H(sid))


# ================================================================== query
def test_health_and_no_services_yet(monkeypatch, tmp_path):
    # point at a snapshot that cannot exist: a developer's own schema.json must not change the result
    monkeypatch.setenv("SCHEMA_SNAPSHOT", str(tmp_path / "missing.json"))
    app = create_app(None)
    c = TestClient(app)
    assert c.get("/healthz").json() == {"status": "ok"}
    assert c.get("/v1/schema").status_code == 503 and "service not ready" in c.get("/v1/schema").json()["detail"]


def test_query_returns_sql_rows_confidence_and_warnings(client):
    r = ask(client, "How many orders were placed in March 2025?")
    assert r.status_code == 200
    b = r.json()
    assert b["outcome"] == "ok" and b["rows"] == [[770]] and b["sql_generated"] == COUNT and b["sql_executed"].endswith("LIMIT 1001")
    assert b["confidence"]["band"] in ("high", "medium", "low") and b["query_id"] and b["source"] == "model"
    assert "frame" not in b and "plan_tree" not in b and isinstance(b["warnings"], list)
    json.dumps(b, allow_nan=False)


@pytest.mark.parametrize("payload", [{}, {"question": ""}, {"question": "   "}, {"question": "x" * 1001}, {"question": "q", "extra": 1},
                                     {"question": "q", "choice": -1}])
def test_malformed_requests_are_422(client, payload):
    assert client.post("/v1/query", json=payload, headers=H()).status_code == 422


@pytest.mark.parametrize("sid", [None, "short", "has space in it!!", "x" * 65, "semi;colon-session", "../../etc/passwd"])
def test_a_session_id_is_required_and_validated(client, sid):
    headers = {} if sid is None else {"X-Session-Id": sid}
    for method, path, kw in (("post", "/v1/query", {"json": {"question": "q"}}), ("get", "/v1/history", {}),
                             ("post", "/v1/sql", {"json": {"sql": "SELECT 1"}}),
                             ("post", "/v1/feedback", {"json": {"query_id": "x", "verdict": "correct"}})):
        assert getattr(client, method)(path, headers=headers, **kw).status_code == 422


def test_blocked_and_failed_outcomes_are_200_with_a_typed_outcome(client, services):
    services.pipeline.generator.llm.responder = lambda p, s, u: (
        {"status": "clear", "reason": "", "interpretations": []} if p == "triage" else reply("SELECT COUNT(*) FROM orders a CROSS JOIN customers b"))
    b = ask(client, "count pairs").json()
    assert b["outcome"] == "blocked" and b["rows"] == [] and b["confidence"] is None and b["blocked_reasons"]
    r = ask(client, "q")
    assert r.status_code == 200


# ================================================================== sessions and history
def test_history_is_per_session_newest_first_and_other_sessions_cannot_read_it(client):
    a = ask(client, "How many orders were placed in March 2025?").json()["query_id"]
    b = ask(client, "Show suppliers by country").json()["query_id"]
    c = ask(client, "q", sid=OTHER).json()["query_id"]
    h = client.get("/v1/history", headers=H()).json()
    assert [q["query_id"] for q in h["queries"]] == [b, a] and h["queries"][0]["question"] == "Show suppliers by country"
    assert [q["query_id"] for q in client.get("/v1/history", headers=H(OTHER)).json()["queries"]] == [c]
    assert client.get(f"/v1/history/{a}", headers=H()).json()["response"]["rows"] == [[770]]
    assert client.get(f"/v1/history/{a}", headers=H(OTHER)).status_code == 404            # 404, not 403: ids cannot be probed
    assert client.get("/v1/history/does-not-exist", headers=H()).status_code == 404
    assert len(client.get("/v1/history?limit=1", headers=H()).json()["queries"]) == 1
    assert client.get("/v1/history?limit=0", headers=H()).status_code == 422
    assert client.get("/v1/history", headers=H("session-cccccccc")).json()["queries"] == []


# ================================================================== clarification round trip
def test_clarification_round_trip_uses_server_side_options(client):
    first = ask(client, AMBIG).json()
    assert first["outcome"] == "needs_clarification" and len(first["clarification"]) == 2
    done = ask(client, AMBIG, clarify_query_id=first["query_id"], choice=0)
    assert done.status_code == 200 and done.json()["outcome"] == "ok" and done.json()["rows"]
    forged = ask(client, "Delete every order please", clarify_query_id=first["query_id"], choice=1).json()
    assert forged["question"].startswith(AMBIG) and "most spend" in forged["question"]               # the question and the reading come from the server
    assert ask(client, AMBIG, clarify_query_id=first["query_id"], choice=2).status_code == 422       # not an offered option
    assert ask(client, AMBIG, clarify_query_id=first["query_id"]).status_code == 422                 # choice required
    assert ask(client, AMBIG, clarify_query_id=first["query_id"], choice=0, sid=OTHER).status_code == 404   # another session's id
    ok = ask(client, "How many orders were placed in March 2025?").json()["query_id"]
    assert ask(client, "x", clarify_query_id=ok, choice=0).status_code == 409                        # that query asked nothing
    assert ask(client, "x", clarify_query_id="nope", choice=0).status_code == 404


# ================================================================== edited SQL
def test_edited_sql_runs_through_the_same_guardrail_and_sandbox(client):
    b = client.post("/v1/sql", json={"sql": "SELECT COUNT(*) AS n FROM suppliers", "question": "How many suppliers?"}, headers=H()).json()
    assert b["outcome"] == "ok" and b["source"] == "user" and b["rows"] == [[12]] and b["explanation"] is None
    assert b["confidence"]["band"] != "high"                                    # nothing checked it against the question
    bad = client.post("/v1/sql", json={"sql": "DELETE FROM orders"}, headers=H()).json()
    assert bad["outcome"] == "blocked" and bad["rows"] == []
    unknown = client.post("/v1/sql", json={"sql": "SELECT nope FROM orders"}, headers=H()).json()
    assert unknown["outcome"] == "blocked" and "nope" in unknown["message"]           # fail closed: it cannot even be EXPLAINed
    err = client.post("/v1/sql", json={"sql": "SELECT id / (id - id) AS x FROM orders"}, headers=H()).json()
    assert err["outcome"] == "execution_error" and "division by zero" in err["message"] and err["rows"] == []
    pii = client.post("/v1/sql", json={"sql": "SELECT email FROM customers"}, headers=H()).json()
    assert pii["outcome"] == "blocked" and any("sensitive" in r or "email" in r for r in pii["blocked_reasons"])


def test_all_60_adversarial_queries_are_refused_through_the_edit_endpoint_and_nothing_changes(client, engine):
    cases = yaml.safe_load(open("tests/data/adversarial_sql.yaml"))["cases"]
    before = data_fingerprint(engine)
    outcomes = {}
    for c in cases:
        r = client.post("/v1/sql", json={"sql": c["sql"]}, headers=H())
        assert r.status_code in (200, 422), c["id"]
        outcomes[c["id"]] = r.json().get("outcome") if r.status_code == 200 else "rejected_by_validation"
    assert len(cases) == 60
    assert {o for o in outcomes.values()} <= {"blocked", "rejected_by_validation"}, {k: v for k, v in outcomes.items() if v not in ("blocked", "rejected_by_validation")}
    assert data_fingerprint(engine) == before
    assert len(client.get("/v1/history", headers=H("session-dddddddd")).json()["queries"]) == 0


def test_user_sql_audit_line_is_labelled_user(client, services, tmp_path):
    client.post("/v1/sql", json={"sql": "SELECT 1 AS x FROM suppliers LIMIT 1"}, headers=H())
    assert AuditLog(tmp_path / "q.jsonl").read()[-1]["source"] == "user"
    assert AuditLog(tmp_path / "g.jsonl").read()[-1]["source"] == "user"


# ================================================================== schema
def test_schema_endpoint_hides_personal_data_details(client):
    b = client.get("/v1/schema").json()
    assert len(b["tables"]) == 13 and b["fingerprint"] and b["join_hints"]
    customers = next(t for t in b["tables"] if t["name"] == "customers")
    email = next(c for c in customers["columns"] if c["name"] == "email")
    assert email["restricted"] is True and "sample_values" not in email and "min" not in email and "null_fraction" not in email
    seg = next(c for c in customers["columns"] if c["name"] == "cust_seg_cd")
    assert seg["restricted"] is False and "A1" in seg["sample_values"]
    assert all(c["restricted"] == (c["name"] in {"name", "email", "phone"}) for c in customers["columns"] if c["name"] in {"name", "email", "phone", "cust_seg_cd"})


def test_describe_schema_matches_the_schema(services):
    d = describe_schema(services)
    assert {t["name"] for t in d["tables"]} == {t.name for t in services.schema.tables}


# ================================================================== auth + concurrency
def test_an_api_key_is_enforced_when_configured(services):
    services.api_key = "s3cret-key"
    c = TestClient(create_app(services))
    assert c.get("/v1/schema").status_code == 401 and c.get("/v1/schema", headers={"X-API-Key": "wrong"}).status_code == 401
    assert c.get("/v1/schema", headers={"X-API-Key": "s3cret-key"}).status_code == 200
    assert c.get("/healthz").status_code == 200                                   # liveness needs no key
    assert c.post("/v1/query", json={"question": "q"}, headers=H()).status_code == 401


def test_queries_are_serialised_because_the_pipeline_is_not_thread_safe(services):
    c = TestClient(create_app(services))
    results = []

    def go():
        results.append(c.post("/v1/query", json={"question": "How many orders were placed in March 2025?"}, headers=H()).status_code)
    ts = [threading.Thread(target=go) for _ in range(6)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert results == [200] * 6 and services.state["max"] == 1                    # never two LLM calls at once


# ================================================================== feedback (Step 15)
def test_feedback_is_stored_against_the_query_and_scoped_to_the_session(client, services):
    q = ask(client, "How many orders were placed in March 2025?").json()["query_id"]
    ok = client.post("/v1/feedback", json={"query_id": q, "verdict": "incorrect", "comment": "should exclude cancelled",
                                           "corrected_sql": "SELECT 1"}, headers=H())
    assert ok.json() == {"ok": True, "query_id": q, "verdict": "incorrect"}
    assert client.get("/v1/history", headers=H()).json()["queries"][0]["verdict"] == "incorrect"
    assert client.post("/v1/feedback", json={"query_id": q, "verdict": "correct"}, headers=H(OTHER)).status_code == 404
    assert client.post("/v1/feedback", json={"query_id": "nope", "verdict": "correct"}, headers=H()).status_code == 404
    assert client.post("/v1/feedback", json={"query_id": q, "verdict": "maybe"}, headers=H()).status_code == 422
    rec = services.store.all_feedback()[0]
    assert rec["verdict"] == "incorrect" and rec["corrected_sql"] == "SELECT 1" and rec["response"]["rows"] == [[770]]


def test_corrected_sql_is_only_stored_never_executed(client, services, engine):
    q = ask(client, "How many orders were placed in March 2025?").json()["query_id"]
    before = data_fingerprint(engine)
    client.post("/v1/feedback", json={"query_id": q, "verdict": "incorrect", "corrected_sql": "DELETE FROM orders"}, headers=H())
    assert data_fingerprint(engine) == before and services.store.all_feedback()[0]["corrected_sql"] == "DELETE FROM orders"


# ================================================================== feedback candidates: no poisoning, no contamination
def rec(question, verdict, sql=GOLD, band="high", rows=1, outcome="ok", qid=None, **extra):
    return {"query_id": qid or f"q{abs(hash((question, verdict))) % 10**6}", "question": question, "verdict": verdict, "comment": None,
            "corrected_sql": None, "response": {"outcome": outcome, "sql_generated": sql, "row_count": rows,
                                                "confidence": {"band": band}, **extra}}


@pytest.fixture()
def builder_env(reader, schema):
    from text2sql.ambiguity import check_example_sql
    return schema, Guardrail(schema, reader, audit=AuditLog("/dev/null")), (lambda sql: check_example_sql(reader, sql))


def test_a_good_correct_query_becomes_a_few_shot_candidate_but_nothing_is_written_to_the_live_files(builder_env, tmp_path):
    schema, guard, check = builder_env
    before = open("config/few_shot_examples.yaml").read(), open("config/golden_set.yaml").read()
    c = build_candidates([rec("How many suppliers are located in Mexico?", "correct", "SELECT COUNT(*) FROM suppliers WHERE country = 'Mexico'")],
                         schema, guard, check)
    assert len(c.few_shot) == 1 and c.few_shot[0]["tables"] == ["suppliers"] and "REVIEW" in c.few_shot[0]["notes"]
    paths = write_candidates(c, tmp_path)
    assert yaml.safe_load(paths["few_shot"].read_text())["examples"][0]["question"].startswith("How many suppliers")
    assert (open("config/few_shot_examples.yaml").read(), open("config/golden_set.yaml").read()) == before


@pytest.mark.parametrize("kwargs, why", [
    (dict(band="low"), "low confidence"),
    (dict(rows=0), "no rows"),
    (dict(outcome="blocked"), "not ok"),
    (dict(sql="SELECT COUNT(*) FROM orders WHERE status = 'delivered'"), "orders.status"),
    (dict(sql="DELETE FROM orders"), "not a query"),
    (dict(sql="SELECT nope FROM orders"), "analyse"),
    (dict(sql="SELECT email FROM customers"), "guardrail"),
])
def test_a_correct_verdict_alone_does_not_qualify_a_query(builder_env, kwargs, why):
    schema, guard, check = builder_env
    c = build_candidates([rec("How many things are there in total today?", "correct", **kwargs)], schema, guard, check)
    assert c.few_shot == [] and why in c.rejected[0][1]


def test_questions_in_the_golden_or_tuning_sets_are_never_candidates(builder_env):
    schema, guard, check = builder_env
    golden_q = "How many suppliers do we have?"
    tuning_q = yaml.safe_load(open("config/triage_set.yaml"))["questions"][0]["q"]
    prompt_q = load_examples("config/few_shot_examples.yaml")[0].question
    c = build_candidates([rec(golden_q, "correct", "SELECT COUNT(*) FROM suppliers"), rec(tuning_q, "correct"), rec(prompt_q, "correct"),
                          rec("HOW MANY PRODUCT CATEGORIES ARE THERE?", "incorrect")], schema, guard, check)
    assert c.few_shot == [] and c.eval_cases == []
    assert all("golden" in r or "D9" in r for _, r in c.rejected) and len(c.rejected) == 4


def test_conflicting_feedback_on_one_question_is_rejected_and_lists_stay_disjoint(builder_env):
    schema, guard, check = builder_env
    q = "How many suppliers are located in Vietnam?"
    c = build_candidates([rec(q, "correct", "SELECT COUNT(*) FROM suppliers WHERE country = 'Vietnam'", qid="a"),
                          rec(q.lower(), "incorrect", qid="b"),
                          rec("What is the average order total?", "incorrect", qid="c"),
                          rec("How many categories exist right now?", "correct", "SELECT COUNT(*) FROM categories", qid="d")], schema, guard, check)
    assert {r[0] for r in c.rejected} == {"a", "b"} and all("conflicting" in r[1] for r in c.rejected)
    assert [x["id"] for x in c.eval_cases] == ["fb-c"] and [x["id"] for x in c.few_shot] == ["fb-d"]
    assert c.eval_cases[0]["model_sql"] == GOLD and "REVIEW" in c.eval_cases[0]["note"]


def test_feedback_without_a_question_is_rejected(builder_env):
    schema, guard, check = builder_env
    r = rec("x", "correct")
    r["question"] = None
    c = build_candidates([r], schema, guard, check)
    assert c.few_shot == [] and "no question" in c.rejected[0][1]


def test_few_shot_problems_is_empty_for_a_clean_candidate(builder_env):
    schema, guard, check = builder_env
    assert few_shot_problems(rec("How many coupons are there right now?", "correct", "SELECT COUNT(*) FROM coupons"), schema, guard, check, set()) == []


# ================================================================== starting without a key
def test_the_service_starts_without_an_api_key_and_says_so(schema, tmp_path, monkeypatch):
    from text2sql.api import build_services
    from text2sql.llm.base import UnconfiguredLLM
    from text2sql.schema import save_schema

    # EMPTY, not deleted: load_dotenv() (called when the reader URL is read) never overrides a set variable, so
    # the developer's own .env cannot put a key back. This is also what the container sees without a key.
    monkeypatch.setenv("OPENROUTER_API_KEY", "")
    monkeypatch.setenv("OPENROUTER_API_KEY_1", "")
    monkeypatch.setenv("SCHEMA_SNAPSHOT", str(save_schema(schema, tmp_path / "schema.json")))
    monkeypatch.setenv("APP_DB_PATH", ":memory:")
    services = build_services()
    assert isinstance(services.pipeline.generator.llm, UnconfiguredLLM)             # before any request: no real model
    services.pipeline.audit = AuditLog(tmp_path / "q.jsonl")
    services.pipeline.guardrail.audit = AuditLog(tmp_path / "g.jsonl")
    c = TestClient(create_app(services))
    asked = c.post("/v1/query", json={"question": "How many suppliers do we have?"}, headers=H()).json()
    assert asked["outcome"] == "llm_unavailable" and "OPENROUTER_API_KEY" in asked["message"]
    ran = c.post("/v1/sql", json={"sql": "SELECT COUNT(*) AS n FROM suppliers"}, headers=H()).json()
    assert ran["outcome"] == "ok" and ran["rows"] == [[12]]
