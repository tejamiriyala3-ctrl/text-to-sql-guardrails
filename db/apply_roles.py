"""Create/refresh the sandbox role (Step 7). Run after seeding, and after any schema change:

    python db/apply_roles.py

- Extracts the schema with the OWNER connection (needs to see sensitive flags).
- Generates a password for the reader the first time and stores it in .env
  (READER_DB_PASSWORD, DATABASE_URL_READONLY). .env is gitignored.
- Applies the role SQL, writes a password-free copy to db/roles.sql for review,
  then verifies the reader connection is really restricted.
"""
from __future__ import annotations

import secrets
import sys
from pathlib import Path

from dotenv import load_dotenv, set_key
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from text2sql.config import get_database_url  # noqa: E402
from text2sql.sandbox import READER_ROLE, create_reader_engine, render_roles_sql  # noqa: E402
from text2sql.schema import extract_schema  # noqa: E402

ENV = Path(__file__).resolve().parents[1] / ".env"


def main() -> None:
    import os

    # Container mode (Step 18): APPLY_ROLES_NO_ENV_FILE=1 means "do not write .env". The password MUST then
    # come from READER_DB_PASSWORD, and nothing is persisted but the database role itself.
    no_env_file = os.environ.get("APPLY_ROLES_NO_ENV_FILE") == "1"
    load_dotenv(ENV)
    owner_url = make_url(get_database_url())
    password = os.environ.get("READER_DB_PASSWORD")
    if not password:
        if no_env_file:
            sys.exit("READER_DB_PASSWORD must be set when APPLY_ROLES_NO_ENV_FILE=1")
        password = secrets.token_urlsafe(24)
        set_key(str(ENV), "READER_DB_PASSWORD", password)
    reader_url = owner_url.set(username=READER_ROLE, password=password)
    if not no_env_file:
        set_key(str(ENV), "DATABASE_URL_READONLY", reader_url.render_as_string(hide_password=False))

    owner = create_engine(owner_url)
    with owner.connect() as conn:
        is_super, can_create_role = conn.execute(text(
            "SELECT rolsuper, rolcreaterole FROM pg_roles WHERE rolname = current_user")).one()
    if not (is_super or can_create_role):
        sys.exit("This database user cannot create roles, so the restricted query user cannot exist. "
                 "The sandbox is the second safety layer: refusing to continue without it.")
    managed = not is_super
    if managed:
        print("Database owner is not a superuser (managed hosting): no temp-file cap and no database-level "
              "block on pg_sleep / pg_notify. The guardrail and the statement timeout still apply.")
    schema = extract_schema(owner)
    database = owner_url.database
    with owner.begin() as conn:
        conn.exec_driver_sql(render_roles_sql(schema, database, password, managed=managed))
    if not no_env_file:
        Path(__file__).with_name("roles.sql").write_text(render_roles_sql(schema, database, None, managed=managed))

    report = create_reader_engine(reader_url.render_as_string(hide_password=False))  # verifies
    with report.connect() as conn:
        user = conn.execute(text("SELECT current_user")).scalar()
    sensitive = [f"{t.name}.{c.name}" for t in schema.tables for c in t.columns if c.sensitive]
    print(f"Sandbox role '{user}' ready. Columns withheld: {', '.join(sensitive)}")
    print("Reader URL written to .env as DATABASE_URL_READONLY; reviewable SQL in db/roles.sql" if not no_env_file else "Role applied (container mode: nothing written to disk)")


if __name__ == "__main__":
    main()
