"""Shared fixtures. Tests run against the real seeded Postgres and FAIL loudly (not skip)
if it is missing:
    docker compose up -d --wait
    python db/seed.py
"""
from __future__ import annotations

import pytest
from sqlalchemy import create_engine, text

from text2sql.config import get_database_url
from text2sql.schema import extract_schema


@pytest.fixture(scope="session")
def engine():
    eng = create_engine(get_database_url())
    try:
        with eng.connect() as conn:
            n = conn.execute(text("SELECT count(*) FROM orders")).scalar()
    except Exception as exc:  # noqa: BLE001
        pytest.fail(
            f"Database not ready ({exc.__class__.__name__}). Run: docker compose up -d --wait "
            f"&& python db/seed.py",
            pytrace=False,
        )
    if not n:
        pytest.fail("Database is empty. Run: python db/seed.py", pytrace=False)
    yield eng
    eng.dispose()


@pytest.fixture(scope="session")
def schema(engine):
    return extract_schema(engine)


@pytest.fixture(scope="session")
def reader():
    """The Step 7 sandbox role. Every LLM- or user-written query runs as this user."""
    from text2sql.sandbox import SandboxMisconfigured, create_reader_engine

    try:
        eng = create_reader_engine()  # also verifies it is really restricted
    except SandboxMisconfigured as exc:
        pytest.fail(f"{exc}. Run: python db/apply_roles.py", pytrace=False)
    yield eng
    eng.dispose()
