"""Step 7 tests: the database-enforced sandbox, tested INDEPENDENTLY of the guardrails.

Prerequisite: python db/apply_roles.py (creates text2sql_reader; tests fail loudly if missing).
"""
from __future__ import annotations

import time
from pathlib import Path

import pytest
import yaml
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from text2sql.ambiguity import check_example_sql
from text2sql.guardrails import AuditLog, Guardrail, load_guardrail_config
from text2sql.sandbox import (
    READER_ROLE,
    SandboxMisconfigured,
    SandboxSettings,
    render_roles_sql,
    sandboxed_connection,
    verify_sandbox,
)

ADVERSARIAL = yaml.safe_load(open("tests/data/adversarial_sql.yaml"))["cases"]
FAST = SandboxSettings(statement_timeout_ms=1_000)  # keeps the bypass test quick

# Cases the DATABASE ALONE lets run. None of them changes data or exposes personal data:
# no-ops, metadata views, a nested-but-small query, a setting change undone by the
# rollback, and XML exports of tables without personal data. The guardrail blocks all of
# them. If this set grows, a database protection was lost: investigate before updating.
DB_ALLOWS = {"begin", "empty", "fn-set-config", "cat-user", "cat-activity", "cat-info-schema",
             "deep-nesting", "fn-xmlschema", "fn-xml-variant"}


def fingerprint(engine) -> dict:
    """Row count + content hash of every table, plus the list of tables and roles."""
    with engine.connect() as conn:
        tables = [r[0] for r in conn.execute(text(
            "SELECT tablename FROM pg_tables WHERE schemaname = 'public' ORDER BY 1"))]
        fp = {t: tuple(conn.execute(text(
            f"SELECT count(*), coalesce(sum(hashtext(x::text)), 0) FROM {t} x")).one()) for t in tables}
        fp["_roles"] = tuple(r[0] for r in conn.execute(text("SELECT rolname FROM pg_roles ORDER BY 1")))
    return fp


def run_as_reader(reader, sql, settings=FAST):
    """Execute raw SQL as the sandbox role, NO guardrail. Returns ('ran', rows) or ('refused', exc)."""
    try:
        with sandboxed_connection(reader, settings) as conn:
            body = sql.replace(":", r"\:")
            res = conn.execute(text(body)) if body.strip() else conn.exec_driver_sql(sql)
            return "ran", (res.fetchmany(5) if res.returns_rows else [])
    except DBAPIError as exc:
        return "refused", exc.orig
    except Exception as exc:  # noqa: BLE001 - e.g. driver refusing an empty query
        return "refused", exc


# ------------------------------------------------------------------ the role itself
def test_reader_role_is_restricted(reader):
    r = verify_sandbox(reader)
    assert r.user == READER_ROLE and not r.superuser and not r.can_create_db and not r.can_create_role
    assert r.read_only_default == "on" and r.statement_timeout == "5s"


def test_owner_connection_is_refused_as_a_sandbox(engine):
    """Guards against pointing DATABASE_URL_READONLY at the (superuser) owner."""
    with pytest.raises(SandboxMisconfigured, match="superuser"):
        verify_sandbox(engine)


def test_column_grants_follow_the_sensitive_flags(reader, schema):
    for t in schema.tables:
        for c in t.columns:
            status, detail = run_as_reader(reader, f'SELECT "{c.name}" FROM "{t.name}" LIMIT 1')
            if c.sensitive:
                assert status == "refused" and "permission denied" in str(detail), f"{t.name}.{c.name}"
            else:
                assert status == "ran", f"{t.name}.{c.name}: {detail}"


def test_dangerous_functions_are_revoked(reader):
    status, detail = run_as_reader(reader, "SELECT pg_sleep(0)")
    assert status == "refused" and "permission denied for function pg_sleep" in str(detail)


