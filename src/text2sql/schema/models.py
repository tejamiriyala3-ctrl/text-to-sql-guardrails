"""Typed representation of a database schema. Every later step consumes these models."""
from __future__ import annotations

import hashlib
import json
from typing import Literal

from pydantic import BaseModel, Field

# Coarse type family; decides which profiling we are allowed to do on a column.
ColumnKind = Literal["numeric", "temporal", "boolean", "text", "other"]


class ForeignKeyInfo(BaseModel):
    """A *declared* foreign key constraint. Undeclared relationships are not represented."""

    name: str | None = None
    columns: list[str]
    ref_table: str
    ref_columns: list[str]


class ColumnInfo(BaseModel):
    name: str
    type: str  # rendered for the target dialect, e.g. "NUMERIC(10, 2)"
    kind: ColumnKind
    nullable: bool
    default: str | None = None
    comment: str | None = None
    is_primary_key: bool = False

    # True -> this column's values must not be shown to the LLM or stored as samples.
    sensitive: bool = False

    # ---- profiling (None means "not collected", which is different from "zero") ----
    null_fraction: float | None = None
    # Exact distinct count, only recorded when it is <= categorical_max_distinct.
    distinct_count: int | None = None
    # Most frequent values (as strings), only for low-cardinality, non-sensitive columns.
    sample_values: list[str] | None = None
    # Min/max for numeric and temporal columns, as strings (ISO format for dates).
    min_value: str | None = None
    max_value: str | None = None


class TableInfo(BaseModel):
    name: str
    comment: str | None = None
    # Planner estimate from the catalog; None if the table was never analysed.
    row_estimate: int | None = None
    # False when profiling was skipped (table above max_profile_rows).
    profiled: bool = True
    primary_key: list[str] = Field(default_factory=list)
    foreign_keys: list[ForeignKeyInfo] = Field(default_factory=list)
    columns: list[ColumnInfo]

    def column(self, name: str) -> ColumnInfo:
        for col in self.columns:
            if col.name == name:
                return col
        raise KeyError(f"{self.name}.{name}")


class SchemaInfo(BaseModel):
    schema_name: str
    extracted_at: str  # ISO timestamp; NOT part of the fingerprint
    structure_fingerprint: str  # hash of structure only; see compute_fingerprint
    tables: list[TableInfo]

    def table(self, name: str) -> TableInfo:
        for tbl in self.tables:
            if tbl.name == name:
                return tbl
        raise KeyError(name)


def compute_fingerprint(tables: list[TableInfo]) -> str:
    """Hash of the *structure* only: tables, columns, types, nullability, defaults,
    comments, keys. Data-dependent profiling (samples, min/max, null fractions, row
    estimates) is excluded on purpose, so the fingerprint changes when a migration
    happens, not whenever a new order is inserted."""
    structure = [
        {
            "table": t.name,
            "comment": t.comment,
            "pk": t.primary_key,
            "fks": [fk.model_dump() for fk in t.foreign_keys],
            "columns": [
                {
                    "name": c.name,
                    "type": c.type,
                    "nullable": c.nullable,
                    "default": c.default,
                    "comment": c.comment,
                }
                for c in t.columns
            ],
        }
        for t in tables
    ]
    canonical = json.dumps(structure, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()
