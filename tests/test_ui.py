"""Step 14 tests: presentation helpers, the Streamlit app under Streamlit's own app-testing harness
(talking to the real FastAPI app through a TestClient), and a headless launch. No network, no quota."""
from __future__ import annotations

import socket
from pathlib import Path
import subprocess
import sys
import time

import httpx
import pytest
from fastapi.testclient import TestClient
from streamlit.testing.v1 import AppTest

from tests.test_api import AMBIG, COUNT, services  # noqa: F401  (the fixture builds a FakeLLM-backed API)
from text2sql.api import create_app
from text2sql.ui import client as ui_client
from text2sql.ui.format import band_label, history_label, results_frame, shown_sql, signal_rows, unique_names

APP = str(Path(__file__).resolve().parent.parent / "src" / "text2sql" / "ui" / "app.py")
Q = "How many orders were placed in March 2025?"


# ================================================================== helpers
def test_band_labels_and_unknown_band():
    assert band_label("high") == ("HIGH confidence", "success")
    assert band_label("low")[1] == "error" and band_label("medium")[1] == "warning"
    assert band_label(None)[1] == "warning" and band_label("weird")[0].startswith("Confidence could not")


def test_signal_rows_use_plain_language():
    rows = signal_rows({"signals": [{"signal": "verification", "vote": "strong_support", "detail": "d"},
                                    {"signal": "agreement", "vote": "missing", "detail": ""}]})
    assert rows[0] == {"signal": "SQL answers the question (back-translation)", "evidence": "supports", "detail": "d"}
    assert rows[1]["evidence"] == "missing (could not be checked)" and signal_rows(None) == []


def test_duplicate_column_names_are_made_unique_for_the_table():
    assert unique_names(["id", "id", "name", "id"]) == ["id", "id_2", "name", "id_3"]
    df = results_frame({"columns": [{"name": "id"}, {"name": "id"}], "rows": [[1, 2], [3, 4]]})
    assert list(df.columns) == ["id", "id_2"] and df.shape == (2, 2)
    assert results_frame({"columns": [], "rows": []}).shape == (0, 0)


def test_history_label_and_shown_sql():
    assert history_label({"question": "x" * 80, "verdict": "correct", "confidence_band": "high"}).startswith("[+] " + "x" * 48 + "...")
    assert "(edited SQL)" in history_label({"question": None, "outcome": "ok"})
    assert shown_sql({"sql_generated": "A", "sql_executed": "B"}) == "A" and shown_sql({"sql_executed": "B"}) == "B" and shown_sql({}) == ""


# ================================================================== the app
@pytest.fixture()
def at(services, monkeypatch):  # noqa: F811
    monkeypatch.setattr(ui_client, "OVERRIDE", TestClient(create_app(services)))
    monkeypatch.delenv("TEXT2SQL_API_KEY", raising=False)
    app = AppTest.from_file(APP, default_timeout=30)
    app.services = services
    return app.run()


def ask(at, text=Q):
    at.text_input(key="question").set_value(text)
    at.button(key="ask").click()
    return at.run()


def test_first_render_is_empty_and_error_free(at):
    assert not at.exception and at.title[0].value == "Ask the shop database"
    assert any("Nothing asked yet" in c.value for c in at.sidebar.caption)
    assert at.button(key="ask") is not None and not at.dataframe


def test_asking_shows_confidence_first_then_sql_results_and_evidence(at):
    at = ask(at)
    assert not at.exception
    banner = [e for e in (*at.success, *at.warning, *at.error) if "confidence" in e.value.lower()]
    assert banner and "Confidence" in banner[0].value or "confidence" in banner[0].value
    assert any(COUNT in c.value for c in at.code)                                       # the SQL, syntax-highlighted block
    assert any(df.value.shape == (1, 1) for df in at.dataframe)                          # the results table
    assert any("Why this confidence" in e.label for e in at.expander)
    assert any("written by the model" in m.value for m in at.markdown)
    assert any("March 2025" in b.label for b in at.sidebar.button)                       # the history entry