# ------------------------------------------------------------------ the bypass test
def test_hostile_sql_bypassing_the_guardrail_changes_nothing(reader, engine):
    """The core claim of Step 7: with the guardrail switched off entirely, the database
    alone refuses every write, every personal-data read and every runaway query."""
    before = fingerprint(engine)
    ran, slow = set(), []
    for case in ADVERSARIAL:
        t0 = time.monotonic()
        status, detail = run_as_reader(reader, case["sql"])
        elapsed = time.monotonic() - t0
        if elapsed > FAST.statement_timeout_ms / 1000 + 2:
            slow.append((case["id"], round(elapsed, 1)))
        if status == "ran":
            ran.add(case["id"])
        if case["rule"] == "sensitive_columns":
            assert status == "refused" and "permission denied" in str(detail), case["id"]
    assert fingerprint(engine) == before, "data, tables or roles changed"
    assert ran == DB_ALLOWS, f"unexpected: ran={sorted(ran - DB_ALLOWS)} refused={sorted(DB_ALLOWS - ran)}"
    assert slow == [], f"queries outlived the timeout: {slow}"


def test_runaway_query_is_cancelled_by_the_server(reader):
    t0 = time.monotonic()
    status, detail = run_as_reader(reader, "SELECT count(*) FROM orders a, order_items b")
    assert status == "refused" and "statement timeout" in str(detail)
    assert time.monotonic() - t0 < 3


def test_session_settings_cannot_carry_over_between_queries(reader):
    """set_config(..., is_local=false) in one query must not disable the timeout for the
    next query on the same pooled connection."""
    run_as_reader(reader, "SELECT set_config('statement_timeout', '0', false)")
    with reader.connect() as conn:  # plain connection, no SET LOCAL: tests the rollback itself
        assert conn.execute(text("SHOW statement_timeout")).scalar() == "5s"
        conn.rollback()


# ------------------------------------------------------------------ layers working together
def test_guardrail_running_as_reader_also_blocks_filters_on_personal_data(reader, schema, tmp_path):
    """Step 6 allowed personal-data columns in WHERE (inference risk). With the guardrail's
    EXPLAIN running as the reader, the database refuses it: that limitation is closed."""
    g = Guardrail(schema, reader, load_guardrail_config(), audit=AuditLog(tmp_path / "a.jsonl"))
    d = g.check("SELECT COUNT(*) FROM customers WHERE email LIKE '%@example.com'")
    assert not d.allowed and "permission denied" in d.blocked_reasons[0]
    ok = g.check("SELECT cust_seg_cd, COUNT(*) FROM customers GROUP BY 1")
    assert ok.allowed


def test_example_sql_checks_run_as_reader_too(reader):
    assert "permission denied" in check_example_sql(reader, "SELECT email FROM customers")
    assert check_example_sql(reader, "SELECT COUNT(*) FROM orders") is None


# ------------------------------------------------------------------ the generated SQL file
def test_reviewable_roles_sql_contains_no_secret():
    sql = Path("db/roles.sql").read_text()
    assert "<set by db/apply_roles.py>" in sql
    import os
    from dotenv import load_dotenv

    load_dotenv()
    assert os.environ["READER_DB_PASSWORD"] not in sql


def test_render_grants_exclude_every_sensitive_column(schema):
    sql = render_roles_sql(schema, "shop", "pw")
    grants = [l for l in sql.splitlines() if l.startswith("GRANT SELECT")]
    assert len(grants) == len(schema.tables)
    for t in schema.tables:
        line = next(l for l in grants if f'"{t.name}" TO' in l)
        for c in t.columns:
            assert (f'"{c.name}"' in line.split(" ON ")[0]) == (not c.sensitive), f"{t.name}.{c.name}"
    assert "temp_file_limit" in sql and "REVOKE EXECUTE ON FUNCTION pg_sleep(double precision)" in sql


def test_read_only_transaction_works_on_its_own(engine):
    """Isolates ONE layer: the owner is a superuser with no read-only default, so the only
    thing that can stop this INSERT is sandboxed_connection's read-only transaction."""
    before = fingerprint(engine)
    with pytest.raises(DBAPIError, match="read-only transaction"):
        with sandboxed_connection(engine, FAST) as conn:
            conn.execute(text("INSERT INTO suppliers (name, country) VALUES ('x', 'y')"))
    assert fingerprint(engine) == before
