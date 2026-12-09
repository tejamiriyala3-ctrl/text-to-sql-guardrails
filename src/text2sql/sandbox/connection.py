"""Sandboxed execution context: the reader role, a read-only transaction, always rolled back,
with the timeouts re-applied in every transaction.

Also a startup self-check (`verify_sandbox`) that refuses to run if the "reader" URL
actually points at a privileged user, e.g. someone copied the owner's URL into
DATABASE_URL_READONLY. Without it, the second layer could silently not exist.
"""
from __future__ import annotations

import os
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Iterator

from dotenv import load_dotenv
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Connection, Engine

from text2sql.sandbox.roles import READER_ROLE, SandboxSettings


class SandboxMisconfigured(RuntimeError):
    """The reader connection is missing, privileged, or not limited as required."""


def get_reader_url() -> str:
    load_dotenv()
    url = os.environ.get("DATABASE_URL_READONLY")
    if not url:
        raise SandboxMisconfigured(
            "DATABASE_URL_READONLY is not set. Run: python db/apply_roles.py")
    return url


def create_reader_engine(url: str | None = None, verify: bool = True) -> Engine:
    engine = create_engine(url or get_reader_url(), pool_pre_ping=True)
    if verify:
        verify_sandbox(engine)
    return engine


@contextmanager
def sandboxed_connection(engine: Engine, settings: SandboxSettings | None = None) -> Iterator[Connection]:
    """BEGIN READ ONLY; SET LOCAL timeouts; ...; ROLLBACK (always).

    The role already has these settings; SET LOCAL repeats them per transaction so that a
    session-level change made by an earlier query (e.g. set_config(..., false)) can never
    carry over. (Such a change is also undone by the rollback, but this doesn't rely on it.)"""
    s = settings or SandboxSettings()
    with engine.connect() as conn:
        conn = conn.execution_options(postgresql_readonly=True)
        try:
            conn.execute(text(f"SET LOCAL statement_timeout = {int(s.statement_timeout_ms)}"))
            conn.execute(text(f"SET LOCAL lock_timeout = {int(s.lock_timeout_ms)}"))
            yield conn
        finally:
            conn.rollback()


@dataclass(frozen=True)
class SandboxReport:
    user: str
    superuser: bool
    can_create_db: bool
    can_create_role: bool
    read_only_default: str
    statement_timeout: str


def verify_sandbox(engine: Engine, expected_role: str = READER_ROLE) -> SandboxReport:
    """Fail fast unless this engine connects as the restricted reader."""
    with engine.connect() as conn:
        row = conn.execute(text(
            "SELECT current_user, r.rolsuper, r.rolcreatedb, r.rolcreaterole, "
            "current_setting('default_transaction_read_only'), current_setting('statement_timeout') "
            "FROM pg_roles r WHERE r.rolname = current_user")).one()
        conn.rollback()
    report = SandboxReport(*row)
    problems = []
    if report.user != expected_role:
        problems.append(f"connected as '{report.user}', expected '{expected_role}'")
    if report.superuser or report.can_create_db or report.can_create_role:
        problems.append("role has superuser/createdb/createrole")
    if report.read_only_default != "on":
        problems.append("default_transaction_read_only is not on")
    if report.statement_timeout in ("0", "0ms", ""):
        problems.append("no statement_timeout")
    if problems:
        raise SandboxMisconfigured("Sandbox check failed: " + "; ".join(problems))
    return report
