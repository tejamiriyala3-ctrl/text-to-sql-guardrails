"""Hosted deployment (Render): the managed-database role script, URL handling, the one-container start
script's secret hygiene, the Blueprint file and the password gate. No network."""
from __future__ import annotations

from pathlib import Path

import pytest
import yaml
from sqlalchemy.engine import make_url
from streamlit.testing.v1 import AppTest

from scripts import hosted_start
from text2sql.config import with_driver
from text2sql.sandbox import render_roles_sql
from text2sql.ui import client as ui_client

PASSWORD = "aB3/cd+EF=gh@ij:kl?mn#op"           # characters a generated secret can contain
OWNER = "postgresql://owner:ownerpw@db.internal:5432/shop"
APP = str(Path(__file__).resolve().parent.parent / "src" / "text2sql" / "ui" / "app.py")


# ================================================================== the role on a managed database
def test_managed_mode_leaves_out_only_what_needs_a_superuser(schema):
    full = render_roles_sql(schema, "shop", "pw")
    managed = render_roles_sql(schema, "shop", "pw", managed=True)
    for needs_superuser in ("NOSUPERUSER", "NOREPLICATION", "NOBYPASSRLS", "temp_file_limit", "REVOKE EXECUTE ON FUNCTION"):
        assert needs_superuser in full and needs_superuser not in managed, needs_superuser
    for kept in ("default_transaction_read_only", "statement_timeout", "lock_timeout", "idle_in_transaction_session_timeout",
                 "work_mem", "search_path", "CONNECTION LIMIT", "NOINHERIT"):
        assert kept in managed, kept


def test_managed_mode_grants_exactly_the_same_columns(schema):
    grants = lambda sql: sorted(l for l in sql.splitlines() if l.startswith("GRANT SELECT"))  # noqa: E731
    assert grants(render_roles_sql(schema, "shop", "pw", managed=True)) == grants(render_roles_sql(schema, "shop", "pw"))
    assert not any('"email"' in l for l in grants(render_roles_sql(schema, "shop", "pw", managed=True)))


# ================================================================== connection strings
@pytest.mark.parametrize("given, expected", [
    ("postgres://u:p@h/db", "postgresql+psycopg://u:p@h/db"),
    ("postgresql://u:p@h/db", "postgresql+psycopg://u:p@h/db"),
    ("postgresql+psycopg://u:p@h/db", "postgresql+psycopg://u:p@h/db"),
])
def test_hosting_urls_get_the_psycopg3_driver(given, expected):
    assert with_driver(given) == expected


# ================================================================== the one-container start script
ENV = {"DATABASE_URL": OWNER, "READER_DB_PASSWORD": PASSWORD, "APP_PASSWORD": "page", "OPENROUTER_API_KEY": "k",
       "POSTGRES_PASSWORD": "ownerpw", "PATH": "/usr/bin", "PORT": "10000"}


def test_the_servers_never_get_the_owner_credentials():
    env = hosted_start.api_env(ENV)
    assert "DATABASE_URL" not in env and "POSTGRES_PASSWORD" not in env
    assert not any("ownerpw" in v for v in env.values())
    url = make_url(env["DATABASE_URL_READONLY"])
    assert (url.drivername, url.username, url.password, url.host, url.database) == (
        "postgresql+psycopg", "text2sql_reader", PASSWORD, "db.internal", "shop")           # survives the odd characters
    assert env["API_EAGER_START"] == "1" and env["SCHEMA_SNAPSHOT"] and env["APP_DB_PATH"]


def test_the_ui_process_gets_no_database_url_and_no_llm_key():
    env = hosted_start.ui_env(hosted_start.api_env(ENV))
    for secret in ("DATABASE_URL", "DATABASE_URL_READONLY", "READER_DB_PASSWORD", "OPENROUTER_API_KEY", "POSTGRES_PASSWORD"):
        assert secret not in env
    assert env["APP_PASSWORD"] == "page" and env["TEXT2SQL_API_URL"] == "http://127.0.0.1:8000"


@pytest.mark.parametrize("absent", ["DATABASE_URL", "READER_DB_PASSWORD", "APP_PASSWORD"])
def test_it_refuses_to_start_without_a_password_or_database(absent, monkeypatch):
    for k, v in ENV.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setenv(absent, "")
    monkeypatch.setattr(hosted_start.subprocess, "run", lambda *a, **k: pytest.fail("must refuse before doing anything"))
    monkeypatch.setattr(hosted_start.subprocess, "Popen", lambda *a, **k: pytest.fail("must refuse before doing anything"))
    with pytest.raises(SystemExit, match=absent):
        hosted_start.setup_phase()


