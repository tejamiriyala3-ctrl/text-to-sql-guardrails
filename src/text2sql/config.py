"""Central configuration. Every threshold lives here, never hard-coded in logic."""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field

from dotenv import load_dotenv


def get_database_url() -> str:
    """Read DATABASE_URL from the environment (loading .env if present)."""
    load_dotenv()
    url = os.environ.get("DATABASE_URL")
    if not url:
        raise RuntimeError(
            "DATABASE_URL is not set. Copy .env.example to .env and edit it."
        )
    return with_driver(url)


def with_driver(url: str) -> str:
    """Hosting providers hand out `postgres://` or `postgresql://`, which would make SQLAlchemy look for
    psycopg2. This project uses psycopg 3."""
    for prefix in ("postgres://", "postgresql://"):
        if url.startswith(prefix):
            return "postgresql+psycopg://" + url[len(prefix):]
    return url


@dataclass(frozen=True)
class ExtractorConfig:
    """Knobs for schema extraction and column profiling."""

    # Only ordinary tables in this one schema (views, other schemas: out of scope in Step 1).
    schema: str = "public"

    # A text/boolean column is "categorical" if it has at most this many distinct values.
    categorical_max_distinct: int = 20
    # At most this many sample values are stored per categorical column.
    sample_limit: int = 10
    # Sample values longer than this are truncated (limits prompt bloat and injection surface).
    max_value_len: int = 40

    # Tables whose planner row estimate exceeds this are NOT profiled (scan-cost guard).
    max_profile_rows: int = 1_000_000

    # Columns that must never leave the database as sample values, as "table.column".
    pii_columns: frozenset[str] = frozenset(
        {
            "customers.name",
            "customers.email",
            "customers.phone",
            "addresses.street",
        }
    )
    # Safety net for columns nobody remembered to list: matched against the column name.
    pii_name_pattern: re.Pattern[str] = field(
        default_factory=lambda: re.compile(
            r"(email|phone|ssn|passw|token|secret|street|birth|dob)", re.IGNORECASE
        )
    )

    # Free-text columns can contain names, emails, anything a user typed. Low distinct-count
    # is NOT evidence that a text column is categorical (a small table of reviews looks
    # categorical), so columns named like free text are never sampled either.
    free_text_name_pattern: re.Pattern[str] = field(
        default_factory=lambda: re.compile(
            r"(^|_)(text|comment|comments|note|notes|body|message|description|bio)($|_)",
            re.IGNORECASE,
        )
    )

    def is_sensitive(self, table: str, column: str) -> bool:
        """True if sample values / min / max must never be collected for this column."""
        return (
            f"{table}.{column}" in self.pii_columns
            or bool(self.pii_name_pattern.search(column))
            or bool(self.free_text_name_pattern.search(column))
        )
