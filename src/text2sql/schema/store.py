"""Persist a SchemaInfo as JSON and load it back, verifying integrity."""
from __future__ import annotations

from pathlib import Path

from text2sql.schema.models import SchemaInfo, compute_fingerprint


def save_schema(schema: SchemaInfo, path: str | Path) -> Path:
    path = Path(path)
    path.write_text(schema.model_dump_json(indent=2), encoding="utf-8")
    return path


def load_schema(path: str | Path) -> SchemaInfo:
    """Load schema.json. Raises ValueError if the stored fingerprint does not match the
    content, i.e. the file was hand-edited or corrupted."""
    schema = SchemaInfo.model_validate_json(Path(path).read_text(encoding="utf-8"))
    actual = compute_fingerprint(schema.tables)
    if actual != schema.structure_fingerprint:
        raise ValueError(
            f"{path}: fingerprint mismatch (stored {schema.structure_fingerprint[:12]}, "
            f"computed {actual[:12]}). The file was modified or corrupted."
        )
    return schema
