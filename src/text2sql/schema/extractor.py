"""Schema extraction: SQLAlchemy reflection + profiling -> SchemaInfo."""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Iterator

from sqlalchemy import inspect
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.engine.reflection import Inspector

from text2sql.config import ExtractorConfig
from text2sql.schema.models import (
    ColumnInfo,
    ForeignKeyInfo,
    SchemaInfo,
    TableInfo,
    compute_fingerprint,
)
from text2sql.schema.profiling import classify_kind, profile_table, row_estimate


@contextmanager
def readonly_connection(engine: Engine) -> Iterator[Connection]:
    """A connection whose transaction is READ ONLY and is always rolled back.

    Extraction only reads, so we make the database enforce that. (Step 7 adds the
    dedicated SELECT-only role; this is the transaction-level half of the same idea.)"""
    with engine.connect() as conn:
        conn = conn.execution_options(postgresql_readonly=True)
        try:
            yield conn
        finally:
            conn.rollback()


def extract_schema(engine: Engine, config: ExtractorConfig | None = None) -> SchemaInfo:
    """Introspect the database and return a fully profiled, deterministic SchemaInfo."""
    config = config or ExtractorConfig()
    with readonly_connection(engine) as conn:
        inspector = inspect(conn)
        # Sorted: output must not depend on the order the database happens to return things.
        names = sorted(inspector.get_table_names(schema=config.schema))
        tables = [_extract_table(conn, inspector, name, config) for name in names]
    return SchemaInfo(
        schema_name=config.schema,
        extracted_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
        structure_fingerprint=compute_fingerprint(tables),
        tables=tables,
    )


def _extract_table(
    conn: Connection, inspector: Inspector, table: str, config: ExtractorConfig
) -> TableInfo:
    schema = config.schema
    pk_cols = inspector.get_pk_constraint(table, schema=schema).get("constrained_columns") or []

    columns = [
        ColumnInfo(
            name=c["name"],
            type=c["type"].compile(dialect=conn.dialect),
            kind=classify_kind(c["type"]),
            nullable=c["nullable"],
            default=c.get("default"),
            comment=c.get("comment"),
            is_primary_key=c["name"] in pk_cols,
            sensitive=config.is_sensitive(table, c["name"]),
        )
        for c in inspector.get_columns(table, schema=schema)  # keep the table's column order
    ]

    fks = sorted(
        (
            ForeignKeyInfo(
                name=fk.get("name"),
                columns=list(fk["constrained_columns"]),
                ref_table=_qualify(fk.get("referred_schema"), fk["referred_table"], schema),
                ref_columns=list(fk["referred_columns"]),
            )
            for fk in inspector.get_foreign_keys(table, schema=schema)
        ),
        key=lambda fk: (fk.columns, fk.ref_table),
    )

    estimate = row_estimate(conn, schema, table)
    # Skip profiling when the planner says the table is too big to scan casually.
    # (If the table was never analysed, estimate is None and we profile anyway.)
    profiled = estimate is None or estimate <= config.max_profile_rows
    if profiled:
        columns = profile_table(conn, schema, table, columns, config)

    return TableInfo(
        name=table,
        comment=inspector.get_table_comment(table, schema=schema).get("text"),
        row_estimate=estimate,
        profiled=profiled,
        primary_key=list(pk_cols),
        foreign_keys=fks,
        columns=columns,
    )


def _qualify(ref_schema: str | None, ref_table: str, own_schema: str) -> str:
    """Qualify the referenced table only when it lives in a different schema."""
    if ref_schema and ref_schema != own_schema:
        return f"{ref_schema}.{ref_table}"
    return ref_table
