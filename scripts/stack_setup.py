"""One-shot setup for the container stack (Step 18). Needs the OWNER connection; the API never does.

    wait for the database -> seed it if it is empty -> create the sandbox role -> write the schema snapshot

The snapshot goes to a shared volume that the API reads, so the API container only ever holds the
restricted reader credentials. Safe to run again: an already-seeded database is left alone.
"""
from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

from text2sql.config import get_database_url
from text2sql.sandbox import READER_ROLE, create_reader_engine
from text2sql.schema import extract_schema, save_schema

SNAPSHOT = os.environ.get("SCHEMA_SNAPSHOT", "/shared/schema.json")


def wait_for_db(url: str, seconds: int = 90) -> None:
    deadline = time.time() + seconds
    while True:
        try:
            with create_engine(url).connect() as conn:
                conn.execute(text("SELECT 1"))
            return
        except Exception as exc:  # noqa: BLE001
            if time.time() > deadline:
                sys.exit(f"database not reachable after {seconds}s: {exc}")
            time.sleep(1.5)


def create_tables_if_missing(owner) -> None:
    """A hosted database has no init script (the Docker stack mounts db/schema.sql into PostgreSQL's
    own init folder), so apply it here. One transaction: a failed first boot leaves nothing half-made."""
    with owner.connect() as conn:
        if conn.execute(text("SELECT to_regclass('public.orders')")).scalar() is not None:
            return
    print("creating the tables ...")
    raw = owner.raw_connection()          # several statements at once: psycopg's simple protocol
    try:
        raw.cursor().execute(Path("db/schema.sql").read_text(encoding="utf-8"))
        raw.commit()
    finally:
        raw.close()


def main() -> None:
    url = get_database_url()
    wait_for_db(url)
    owner = create_engine(url)
    create_tables_if_missing(owner)
    with owner.connect() as conn:
        orders = conn.execute(text("SELECT count(*) FROM orders")).scalar()
    if orders:
        print(f"database already seeded ({orders} orders): leaving the data alone")
    else:
        print("seeding the sample data ...")
        subprocess.run([sys.executable, "db/seed.py"], check=True)
    password = os.environ.get("READER_DB_PASSWORD")
    if not password:
        sys.exit("READER_DB_PASSWORD must be set")
    subprocess.run([sys.executable, "db/apply_roles.py"], check=True, env={**os.environ, "APPLY_ROLES_NO_ENV_FILE": "1"})
    reader_url = make_url(url).set(username=READER_ROLE, password=password).render_as_string(hide_password=False)
    report = create_reader_engine(reader_url)             # raises unless it is really the restricted role
    schema = extract_schema(owner)
    save_schema(schema, SNAPSHOT)
    print(f"schema snapshot written to {SNAPSHOT} ({len(schema.tables)} tables, fingerprint {schema.structure_fingerprint[:12]})")
    print("setup complete")
    report.dispose()


if __name__ == "__main__":
    main()