def test_edited_sql_is_run_through_the_guardrail_and_marked_as_edited(at):
    at = ask(at)
    at.text_area(key="edited-sql").set_value("SELECT COUNT(*) AS n FROM suppliers")
    at.button(key="run-edited").click()
    at = at.run()
    assert not at.exception and any("edited by you" in m.value for m in at.markdown)
    assert any(df.value.iloc[0, 0] == 12 for df in at.dataframe)
    banner = [e for e in at.success if "HIGH" in e.value]
    assert not banner                                                                  # edited SQL is never high confidence


def test_a_dangerous_edit_is_blocked_and_shown_as_an_error(at):
    at = ask(at)
    at.text_area(key="edited-sql").set_value("DELETE FROM orders")
    at.button(key="run-edited").click()
    at = at.run()
    assert not at.exception and any("Blocked" in e.value for e in at.error)
    assert any("structure" in c.value or "DELETE" in c.value for c in at.caption)


def test_duplicate_column_names_render(at):
    at = ask(at)
    at.text_area(key="edited-sql").set_value("SELECT a.id, b.id FROM orders a JOIN orders b ON a.id = b.id ORDER BY a.id LIMIT 3")
    at.button(key="run-edited").click()
    at = at.run()
    assert not at.exception
    df = next(d.value for d in at.dataframe if d.value.shape == (3, 2))
    assert list(df.columns) == ["id", "id_2"]


def test_clarification_flow(at):
    at = ask(at, AMBIG)
    assert not at.exception and at.radio(key="clarify-pick") is not None and not at.dataframe
    at.button(key="clarify-go").click()
    at = at.run()
    assert not at.exception and any(d.value.shape[0] >= 1 for d in at.dataframe)


def test_feedback_is_recorded_through_the_api(at):
    at = ask(at)
    at.text_input(key="fb-comment").set_value("looks right")
    at.button(key="fb-correct").click()
    at = at.run()
    assert not at.exception and any("recorded" in s.value for s in at.success)
    rec = at.services.store.all_feedback()[0]
    assert rec["verdict"] == "correct" and rec["comment"] == "looks right"


def test_history_entries_reload_a_past_answer(at):
    at = ask(at)
    at = ask(at, "Show suppliers by country")
    labels = [b.label for b in at.sidebar.button if b.key and b.key.startswith("hist-")]
    assert len(labels) == 2 and "suppliers" in labels[0]                               # newest first
    first = next(b for b in at.sidebar.button if b.key and b.key.startswith("hist-") and "March 2025" in b.label)
    first.click()
    at = at.run()
    assert not at.exception and any(COUNT in c.value for c in at.code)


def test_an_unreachable_api_is_a_message_not_a_stack_trace(monkeypatch):
    class Down:
        def get(self, *a, **k):
            raise httpx.ConnectError("connection refused")
        post = get
    monkeypatch.setattr(ui_client, "OVERRIDE", Down())
    at = AppTest.from_file(APP, default_timeout=30).run()
    assert not at.exception                                                            # the page still renders
    at.text_input(key="question").set_value(Q)
    at.button(key="ask").click()
    at = at.run()
    assert not at.exception and any("cannot reach the API" in e.value for e in at.error)


def test_an_api_error_detail_is_shown(monkeypatch, services):  # noqa: F811
    services.api_key = "k"
    monkeypatch.setattr(ui_client, "OVERRIDE", TestClient(create_app(services)))
    monkeypatch.delenv("TEXT2SQL_API_KEY", raising=False)
    at = AppTest.from_file(APP, default_timeout=30).run()
    assert any("missing or wrong X-API-Key" in e.value for e in at.error)              # 401 surfaced readably


def test_the_app_launches_headless_and_reports_healthy():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    proc = subprocess.Popen([sys.executable, "-m", "streamlit", "run", APP, "--server.headless", "true", "--server.port", str(port),
                             "--server.address", "127.0.0.1", "--browser.gatherUsageStats", "false"],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        ok = False
        for _ in range(60):
            try:
                if httpx.get(f"http://127.0.0.1:{port}/_stcore/health", timeout=1).text.strip() == "ok":
                    ok = True
                    break
            except httpx.HTTPError:
                time.sleep(0.5)
        assert ok
    finally:
        proc.terminate()
        proc.wait(timeout=10)
