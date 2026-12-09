"""Find the free OpenRouter models that can return structured JSON, and how to ask each one.

The free lineup changes often (on 2026-12-08: 11 free models, 3 with strict JSON-schema
output, 7 with JSON mode, all 11 with tool calling), so it is discovered at runtime from
GET /api/v1/models (no key needed, does not use inference quota) and cached for an hour.
"""
from __future__ import annotations

import json
import time
from dataclasses import asdict, dataclass
from datetime import date
from pathlib import Path
from typing import Any, Callable, Literal

import httpx

MODELS_URL = "https://openrouter.ai/api/v1/models"

# How we ask a model for JSON, best first:
#   json_schema: response_format json_schema (provider enforces the schema)
#   json_object: response_format json_object (valid JSON, schema only in the prompt)
#   tool:        a single function tool whose parameters are the schema
Mode = Literal["json_schema", "json_object", "tool"]
_MODE_RANK = {"json_schema": 0, "json_object": 1, "tool": 2}


@dataclass(frozen=True)
class FreeModel:
    id: str
    mode: Mode
    context_length: int


def _mode_for(params: list[str]) -> Mode | None:
    if "structured_outputs" in params and "response_format" in params:
        return "json_schema"
    if "response_format" in params:
        return "json_object"
    if "tools" in params:
        return "tool"
    return None


def select_free_models(entries: list[dict[str, Any]], today: date | None = None) -> list[FreeModel]:
    """Pure function over the /models payload, so it is testable without the network."""
    today = today or date.today()
    out: list[FreeModel] = []
    for m in entries:
        mid = m.get("id", "")
        pricing = m.get("pricing") or {}
        if not mid.endswith(":free"):
            continue
        if str(pricing.get("prompt")) != "0" or str(pricing.get("completion")) != "0":
            continue  # never risk a paid model
        if m.get("alias_target") or mid.startswith("~"):
            continue  # an alias of another entry: would just duplicate it in the chain
        exp = m.get("expiration_date")
        if exp and str(exp)[:10] < today.isoformat():
            continue
        mode = _mode_for(m.get("supported_parameters") or [])
        if mode is None:
            continue  # no way to get structured output reliably
        out.append(FreeModel(id=mid, mode=mode, context_length=int(m.get("context_length") or 0)))
    # Best JSON mode first, then bigger context, then id (deterministic order).
    return sorted(out, key=lambda f: (_MODE_RANK[f.mode], -f.context_length, f.id))


def discover_free_models(
    cache_path: str | Path = ".cache/llm/free_models.json",
    ttl_seconds: int = 3600,
    fetch: Callable[[], list[dict[str, Any]]] | None = None,
) -> list[FreeModel]:
    path = Path(cache_path)
    if path.exists() and time.time() - path.stat().st_mtime < ttl_seconds:
        return [FreeModel(**d) for d in json.loads(path.read_text())]
    entries = fetch() if fetch else httpx.get(MODELS_URL, timeout=30).raise_for_status().json()["data"]
    models = select_free_models(entries)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps([asdict(m) for m in models], indent=2))
    return models
