"""JSON-safe conversion of database values.

The API (Step 13) returns these values as JSON, and `json.dumps(allow_nan=False)` must
never fail on them. Rules (also the documented contract):

    Decimal            -> float (non-finite -> "NaN" / "Infinity" / "-Infinity" as text)
    float nan / inf    -> the same three strings (JSON has no NaN)
    date / datetime    -> ISO 8601 text;  time -> ISO text;  timedelta -> text
    UUID               -> text;  bytes -> "\\x" + hex
    list / tuple / dict (arrays, jsonb) -> converted recursively
    bool / int / str / None -> unchanged
    anything else      -> str(value)

Precision note: Decimal -> float loses digits past ~15 significant figures. Money values in
this dataset are far below that; the DataFrame (not the JSON) keeps the exact Decimals.
"""
from __future__ import annotations

import datetime as dt
import math
import uuid
from decimal import Decimal
from typing import Any


def _non_finite(x: float | Decimal) -> str:
    if x != x:  # NaN
        return "NaN"
    return "Infinity" if x > 0 else "-Infinity"


def to_json_safe(value: Any) -> Any:
    if value is None or isinstance(value, (bool, str)):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else _non_finite(value)
    if isinstance(value, Decimal):
        return float(value) if value.is_finite() else _non_finite(value)
    if isinstance(value, (dt.datetime, dt.date, dt.time)):
        return value.isoformat()
    if isinstance(value, dt.timedelta):
        return str(value)
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, (bytes, bytearray, memoryview)):
        return "\\x" + bytes(value).hex()
    if isinstance(value, (list, tuple, set, frozenset)):
        return [to_json_safe(v) for v in value]
    if isinstance(value, dict):
        return {str(k): to_json_safe(v) for k, v in value.items()}
    return str(value)


_FRIENDLY = [
    (bool, "boolean"), (int, "integer"), (float, "float"), (Decimal, "numeric"),
    (str, "text"), (dt.datetime, "timestamp"), (dt.date, "date"), (dt.time, "time"),
    (dt.timedelta, "interval"), (uuid.UUID, "uuid"), ((bytes, bytearray, memoryview), "bytes"),
    ((list, tuple), "array"), (dict, "json"),
]


def column_type(values: list[Any]) -> str:
    """A friendly type name from the first non-null value ("unknown" if all NULL / no rows)."""
    for v in values:
        if v is None:
            continue
        for py, name in _FRIENDLY:  # bool before int; datetime before date
            if isinstance(v, py):
                return name
        return type(v).__name__
    return "unknown"