class FakeProc:
    pid = 4242

    def __init__(self, log):
        self.log = log

    def terminate(self):
        self.log.append(("terminate",))


@pytest.mark.parametrize("setup_fails", [False, True])
def test_the_page_starts_first_without_secrets_and_stops_if_setup_fails(setup_fails, monkeypatch):
    log: list = []
    for k, v in ENV.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(hosted_start.subprocess, "Popen", lambda cmd, env: (log.append(("ui", cmd, env)), FakeProc(log))[1])

    def run(cmd, check):
        log.append(("setup",))
        if setup_fails:
            raise RuntimeError("cannot create roles")
    monkeypatch.setattr(hosted_start.subprocess, "run", run)
    monkeypatch.setattr(hosted_start.os, "execve", lambda exe, argv, env: log.append(("serve", argv, env)))
    if setup_fails:
        with pytest.raises(RuntimeError):
            hosted_start.setup_phase()
        assert [e[0] for e in log] == ["ui", "setup", "terminate"]                     # no page without an API behind it
        return
    hosted_start.setup_phase()
    assert [e[0] for e in log] == ["ui", "setup", "serve"]
    ui_cmd, ui_env = log[0][1], log[0][2]
    assert "--server.address=0.0.0.0" in ui_cmd and "--server.port=10000" in ui_cmd
    assert not ({"DATABASE_URL", "OPENROUTER_API_KEY", "READER_DB_PASSWORD"} & set(ui_env))
    serve_env = log[2][2]
    assert "DATABASE_URL" not in serve_env and serve_env["UI_PID"] == "4242"


# ================================================================== the Blueprint
def test_render_blueprint_keeps_secrets_out_and_the_database_private():
    doc = yaml.safe_load(open("render.yaml"))
    (db,), (web,) = doc["databases"], doc["services"]
    assert db["ipAllowList"] == [] and db["plan"] == web["plan"] == "free" and db["postgresMajorVersion"] == "16"
    env = {e["key"]: e for e in web["envVars"]}
    assert env["OPENROUTER_API_KEY"] == {"key": "OPENROUTER_API_KEY", "sync": False}
    assert env["APP_PASSWORD"] == {"key": "APP_PASSWORD", "sync": False}
    assert env["READER_DB_PASSWORD"] == {"key": "READER_DB_PASSWORD", "generateValue": True}
    assert env["DATABASE_URL"]["fromDatabase"] == {"name": db["name"], "property": "connectionString"}
    assert all("value" not in e for e in web["envVars"]) and "OPENROUTER_API_KEY_2" not in env
    assert Path(web["dockerCommand"].split()[1]).exists() and web["healthCheckPath"] == "/_stcore/health"


# ================================================================== the password gate
class NoApi:
    """Records calls: nothing may reach the API before the password is given."""
    def __init__(self):
        self.calls = 0

    def get(self, *a, **k):
        self.calls += 1
        raise AssertionError("the API was called")
    post = get


def test_without_the_password_nothing_but_the_password_box(monkeypatch):
    api = NoApi()
    monkeypatch.setattr(ui_client, "OVERRIDE", api)
    monkeypatch.setenv("APP_PASSWORD", "correct horse")
    at = AppTest.from_file(APP, default_timeout=30).run()
    assert not at.exception and [t.key for t in at.text_input] == ["password"] and api.calls == 0
    assert not at.sidebar.button and not at.code
    at.text_input(key="password").set_value("wrong")
    at.button(key="enter").click()
    at = at.run()
    assert any("Wrong password" in e.value for e in at.error) and api.calls == 0
    assert [t.key for t in at.text_input] == ["password"]


def test_the_right_password_opens_the_page_and_no_password_means_no_gate(monkeypatch):
    class Empty:
        def get(self, path, **k):
            from types import SimpleNamespace
            return SimpleNamespace(status_code=200, json=lambda: {"queries": [], "tables": []})
    monkeypatch.setattr(ui_client, "OVERRIDE", Empty())
    monkeypatch.setenv("APP_PASSWORD", "correct horse")
    at = AppTest.from_file(APP, default_timeout=30).run()
    at.text_input(key="password").set_value("correct horse")
    at.button(key="enter").click()
    at = at.run()
    assert not at.exception and any(t.key == "question" for t in at.text_input)
    monkeypatch.setenv("APP_PASSWORD", "correct horse")
    by_return = AppTest.from_file(APP, default_timeout=30).run()
    by_return.text_input(key="password").set_value("correct horse")                   # Return in the box, no click
    by_return = by_return.run()
    assert any(t.key == "question" for t in by_return.text_input)
    monkeypatch.delenv("APP_PASSWORD")
    open_page = AppTest.from_file(APP, default_timeout=30).run()
    assert any(t.key == "question" for t in open_page.text_input)
