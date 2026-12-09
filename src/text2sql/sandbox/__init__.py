"""Database-enforced sandbox (Step 7): restricted role, read-only rolled-back transactions,
server-side timeouts. Independent of the guardrails (Step 6)."""
from text2sql.sandbox.connection import (
    SandboxMisconfigured,
    SandboxReport,
    create_reader_engine,
    get_reader_url,
    sandboxed_connection,
    verify_sandbox,
)
from text2sql.sandbox.roles import READER_ROLE, SandboxSettings, render_roles_sql

__all__ = [
    "SandboxMisconfigured", "SandboxReport", "create_reader_engine", "get_reader_url",
    "sandboxed_connection", "verify_sandbox", "READER_ROLE", "SandboxSettings", "render_roles_sql",
]
