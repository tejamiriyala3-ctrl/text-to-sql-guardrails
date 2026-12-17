"""Generate the SQL that creates the sandbox role, from the extracted schema.

The reader role can SELECT only the NON-sensitive columns (Step 1's `sensitive` flag).
Grants are per column because, in PostgreSQL, revoking a column from a table-wide grant
has no effect: column privileges and table privileges are separate.

The SQL is idempotent: running it again resets the role's privileges to exactly this.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from text2sql.schema.models import SchemaInfo

READER_ROLE = "text2sql_reader"


@dataclass(frozen=True)
class SandboxSettings:
    statement_timeout_ms: int = 5_000  # hard stop when the guardrail's cost estimate is wrong
    lock_timeout_ms: int = 1_000
    idle_in_transaction_timeout_ms: int = 10_000
    work_mem: str = "16MB"
    temp_file_limit: str = "100MB"
    connection_limit: int = 20
    # Revoked from PUBLIC so the database enforces part of the function denylist too.
    # Exact signatures are required by REVOKE ... ON FUNCTION.
    revoke_functions: list[str] = field(default_factory=lambda: [
        "pg_sleep(double precision)",
        "pg_sleep_for(interval)",
        "pg_sleep_until(timestamp with time zone)",
        "pg_notify(text, text)",
    ])


def _q(identifier: str) -> str:
    return '"' + identifier.replace('"', '""') + '"'


def _lit(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def render_roles_sql(schema: SchemaInfo, database: str, password: str | None,
                     settings: SandboxSettings | None = None, role: str = READER_ROLE,
                     managed: bool = False) -> str:
    """Return the full migration. With password=None a placeholder is written instead,
    for a reviewable copy that never contains a secret.

    `managed=True` is for hosted databases whose owner is NOT a superuser (e.g. Render). Three
    things need a superuser and are left out, and the script would otherwise abort as a whole:
      * the SUPERUSER / REPLICATION / BYPASSRLS attributes (a new role has none of them anyway,
        and verify_sandbox still checks);
      * temp_file_limit, so there is NO cap on temporary files (the statement timeout remains);
      * revoking pg_sleep / pg_notify from PUBLIC, so the DATABASE no longer blocks them (the
        guardrail still does; a sleep is still ended by the statement timeout)."""
    s = settings or SandboxSettings()
    r = _q(role)
    pw = _lit(password) if password is not None else "'<set by db/apply_roles.py>'"
    attrs = (f"LOGIN PASSWORD {pw} NOINHERIT CONNECTION LIMIT {s.connection_limit}" if managed else
             f"LOGIN PASSWORD {pw} NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT "
             f"NOREPLICATION NOBYPASSRLS CONNECTION LIMIT {s.connection_limit}")
    lines = [
        f"-- Sandbox role for every LLM- or user-written query (Step 7). Generated from the schema.",
        "DO $$ BEGIN",
        f"  IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = {_lit(role)}) THEN",
        f"    CREATE ROLE {r} {attrs};",
        "  END IF;",
        "END $$;",
        f"ALTER ROLE {r} WITH {attrs};",
        f"GRANT CONNECT ON DATABASE {_q(database)} TO {r};",
        f"REVOKE CREATE ON SCHEMA {_q(schema.schema_name)} FROM {r};",
        f"GRANT USAGE ON SCHEMA {_q(schema.schema_name)} TO {r};",
        f"REVOKE ALL ON ALL SEQUENCES IN SCHEMA {_q(schema.schema_name)} FROM {r};",
    ]
    for t in schema.tables:
        table = f"{_q(schema.schema_name)}.{_q(t.name)}"
        all_cols = ", ".join(_q(c.name) for c in t.columns)
        safe_cols = ", ".join(_q(c.name) for c in t.columns if not c.sensitive)
        lines.append(f"REVOKE ALL ON TABLE {table} FROM {r};")
        lines.append(f"REVOKE ALL ({all_cols}) ON TABLE {table} FROM {r};")  # reset column grants
        if safe_cols:
            lines.append(f"GRANT SELECT ({safe_cols}) ON TABLE {table} TO {r};")
    for setting, value in [
        ("default_transaction_read_only", "on"),
        ("statement_timeout", f"{s.statement_timeout_ms}ms"),
        ("lock_timeout", f"{s.lock_timeout_ms}ms"),
        ("idle_in_transaction_session_timeout", f"{s.idle_in_transaction_timeout_ms}ms"),
        ("work_mem", s.work_mem),
        ("temp_file_limit", s.temp_file_limit),
        ("search_path", schema.schema_name),
    ]:
        if managed and setting == "temp_file_limit":      # superuser-only parameter
            continue
        lines.append(f"ALTER ROLE {r} SET {setting} = {_lit(value)};")
    for fn in ([] if managed else s.revoke_functions):
        lines.append(f"REVOKE EXECUTE ON FUNCTION {fn} FROM PUBLIC;")
    return "\n".join(lines) + "\n"
