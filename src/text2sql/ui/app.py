"""The Streamlit interface (Step 14). Run:  streamlit run src/text2sql/ui/app.py

Everything goes through the HTTP API. The sidebar holds this session's history and the schema; the
page shows the confidence FIRST (it is the thing a person should read before the number), then the
SQL (editable), the results, the evidence behind the confidence, and a way to mark it right or wrong.
"""
from __future__ import annotations

import hmac
import os
import time
import uuid

import streamlit as st

from text2sql.ui import client as api_mod
from text2sql.ui.format import band_label, history_label, results_frame, shown_sql, signal_rows

st.set_page_config(page_title="Text to SQL, with guardrails", layout="wide")


def require_password() -> None:
    """A shared password (APP_PASSWORD) for a public deployment: without it anyone with the link could
    spend the LLM quota. No password set (local use) means no gate. Stops the page until it matches."""
    wanted = os.environ.get("APP_PASSWORD")
    if not wanted or st.session_state.get("authed"):
        return
    st.title("Ask the shop database")
    given = st.text_input("Password", type="password", key="password")
    if st.button("Enter", key="enter") or given:       # pressing Return in the box submits too
        if hmac.compare_digest(given.encode(), wanted.encode()):
            st.session_state.authed = True
            st.rerun()
        time.sleep(1)                       # slows guessing from one browser tab
        st.error("Wrong password.")
    st.stop()


require_password()

if "session_id" not in st.session_state:
    st.session_state.session_id = "ui-" + uuid.uuid4().hex[:16]
    st.session_state.current = None
    st.session_state.notice = None
api = api_mod.get_client(st.session_state.session_id)


def call(fn, *args, **kwargs):
    """Run an API call; show a readable error instead of a stack trace."""
    try:
        return fn(*args, **kwargs)
    except api_mod.ApiError as exc:
        st.session_state.notice = ("error", f"The API said: {exc.detail}" if exc.status else str(exc.detail))
        return None


# ------------------------------------------------------------------ sidebar
with st.sidebar:
    st.subheader("History (this session)")
    items = call(api.history) or []
    if not items:
        st.caption("Nothing asked yet.")
    for it in items:
        if st.button(history_label(it), key=f"hist-{it['query_id']}", width="stretch"):
            full = call(api.history_item, it["query_id"])
            if full:
                st.session_state.current = {**full["response"], "query_id": it["query_id"]}
    with st.expander("Schema"):
        sch = call(api.schema)
        for t in (sch or {}).get("tables", []):
            st.markdown(f"**{t['name']}**  ({t['row_estimate'] or '?'} rows)")
            st.caption(", ".join(f"{c['name']}{' (restricted)' if c['restricted'] else ''}" for c in t["columns"]))

st.title("Ask the shop database")
st.caption("Questions become SQL; every query passes a guardrail and runs in a read-only sandbox. "
           "Read the confidence before trusting a number.")

question = st.text_input("Your question", key="question", placeholder="How many orders were placed in March 2025?")
if st.button("Ask", key="ask", type="primary") and question.strip():
    res = call(api.query, question.strip())
    if res:
        st.session_state.current = res
        st.session_state.notice = None
        st.rerun()

notice = st.session_state.get("notice")
if notice:
    getattr(st, notice[0])(notice[1])

cur = st.session_state.current
if cur:
    outcome = cur["outcome"]
    conf = cur.get("confidence")
    if conf:
        label, kind = band_label(conf["band"])
        getattr(st, kind)(f"**{label}**  \n{conf['reason']}")

    if outcome == "needs_clarification":
        st.info(cur["message"])
        options = cur.get("clarification", [])
        pick = st.radio("Which do you mean?", range(len(options)), key="clarify-pick",
                        format_func=lambda i: f"{options[i]['label']}: {options[i]['description']}")
        if st.button("Use this meaning", key="clarify-go"):
            res = call(api.clarify, cur["question"], cur["query_id"], pick)
            if res:
                st.session_state.current = res
                st.rerun()
    elif outcome != "ok":
        (st.error if outcome in ("blocked", "execution_error", "internal_error", "generation_failed") else st.warning)(
            f"{outcome.replace('_', ' ').capitalize()}: {cur['message']}")
        for reason in cur.get("blocked_reasons", []):
            st.caption(f"guardrail: {reason}")

    sql = shown_sql(cur)
    if sql:
        left, right = st.columns([3, 2])
        with left:
            st.markdown("**SQL**" + ("  (edited by you)" if cur.get("source") == "user" else "  (written by the model)"))
            st.code(sql, language="sql")
            if cur.get("sql_executed") and cur["sql_executed"] != sql:
                with st.expander("The SQL that actually ran (after the guardrail's rewrite)"):
                    st.code(cur["sql_executed"], language="sql")
            with st.expander("Edit the SQL and run it again"):
                edited = st.text_area("SQL", value=sql, key="edited-sql", height=140)
                st.caption("Edited SQL goes through the same guardrail and read-only sandbox. It is never rated high-confidence, "
                           "because nothing checks it against your question.")
                if st.button("Run edited SQL", key="run-edited"):
                    res = call(api.run_sql, edited, cur.get("question"))
                    if res:
                        st.session_state.current = res
                        st.rerun()
        with right:
            if cur.get("explanation"):
                st.markdown("**What it does**")
                st.write(cur["explanation"])
            for a in cur.get("assumptions", []):
                st.caption(f"assumption: {a}")

    if outcome == "ok":
        df = results_frame(cur)
        st.markdown(f"**Results**  ({cur['row_count']} row{'s' if cur['row_count'] != 1 else ''}"
                    f"{', truncated at ' + str(cur['row_cap']) if cur.get('truncated') else ''})")
        st.dataframe(df, width="stretch")        # click a column header to sort

    for w in cur.get("warnings", []):
        st.warning(w)

    if conf:
        with st.expander("Why this confidence? (evidence behind each signal)"):
            st.dataframe(signal_rows(conf), width="stretch", hide_index=True)
            if conf.get("self_confidence") is not None:
                st.caption(f"The model's own self-estimate ({conf['self_confidence']}) is shown for interest only; it is never used.")
    ag = cur.get("agreement")
    if ag and ag["status"] not in ("skipped",):
        with st.expander(f"A second, independent query: {ag['status']}"):
            if ag.get("description") or ag.get("reason"):
                st.write(ag.get("description") or ag.get("reason"))
            if ag.get("alt_sql"):
                st.code(ag["alt_sql"], language="sql")
            if ag.get("alt_rows"):
                st.caption("Its result:")
                st.dataframe(ag["alt_rows"], width="stretch")
    ver = cur.get("verification")
    if ver and ver.get("back_translation"):
        with st.expander("What the SQL says it answers (blind back-translation)"):
            st.write(ver["back_translation"]["question"])
            st.caption(f"{ver['status']}: {ver['reason']}")
    if cur.get("plan_text"):
        with st.expander("Query plan (estimate)"):
            st.code(cur["plan_text"])

    if outcome == "ok" and cur.get("query_id"):
        st.divider()
        st.markdown("**Was this right?**")
        comment = st.text_input("Optional comment", key="fb-comment")
        c1, c2, _ = st.columns([1, 1, 6])
        for col, verdict, label in ((c1, "correct", "Correct"), (c2, "incorrect", "Incorrect")):
            if col.button(label, key=f"fb-{verdict}"):
                if call(api.feedback, cur["query_id"], verdict, comment):
                    st.session_state.notice = ("success", "Thanks: recorded. Reviewed feedback becomes test cases and examples.")
                    st.rerun()
